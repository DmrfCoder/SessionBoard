import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tatai.core.capability_sync import git_engine, scanner


class CapabilitySyncGitTests(unittest.TestCase):
    def test_protected_branch_server_messages(self):
        for message in (
            b"Application: You are not allow to operate the branch as it is protected.",
            b"remote: This branch is protected.",
            b"remote: refs/heads/tower-status/device is protected.",
            b"remote: You are not allow to operate the branch.",
            b"remote: You are not allowed to operate the branch.",
        ):
            with self.subTest(message=message):
                result = subprocess.CompletedProcess(["git", "push"], 1, b"", message)
                self.assertEqual(git_engine._git_error(result, "push").code, "branch_protected")

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="capability-sync-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.remote = self.root / "remote.git"
        self.a = self.root / "peer-a"
        self.b = self.root / "peer-b"
        self.conflict_store = self.root / "conflicts"
        self.git(self.root, "init", "--bare", "--initial-branch=main", str(self.remote))
        self.git(self.root, "init", "--initial-branch=main", str(self.a))
        self.write(self.a, "skills/x/SKILL.md", "original x\n")
        self.write(self.a, "skills/y/SKILL.md", "original y\n")
        self.write(self.a, "clis/tool.json", '{"version": 1}\n')
        self.write(self.a, "rules/general.md", "General rules\n")
        self.write(self.a, "plugins/sample/plugin.json", "{}\n")
        self.git(self.a, "add", "--all")
        self.git(self.a, "commit", "-m", "Initial capabilities")
        self.git(self.a, "push", str(self.remote), "main")
        self.initial = self.git(self.a, "rev-parse", "HEAD")
        self.git(self.root, "clone", str(self.remote), str(self.b))

    def git(self, cwd, *args):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C",
                   GIT_AUTHOR_NAME="Tower Test", GIT_AUTHOR_EMAIL="test@tower.local",
                   GIT_COMMITTER_NAME="Tower Test", GIT_COMMITTER_EMAIL="test@tower.local")
        proc = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def write(self, repo, path, content):
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def read(self, repo, path):
        return (repo / path).read_text(encoding="utf-8")

    def sync(self, peer, *, baseline=None, pending=None, pre_push_check=None, pull_only=False):
        return git_engine.sync_repo(
            peer, repo_url=str(self.remote), scope="personal", sync_branch="main",
            baseline=baseline if baseline is not None else {"commit": self.initial},
            pending_local=pending or {}, conflicts_store=self.conflict_store,
            device_id=peer.name, retry_delays=(0, 0, 0), pre_push_check=pre_push_check, pull_only=pull_only,
        )

    def test_git_220_compatible_sync_and_status_commands(self):
        writer = self.root / "writer"
        consumer = self.root / "consumer"
        options = {"repo_url": str(self.remote), "device_id": writer.name}
        with patch.object(git_engine, "_git", wraps=git_engine._git) as git:
            for peer, pull_only in ((writer, False), (consumer, True)):
                result = self.sync(peer, baseline={}, pull_only=pull_only)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["local_commit"], self.initial)
            published = git_engine.publish_device_status(writer, payload={"version": 1}, **options)
            self.assertTrue(published["ok"], published)
            statuses = git_engine.fetch_device_statuses(consumer, repo_url=options["repo_url"])
            self.assertEqual(statuses, [{"device_id": writer.name, "version": 1}])
        unsupported = ("--initial-branch", "--end-of-options", "--no-write-fetch-head")
        for call in git.call_args_list:
            for arg in call.args[2:]:
                self.assertNotIn(arg.split("=", 1)[0], unsupported, call)

    def test_oid_rejects_options_without_invoking_git(self):
        with patch.object(git_engine, "_git") as git:
            for revision in ("--all", "-v", "", "HEAD\0", None):
                with self.subTest(revision=revision):
                    self.assertIsNone(git_engine._oid(self.a, revision))
            git.assert_not_called()

    def test_probe_does_not_change_either_branch(self):
        published = git_engine.publish_device_status(
            self.a, repo_url=str(self.remote), device_id="peer-a", payload={"version": 1})
        self.assertTrue(published["ok"], published)
        before = self.git(self.remote, "show-ref")
        result = git_engine.probe_repo(str(self.remote), device_id="peer-a")
        for key in ("ok", "branch_exists", "pull_ok", "push_ok", "status_read_ok", "status_write_ok"):
            self.assertTrue(result[key], result)
        self.assertFalse(result["write_verified"])
        self.assertEqual(self.git(self.remote, "show-ref"), before)
        missing = git_engine.probe_repo(str(self.remote), sync_branch="absent", device_id="peer-a")
        self.assertEqual(missing["error"], "missing_branch")
        self.assertFalse(missing["branch_exists"])

    def test_status_falls_back_to_fast_forward_when_receive_hook_declines_force_push(self):
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("""#!/bin/sh
while read -r old new ref; do
    case "$ref" in
        refs/heads/tower-status/*)
            case "$old" in
                *[!0]*) git merge-base --is-ancestor "$old" "$new" || exit 1 ;;
            esac
            ;;
    esac
done
""")
        hook.chmod(0o755)
        def publish(version):
            return git_engine.publish_device_status(
                self.a, repo_url=str(self.remote), device_id=self.a.name, payload={"version": version})

        first = publish(1)
        second = publish(2)
        self.assertTrue(first["ok"] and second["ok"], (first, second))
        self.assertEqual(self.git(self.remote, "rev-parse", second["commit"] + "^"), first["commit"])
        self.assertEqual(publish(2), second)
        self.assertEqual(git_engine.fetch_device_statuses(self.b, repo_url=str(self.remote)),
                         [{"device_id": self.a.name, "version": 2}])

    def test_authentication_failures_are_structured_and_redacted(self):
        real_run = subprocess.run

        def reject_fetch(*args, **kwargs):
            if "fetch" in args[0]:
                self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
                return subprocess.CompletedProcess(
                    args[0], 128, b"", b"fatal: Authentication failed for https://account:secret@example.test/")
            return real_run(*args, **kwargs)

        self.write(self.a, "skills/x/SKILL.md", "author's change\n")
        with patch.object(git_engine.subprocess, "run", side_effect=reject_fetch):
            result = self.sync(self.a)
        self.assertTrue(result["auth_error"], result)
        self.assertTrue(result["pending_publish"], result)
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(result["push_attempts"], 0)
        self.assertEqual(self.read(self.a, "skills/x/SKILL.md"), "author's change\n")
        self.assertTrue(self.sync(self.a)["ok"])

    def test_probe_reports_protection_when_the_server_exposes_it(self):
        protected = git_engine.GitError("branch_protected", "The server protects this branch.")
        with patch.object(git_engine, "_push", side_effect=protected):
            result = git_engine.probe_repo(str(self.remote), device_id="peer-a")
        self.assertTrue(result["branch_protected"], result)
        self.assertEqual(result["suggested_sync_branch"], "tower-sync")
        self.assertFalse(result["push_ok"])

    def test_peers_race_on_distinct_assets_and_retry_real_non_fast_forward(self):
        self.write(self.a, "skills/x/SKILL.md", "changed by A\n")
        self.write(self.b, "skills/y/SKILL.md", "changed by B\n")
        real_push = git_engine._push
        rejected = []
        checked = []

        def gate(scope, staged, deleted, total):
            checked.append((scope, self.read(staged, "skills/x/SKILL.md"),
                            (staged / "skills/y").exists(), deleted, total))
            return {"ok": True}

        def race(repo, url, oid, ref, **kwargs):
            if repo == self.a and not rejected:
                result = self.sync(self.b)
                self.assertTrue(result["ok"], result)
                with self.assertRaises(git_engine.GitError) as caught:
                    real_push(repo, url, oid, ref, **kwargs)
                rejected.append(caught.exception.code)
                raise caught.exception
            return real_push(repo, url, oid, ref, **kwargs)

        with patch.object(git_engine, "_push", side_effect=race):
            result = self.sync(self.a, pre_push_check=gate)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["push_attempts"], 2)
        self.assertEqual(rejected, ["non_fast_forward"])
        self.assertEqual(checked, [("personal", "changed by A\n", False, 0, 5)] * 2)
        self.assertEqual(result["conflicts"], [])
        self.assertTrue(self.sync(self.b)["files_synced"])
        for peer in (self.a, self.b):
            self.assertEqual(self.read(peer, "skills/x/SKILL.md"), "changed by A\n")
            self.assertEqual(self.read(peer, "skills/y/SKILL.md"), "changed by B\n")
            self.assertEqual(self.git(peer, "status", "--porcelain"), "")

    def test_exhausted_retries_resume_from_disk_without_caller_state(self):
        self.write(self.a, "skills/x/SKILL.md", "must survive\n")
        real_push = git_engine._push
        races = []

        def race(repo, url, oid, ref, **kwargs):
            if repo == self.a:
                races.append(len(races) + 1)
                self.write(self.b, "skills/y/SKILL.md", f"concurrent {len(races)}\n")
                result = self.sync(self.b)
                self.assertTrue(result["ok"], result)
            return real_push(repo, url, oid, ref, **kwargs)

        with patch.object(git_engine, "_push", side_effect=race), patch.object(git_engine, "sleep") as sleep:
            result = self.sync(self.a)
        self.assertEqual(races, [1, 2, 3, 4])
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(result["push_attempts"], 4)
        self.assertTrue(result["pending_publish"], result)
        self.assertEqual(result["error"], "non_fast_forward")
        self.assertEqual(self.read(self.a, "skills/x/SKILL.md"), "must survive\n")
        saved = self.git(self.a, "rev-parse", "refs/tower-sync/pending/main")
        self.assertEqual(saved, result["pending_local"]["commit"])
        self.assertEqual(self.git(self.a, "show", f"{saved}:skills/x/SKILL.md"), "must survive")
        resumed = self.sync(self.a, baseline={})
        self.assertTrue(resumed["ok"], resumed)
        self.assertFalse(resumed["pending_publish"])
        self.assertTrue(self.sync(self.b)["ok"])
        self.assertEqual(self.read(self.b, "skills/x/SKILL.md"), "must survive\n")
        self.assertEqual(self.read(self.a, "skills/y/SKILL.md"), "concurrent 4\n")
        self.assertEqual(self.git(self.a, "for-each-ref", "refs/tower-sync/pending"), "")

    def test_only_conflicted_asset_is_backed_up_and_restored(self):
        self.write(self.a, "skills/x/SKILL.md", "conflicting local x\n")
        self.write(self.a, "skills/x/local-only.txt", "keep the whole local asset\n")
        self.write(self.a, "skills/y/SKILL.md", "unrelated y\n")
        self.write(self.b, "skills/x/SKILL.md", "upstream x\n")
        self.write(self.b, "skills/z/SKILL.md", "new upstream z\n")
        self.assertTrue(self.sync(self.b)["ok"])
        result = self.sync(self.a)
        self.assertTrue(result["files_synced"], result)
        self.assertEqual([record["asset"] for record in result["conflicts"]], ["skills/x"])
        backup = Path(result["conflicts"][0]["backup_path"])
        self.assertTrue(backup.is_relative_to(self.conflict_store / "personal" / "skills" / "x"))
        self.assertEqual(self.read(backup, "local/skills/x/SKILL.md"), "conflicting local x\n")
        self.assertEqual(self.read(backup, "local/skills/x/local-only.txt"), "keep the whole local asset\n")
        self.assertEqual(self.read(self.a, "skills/x/SKILL.md"), "upstream x\n")
        self.assertFalse((self.a / "skills/x/local-only.txt").exists())
        self.assertEqual(self.read(self.a, "skills/z/SKILL.md"), "new upstream z\n")
        self.assertEqual(self.git(self.a, "status", "--porcelain"), "")
        self.assertTrue(self.sync(self.b)["ok"])
        self.assertEqual(self.read(self.b, "skills/y/SKILL.md"), "unrelated y\n")

    def test_non_overlapping_lines_of_one_asset_merge(self):
        original = "one\nline two\nline three\nline four\nfive\n"
        self.write(self.a, "skills/x/SKILL.md", original)
        self.assertTrue(self.sync(self.a)["ok"])
        self.assertTrue(self.sync(self.b)["ok"])
        self.write(self.a, "skills/x/SKILL.md", original.replace("one", "A"))
        self.write(self.b, "skills/x/SKILL.md", original.replace("five", "B"))
        self.assertTrue(self.sync(self.b)["ok"])
        result = self.sync(self.a)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["conflicts"], [])
        self.assertEqual(self.read(self.a, "skills/x/SKILL.md"), "A\nline two\nline three\nline four\nB\n")

    def test_edit_during_push_remains_available_for_the_next_sync(self):
        self.write(self.a, "skills/x/SKILL.md", "original x\nlocal first edit\n")
        self.write(self.b, "skills/x/SKILL.md", "remote edit\noriginal x\n")
        self.assertTrue(self.sync(self.b)["ok"])
        real_push = git_engine._push

        def edit(repo, url, oid, ref, **kwargs):
            current = self.read(repo, "skills/x/SKILL.md")
            self.assertEqual(current, "remote edit\noriginal x\nlocal first edit\n")
            self.write(repo, "skills/x/SKILL.md", current.replace("first", "second"))
            return real_push(repo, url, oid, ref, **kwargs)

        with patch.object(git_engine, "_push", side_effect=edit):
            result = self.sync(self.a)
        self.assertTrue(result["ok"], result)
        result = self.sync(self.a)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.read(self.a, "skills/x/SKILL.md"), "remote edit\noriginal x\nlocal second edit\n")
        self.assertEqual(self.git(self.remote, "show", "main:skills/x/SKILL.md"),
                         "remote edit\noriginal x\nlocal second edit")

    def test_gate_checks_readonly_object_bytes_even_after_checkout_changes(self):
        self.write(self.a, "skills/x/SKILL.md", "# Concurrent change\nUse bits-cli\n")
        (self.a / "skills/y/SKILL.md").unlink()
        real_apply = git_engine._apply_checkout

        def update_checkout(repo, head, snapshot, candidate):
            real_apply(repo, head, snapshot, candidate)
            self.write(repo, "skills/x/SKILL.md", "# Safe working copy\n")

        def gate(scope, staged, deleted, total):
            self.assertEqual((deleted, total), (1, 5))
            self.assertEqual(staged.stat().st_mode & 0o777, 0o500)
            self.assertEqual((staged / "skills/x/SKILL.md").stat().st_mode & 0o777, 0o400)
            self.assertFalse((staged / "skills/y").exists())
            return scanner.run_safety_gate(staged, scope=scope, deleted_count=deleted, total_managed=total)

        with patch.object(git_engine, "_apply_checkout", side_effect=update_checkout):
            result = self.sync(self.a, pre_push_check=gate)
        self.assertTrue(result["gate_blocked"], result)
        self.assertEqual(result["push_attempts"], 0)
        self.assertTrue(result["pending_publish"])
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), self.initial)
        self.assertEqual(self.read(self.a, "skills/x/SKILL.md"), "# Safe working copy\n")

    def test_new_checkout_and_unsafe_remote_link(self):
        fresh = self.root / "fresh"
        result = self.sync(fresh, baseline={})
        self.assertTrue(result["files_synced"], result)
        self.assertEqual(self.read(fresh, "skills/x/SKILL.md"), "original x\n")
        (self.b / "skills/x/unsafe").symlink_to("../../outside")
        self.git(self.b, "add", "skills/x/unsafe")
        self.git(self.b, "commit", "-m", "Unsafe upstream asset")
        self.git(self.b, "push", "origin", "main")
        result = self.sync(fresh)
        self.assertEqual(result["error"], "invalid_asset", result)
        self.assertFalse((fresh / "skills/x/unsafe").is_symlink())

    def test_pull_only_applies_remote_and_discards_local_work_without_publishing(self):
        consumer = self.root / "consumer"
        pending_ref = "refs/tower-sync/pending/main"

        def reject_publication(*args, **kwargs):
            self.fail("pull-only must not snapshot, gate, or publish local content")

        with patch.object(git_engine, "_snapshot", side_effect=reject_publication), \
             patch.object(git_engine, "_push", side_effect=reject_publication):
            first = self.sync(consumer, baseline={}, pull_only=True, pre_push_check=reject_publication)
            self.assertEqual(first["local_commit"], self.initial, first)
            self.assertTrue(first["files_synced"])
            self.assertEqual(self.read(consumer, "skills/x/SKILL.md"), "original x\n")

            self.write(consumer, "skills/x/SKILL.md", "consumer-only commit\n")
            self.git(consumer, "add", "skills/x/SKILL.md")
            self.git(consumer, "commit", "-m", "Consumer-only commit")
            self.git(consumer, "update-ref", pending_ref, "HEAD")
            self.write(consumer, "skills/y/SKILL.md", "staged consumer-only edit\n")
            self.git(consumer, "add", "skills/y/SKILL.md")
            self.write(consumer, "skills/legacy/SKILL.md", "untracked consumer-only file\n")
            self.write(self.b, "skills/x/SKILL.md", "new upstream version\n")
            self.git(self.b, "commit", "-am", "Update upstream skill")
            self.git(self.b, "push", "origin", "main")
            upstream = self.git(self.remote, "rev-parse", "main")

            result = self.sync(consumer, baseline=first["baseline"], pending={"commit": self.initial},
                               pull_only=True, pre_push_check=reject_publication)
        self.assertEqual(result, {
            "ok": True, "auth_error": False, "files_synced": True, "local_commit": upstream,
            "baseline": {"commit": upstream}, "pending_publish": False, "pending_local": {},
            "conflicts": [], "push_attempts": 0,
        })
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), upstream)
        self.assertEqual(self.git(consumer, "rev-parse", "HEAD"), upstream)
        self.assertEqual(self.git(consumer, "status", "--porcelain"), "")
        self.assertEqual(self.git(consumer, "for-each-ref", pending_ref), "")
        self.assertFalse(self.conflict_store.exists())
        self.assertFalse((consumer / "skills/legacy").exists())
        self.assertEqual(self.read(consumer, "skills/x/SKILL.md"), "new upstream version\n")

    def test_pull_only_rejects_rewritten_history_even_when_retry_has_no_baseline(self):
        consumer = self.root / "consumer"
        self.write(self.b, "skills/x/SKILL.md", "upstream fast-forward\n")
        self.git(self.b, "commit", "-am", "Advance upstream")
        self.git(self.b, "push", "origin", "main")
        accepted = self.sync(consumer, baseline={}, pull_only=True)
        self.assertTrue(accepted["ok"], accepted)

        self.git(self.b, "reset", "--hard", self.initial)
        self.write(self.b, "skills/x/SKILL.md", "replacement history\n")
        self.git(self.b, "commit", "-am", "Replace upstream history")
        self.git(self.b, "push", "--force", "origin", "main")
        for baseline in (accepted["baseline"], {}, {"commit": "f" * 40}):
            result = self.sync(consumer, baseline=baseline, pull_only=True)
            self.assertEqual(result["error"], "remote_history_changed", result)
            self.assertEqual(result["push_attempts"], 0)
            self.assertEqual(self.git(consumer, "rev-parse", "HEAD"), accepted["local_commit"])
            self.assertEqual(self.git(consumer, "rev-parse", "refs/tower-sync/upstream/main"),
                             accepted["local_commit"])
        self.assertEqual(self.read(consumer, "skills/x/SKILL.md"), "upstream fast-forward\n")

    def test_pull_only_rejects_unsafe_remote_before_overwriting_checkout(self):
        consumer = self.root / "consumer"
        self.assertTrue(self.sync(consumer, baseline={}, pull_only=True)["ok"])
        self.write(consumer, "skills/x/SKILL.md", "local pending edit\n")
        (self.b / "skills/x/unsafe").symlink_to("../../outside")
        self.git(self.b, "add", "skills/x/unsafe")
        self.git(self.b, "commit", "-m", "Unsafe upstream asset")
        self.git(self.b, "push", "origin", "main")
        result = self.sync(consumer, pull_only=True)
        self.assertEqual(result["error"], "invalid_asset", result)
        self.assertEqual(self.read(consumer, "skills/x/SKILL.md"), "local pending edit\n")
        self.assertFalse((consumer / "skills/x/unsafe").is_symlink())

    def test_remote_deletions_propagate_and_other_layouts_publish(self):
        (self.a / "skills/x/SKILL.md").unlink()
        (self.a / "rules/general.md").unlink()
        self.write(self.a, "clis/tool.json", '{"version": 2}\n')
        self.write(self.a, "plugins/sample/plugin.json", '{"version": 2}\n')
        self.write(self.a, "skills/y/__pycache__/cache.pyc", "cache")
        self.write(self.a, "skills/y/node_modules/lib/file", "cache")
        self.write(self.a, "skills/y/.DS_Store", "cache")
        self.write(self.a, "shared-manifest.json", '{"ignored_by_engine": true}\n')
        result = self.sync(self.a)
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.sync(self.b)["ok"])
        self.assertFalse((self.b / "skills/x/SKILL.md").exists())
        self.assertFalse((self.b / "rules/general.md").exists())
        self.assertEqual(self.read(self.b, "clis/tool.json"), '{"version": 2}\n')
        self.assertEqual(self.read(self.b, "plugins/sample/plugin.json"), '{"version": 2}\n')
        expected = {"clis/tool.json", "plugins/sample/plugin.json", "skills/y/SKILL.md"}
        self.assertEqual(set(self.git(self.remote, "ls-tree", "-r", "--name-only", "main").splitlines()), expected)

    def test_device_snapshots_are_independent_and_single_commit(self):
        def publish(peer, version):
            result = git_engine.publish_device_status(
                peer, repo_url=str(self.remote), device_id=peer.name,
                payload={"files_synced": version, "host_reload_boundary": {"codex": "new_session"}},
            )
            self.assertTrue(result["ok"], result)
            return result["commit"]

        self.assertEqual(git_engine.fetch_device_statuses(self.a, repo_url=str(self.remote)), [])
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            first_a, first_b = list(executor.map(lambda peer: publish(peer, 1), (self.a, self.b)))
            new_a, new_b = list(executor.map(lambda peer: publish(peer, 2), (self.a, self.b)))
        self.assertNotEqual(first_a, new_a)
        self.assertNotEqual(first_b, new_b)
        for ref in ("tower-status/peer-a", "tower-status/peer-b"):
            self.assertEqual(self.git(self.remote, "rev-list", "--count", ref), "1")
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), self.initial)
        statuses = git_engine.fetch_device_statuses(self.a, repo_url=str(self.remote))
        self.assertEqual({row["device_id"]: row["files_synced"] for row in statuses}, {"peer-a": 2, "peer-b": 2})
        self.git(self.remote, "update-ref", "-d", "refs/heads/tower-status/peer-b")
        statuses = git_engine.fetch_device_statuses(self.a, repo_url=str(self.remote))
        self.assertEqual([row["device_id"] for row in statuses], ["peer-a"])

    def test_rollback_publishes_a_forward_commit_and_preserves_history(self):
        self.write(self.a, "skills/x/SKILL.md", "a new version\n")
        self.write(self.a, "skills/z/SKILL.md", "a new skill\n")
        advanced = self.sync(self.a)
        self.assertTrue(advanced["ok"], advanced)
        previous = advanced["baseline"]["commit"]
        history = git_engine.list_history(self.a, limit=2)
        self.assertEqual([entry["commit"] for entry in history], [previous, self.initial])
        self.assertEqual(history[0]["subject"], "Sync Tower capabilities")
        rollback = git_engine.rollback_to_commit(self.a, commit_sha=self.initial, sync_branch="main")
        self.assertTrue(rollback["ok"], rollback)
        self.assertTrue(rollback["pending_publish"])
        self.assertEqual(self.git(self.a, "rev-parse", "HEAD^"), previous)
        self.assertEqual(self.git(self.a, "rev-parse", "HEAD^{tree}"),
                         self.git(self.a, "rev-parse", f"{self.initial}^{{tree}}"))
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), previous)
        published = self.sync(self.a, baseline=advanced["baseline"])
        self.assertTrue(published["ok"], published)
        self.assertEqual(self.git(self.remote, "rev-parse", "main^"), previous)
        self.assertTrue(self.sync(self.b)["ok"])
        self.assertEqual(self.read(self.b, "skills/x/SKILL.md"), "original x\n")
        self.assertFalse((self.b / "skills/z/SKILL.md").exists())
