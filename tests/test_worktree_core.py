import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import project_groups
from tatai.core import worktree
from tatai.storage import prune_ephemeral_files, upsert_observed_sessions
from tatai.storage.stores import get_worktree_store


class GitWorktreeFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'})
        env.start()
        self.addCleanup(env.stop)
        self.data = self.root / 'data'
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-b', 'main')
        self.git(self.repo, 'config', 'user.name', 'Tower Tests')
        self.git(self.repo, 'config', 'user.email', 'tower@example.test')
        (self.repo / 'example.txt').write_text('base\n')
        self.commit(self.repo, 'base')
        self.store = get_worktree_store(self.data)
        self.claude_config = self.root / 'claude.json'
        config = patch('scripts.claude_launch.CLAUDE_CONFIG', self.claude_config)
        config.start()
        self.addCleanup(config.stop)
        self.addCleanup(worktree.clear_worktree_estimate_cache)
        self.addCleanup(project_groups.invalidate_git_root_cache)

    def git(self, cwd, *args, check=True):
        return subprocess.run(
            ['git', '-C', str(cwd), *args], check=check, capture_output=True, text=True,
        )

    def commit(self, cwd, message):
        self.git(cwd, 'add', '-A')
        self.git(cwd, 'commit', '-m', message)
        return self.git(cwd, 'rev-parse', 'HEAD').stdout.strip()

    def create(self, session_id='1234567890-session', **kwargs):
        row = worktree.create_worktree(self.repo, session_id=session_id, store=self.store, **kwargs)
        self.assertTrue(row['ok'], row)
        return row, Path(row['worktree_path'])

    def snapshot(self):
        index = self.repo / '.git' / 'index'
        return {
            'index': index.read_bytes(),
            'index_mtime': index.stat().st_mtime_ns,
            'head': (self.repo / '.git' / 'HEAD').read_bytes(),
            'main': self.git(self.repo, 'rev-parse', 'HEAD').stdout,
            'tracked': (self.repo / 'example.txt').read_bytes(),
            'entries': sorted(path.name for path in self.repo.iterdir()),
            'merge_head': (self.repo / '.git' / 'MERGE_HEAD').exists(),
        }


class RemoteSyncErrorTests(GitWorktreeFixture):
    def test_sanitize_error_detail_removes_controls_and_redacts_before_truncating(self):
        detail = worktree.sanitize_error_detail(
            '\x00\x07\x1b[31mfetch\x1b[0m\tfailed\n'
            'https://alice:demo-pass@example.test/ and http://demo-user@example.test/\n'
            'Authorization: Basic demo-basic\nAuthorization:\n  Basic demo-folded\n'
            'Bearer demo-bearer ghp_demo_pat glpat-demo_token glpat_demo_token x-access-token:demo-access'
        )
        self.assertEqual(detail, 'fetch\tfailed\nhttps://***@example.test/ and http://***@example.test/\n'
                         'Authorization: ***\nAuthorization:***\nBearer *** *** *** *** x-access-token:***')
        self.assertIsNone(worktree.sanitize_error_detail('\x00\x7f\n '))
        truncated = worktree.sanitize_error_detail('ghp_demo_really_long_value ' + 'a' * 80, max_chars=30)
        self.assertTrue(truncated.startswith('*** '))
        self.assertTrue(truncated.endswith('…（已截断）'))
        self.assertEqual(len(truncated), 30)

    def test_fetch_failure_and_checkout_change_return_diagnostic_detail(self):
        self.git(self.repo, 'config', 'branch.main.remote', 'origin')
        self.git(self.repo, 'config', 'branch.main.merge', 'refs/heads/main')
        with patch.object(worktree, '_fetch_deploy_commit', side_effect=worktree.WorktreeError(
            'fatal: failed to reach https://user:demo-password@example.test/repo (timed out)',
        )):
            result = worktree.sync_main_with_remote_before_deploy(self.repo, store=self.store)
        self.assertEqual(result['blocker'], 'remote_fetch_failed')
        self.assertIn('https://***@example.test/repo (timed out)', result['error_detail'])
        self.assertNotIn('demo-password', result['error_detail'])

        (self.repo / 'dirty.txt').touch()
        changed = worktree.sync_main_with_remote_before_deploy(self.repo, store=self.store)
        self.assertEqual(changed['blocker'], 'main_checkout_changed')
        self.assertIn('dirty.txt', changed['error_detail'])

    def test_post_deploy_push_records_stderr_and_porcelain_hook_failure(self):
        remote = self.root / 'remote.git'
        self.git(self.root, 'init', '--bare', str(remote))
        self.git(self.repo, 'remote', 'add', 'origin', str(remote))
        self.git(self.repo, 'config', 'branch.main.remote', 'origin')
        self.git(self.repo, 'config', 'branch.main.merge', 'refs/heads/main')
        hook = remote / 'hooks' / 'pre-receive'
        hook.write_text("#!/bin/sh\necho 'Release policy X7 blocked ghp_demo_hook_token' >&2\nexit 1\n")
        hook.chmod(0o755)
        result = worktree.push_main_to_remote(self.repo, store=self.store)
        self.assertEqual((result['state'], result['blocker']), ('blocked', 'remote_push_failed'))
        self.assertIn('Release policy X7 blocked ***', result['error_detail'])
        self.assertIn('pre-receive hook declined', result['error_detail'])
        self.assertNotIn('demo_hook_token', result['error_detail'])


class MainAutoCommitTests(GitWorktreeFixture):
    def test_full_commit_adds_modifies_and_removes_files_without_pushing(self):
        removed = self.repo / 'removed.txt'
        removed.write_text('previous version\n')
        before = self.commit(self.repo, 'add file to be removed')
        remote = self.root / 'remote.git'
        self.git(self.root, 'clone', '--bare', str(self.repo), str(remote))
        self.git(self.repo, 'remote', 'add', 'origin', str(remote))
        remote_refs = self.git(remote, 'show-ref').stdout
        hook = self.repo / '.git' / 'hooks' / 'pre-push'
        hook.write_text('#!/bin/sh\ntouch .git/pre-push-called\nexit 1\n')
        hook.chmod(0o755)

        removed.unlink()
        (self.repo / 'example.txt').write_text('deployed version\n')
        (self.repo / 'added.txt').write_text('new file\n')
        result = worktree.auto_commit_main_after_deploy(self.repo, expected_branch='main', store=self.store)

        self.assertTrue(result['ok'], result)
        self.assertEqual((result['state'], result['branch'], result['file_count'], result['pushed']),
                         ('committed', 'main', 3, False))
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(), result['commit'])
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD^').stdout.strip(), before)
        self.assertEqual(self.git(self.repo, 'log', '-1', '--format=%s').stdout.strip(),
                         'chore(deploy): align main after full deployment (main)')
        self.assertEqual(self.git(self.repo, 'diff-tree', '--no-commit-id', '--name-status', '-r', 'HEAD').stdout,
                         'A\tadded.txt\nM\texample.txt\nD\tremoved.txt\n')
        self.assertEqual(worktree.dirty_files(self.repo), [])
        self.assertEqual(self.git(remote, 'show-ref').stdout, remote_refs)
        self.assertFalse((self.repo / '.git' / 'pre-push-called').exists())

    def test_clean_or_no_net_change_skips_without_an_empty_commit(self):
        before = self.snapshot()
        result = worktree.auto_commit_main_after_deploy(self.repo, store=self.store)
        self.assertEqual((result['ok'], result['state'], result['reason'], result['commit'], result['pushed']),
                         (True, 'skipped', 'clean', before['main'].strip(), False))
        self.assertEqual(self.snapshot(), before)

        tracked = self.repo / 'example.txt'
        tracked.write_text('intermediate staged content\n')
        self.git(self.repo, 'add', 'example.txt')
        tracked.write_bytes(before['tracked'])
        self.assertTrue(worktree.dirty_files(self.repo))
        self.assertEqual(worktree.auto_commit_main_after_deploy(self.repo, store=self.store), result)
        self.assertEqual(worktree.dirty_files(self.repo), [])

    def test_busy_main_skips_before_scanning_and_keeps_checkout_untouched(self):
        (self.repo / 'example.txt').write_text('another session is writing\n')
        before = self.snapshot()
        with patch.object(worktree, 'scan_unsafe_main_commit_files') as scan:
            result = worktree.auto_commit_main_after_deploy(
                self.repo, active_main_fn=lambda root: ['other'] if root == str(self.repo) else [], store=self.store,
            )
        self.assertEqual((result['ok'], result['state'], result['blocker'], result['branch'], result['pushed']),
                         (False, 'blocked', 'main_checkout_busy', 'main', False))
        scan.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_git_operations_wrong_branch_and_detached_head_block_commit(self):
        (self.repo / 'example.txt').write_text('pending\n')
        marker = self.repo / '.git' / 'MERGE_HEAD'
        marker.write_text(self.git(self.repo, 'rev-parse', 'HEAD').stdout)
        operation = worktree.auto_commit_main_after_deploy(self.repo, expected_branch='other', store=self.store)
        self.assertEqual(operation['blocker'], 'main_operation_in_progress')
        marker.unlink()
        mismatch = worktree.auto_commit_main_after_deploy(self.repo, expected_branch='other', store=self.store)
        self.assertEqual((mismatch['blocker'], mismatch['branch']), ('branch_mismatch', 'main'))
        self.git(self.repo, 'checkout', '--detach')
        before = self.snapshot()
        detached = worktree.auto_commit_main_after_deploy(self.repo, store=self.store)
        self.assertEqual((detached['blocker'], detached['branch']), ('branch_mismatch', None))
        self.assertEqual(self.snapshot(), before)

    def test_unsafe_scan_blocks_entire_commit_without_touching_worktree_or_index(self):
        files = ('.env', '.env.local', '.env.example', '.env.sample', '.env.template', 'nested/private.pem',
                 'nested/id_ed25519', 'nested/cloud-credentials.json', 'nested/client-secret.yaml', '.npmrc',
                 '.ui-audit/screens/screenshot.png', 'build/cache', 'dist/package', '.data/state',
                 'nested/__pycache__/cache', 'nested/cached.pyc', 'nested/test_security_audit.py',
                 'nested/secrets_helper.py')
        for name in files:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'fixture\n')
        large_path = self.repo / 'nested' / 'large.dat'
        with large_path.open('wb') as large:
            large.truncate(worktree.DEFAULT_AUTO_COMMIT_MAX_UNTRACKED_BYTES + 1)
        (self.repo / 'large-link').symlink_to(large_path)
        self.git(self.repo, 'add', '-f', '--', 'nested/private.pem')
        before = self.snapshot()
        before_status = worktree.dirty_files(self.repo)

        scan = worktree.scan_unsafe_main_commit_files(self.repo)
        self.assertTrue(scan['has_changes'])
        self.assertFalse(scan['safe'])
        self.assertEqual(scan['dirty_count'], len(files) + 2)
        expected = {
            'unsafe_secret_files': ['.env', '.env.local', '.npmrc', 'nested/private.pem', 'nested/id_ed25519',
                                    'nested/cloud-credentials.json', 'nested/client-secret.yaml'],
            'unignored_artifact_dirs': ['.ui-audit/screens/screenshot.png', 'build/cache', 'dist/package',
                                        '.data/state', 'nested/__pycache__/cache', 'nested/cached.pyc'],
            'oversized_untracked_files': ['nested/large.dat'],
        }
        for kind, paths in expected.items():
            self.assertCountEqual(scan['details'][kind], paths)
        result = worktree.auto_commit_main_after_deploy(self.repo, store=self.store)
        self.assertEqual((result['state'], result['blocker'], result['blockers'], result['pushed']),
                         ('blocked', 'unsafe_secret_files', list(expected), False))
        self.assertEqual(result['flagged_files'], scan['flagged_files'])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(worktree.dirty_files(self.repo), before_status)

    def test_scan_uses_rename_destinations_and_ignores_deletions(self):
        existing = self.repo / 'legacy-secret.txt'
        existing.write_text('rename source\n')
        (self.repo / 'old.pem').write_text('deleted from worktree\n')
        (self.repo / 'old.key').write_text('deleted from index\n')
        self.commit(self.repo, 'legacy tracked files')
        self.git(self.repo, 'config', 'status.renames', 'true')
        self.git(self.repo, 'mv', 'legacy-secret.txt', 'renamed\n你好.txt')
        self.git(self.repo, 'mv', 'example.txt', 'new.key')
        self.git(self.repo, 'rm', 'old.key')
        (self.repo / 'old.pem').unlink()
        scan = worktree.scan_unsafe_main_commit_files(self.repo)
        self.assertEqual(scan['dirty_count'], 4)
        self.assertEqual(scan['flagged_files'], ['new.key'])
        self.assertEqual(scan['details']['unsafe_secret_files'], ['new.key'])

    def test_hook_failure_restores_original_index_including_partially_staged_changes(self):
        tracked = self.repo / 'example.txt'
        tracked.write_text('previously staged version\n')
        self.git(self.repo, 'add', 'example.txt')
        tracked.write_text('working version\n')
        pending = self.repo / 'pending.txt'
        pending.write_text('untracked change\n')
        hook = self.repo / '.git' / 'hooks' / 'pre-commit'
        hook.write_text('#!/bin/sh\ntouch .git/pre-commit-called\nexit 1\n')
        hook.chmod(0o755)
        before = self.snapshot()

        result = worktree.auto_commit_main_after_deploy(self.repo, store=self.store)

        self.assertEqual((result['ok'], result['state'], result['blocker'], result['pushed']),
                         (False, 'blocked', 'commit_failed', False))
        self.assertTrue((self.repo / '.git' / 'pre-commit-called').exists())
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.git(self.repo, 'show', ':example.txt').stdout, 'previously staged version\n')
        self.assertEqual(pending.read_text(), 'untracked change\n')


class WorktreeCoreTests(GitWorktreeFixture):
    def test_worktree_settings_persist_and_reject_non_boolean_values(self):
        merge = 'auto_merge_on_complete'
        commit = 'auto_commit_main_after_deploy'
        isolated = 'enforce_isolated_writes'
        sync = 'sync_remote_before_deploy'
        self.assertEqual(self.store.get_settings(), {merge: True, commit: True, isolated: True, sync: True})
        self.assertEqual(
            self.store.set_settings({merge: False}), {merge: False, commit: True, isolated: True, sync: True},
        )
        self.assertEqual(
            self.store.set_settings({commit: False}), {merge: False, commit: False, isolated: True, sync: True},
        )
        self.assertEqual(
            self.store.set_settings({merge: True, commit: False, sync: False}),
            {merge: True, commit: False, isolated: True, sync: False},
        )
        for key in (merge, commit, sync):
            for invalid in (None, 0, 1, 'false', [], {}):
                with self.subTest(key=key, invalid=invalid), self.assertRaises(ValueError):
                    self.store.set_settings({key: invalid})
        with self.assertRaises(ValueError):
            self.store.set_settings({merge: False, 'unknown': True})
        self.assertEqual(
            get_worktree_store(self.data).get_settings(), {merge: True, commit: False, isolated: True, sync: False},
        )

    def test_inspect_no_changes_leaves_both_checkouts_untouched(self):
        row, path = self.create()
        (self.repo / 'example.txt').write_text('uncommitted main changes\n')
        main_before = self.snapshot()
        index = Path(self.git(path, 'rev-parse', '--absolute-git-dir').stdout.strip()) / 'index'
        index_before = index.read_bytes(), index.stat().st_mtime_ns

        with patch.object(worktree, '_repo_lock') as lock, \
                patch.object(worktree, 'dirty_files', wraps=worktree.dirty_files) as probe:
            result = worktree.inspect_no_changes(row, target_branch='refs/heads/main', store=self.store)
        lock.assert_not_called()
        probe.assert_called_once_with(str(path))
        self.assertEqual(result, {
            'no_changes': True, 'target_branch': 'main', 'head_commit': row['base_commit'],
            'merged_commit': row['base_commit'], 'merge_changes': worktree._collect_merge_changes(
                self.repo, row['base_commit'], row['base_commit'], row['base_commit'], already_merged=True,
            ),
        })
        self.assertEqual(self.snapshot(), main_before)
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), index_before)
        self.assertNotIn('merged_commit', self.store.get_worktree(row['session_id'])['meta'])

    def test_inspect_no_changes_defers_changes_operations_and_errors(self):
        row, path = self.create()
        for branch in ('missing', row['branch_name']):
            self.assertIsNone(worktree.inspect_no_changes(row, target_branch=branch, store=self.store))
        git_dir = Path(self.git(path, 'rev-parse', '--absolute-git-dir').stdout.strip())
        operation = git_dir / 'CHERRY_PICK_HEAD'
        operation.write_text(row['base_commit'] + '\n')
        self.assertIsNone(worktree.inspect_no_changes(row, store=self.store))
        operation.unlink()
        for exc in (worktree.WorktreeError('Git status failed'), OSError('unavailable')):
            with patch.object(worktree, 'dirty_files', side_effect=exc):
                self.assertIsNone(worktree.inspect_no_changes(row, store=self.store))
        self.assertIsNone(worktree.inspect_no_changes({**row, 'worktree_path': str(path / 'missing')}, store=self.store))
        (path / 'example.txt').write_text('isolated changes\n')
        self.assertIsNone(worktree.inspect_no_changes(row, store=self.store))
        self.commit(path, 'Unmerged isolated changes')
        self.assertIsNone(worktree.inspect_no_changes(row, store=self.store))

    def test_auto_merge_no_changes_and_disabled_recheck_do_not_commit(self):
        row, path = self.create()
        self.assertIs(row['meta']['auto_merge_on_complete'], True)
        before = self.snapshot()
        skip = worktree.auto_merge_worktree(row, store=self.store, active_main_fn=lambda root: [root])
        self.assertEqual((skip['state'], skip['reason']), ('skipped', 'no_changes'))
        self.assertEqual(skip['merge_changes'], {
            'summary': '无新增代码改动', 'summary_source': 'empty', 'commit_count': 0, 'file_count': 0,
            'commits': [], 'files_preview': [], 'auto_saved_only': False,
        })
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(worktree._commit(path, 'HEAD'), row['base_commit'])
        self.store.update_worktree_meta(row['session_id'], {'auto_merge_on_complete': False})
        (path / 'pending.txt').write_text('pending\n')
        skip = worktree.auto_merge_worktree(row, store=self.store)
        self.assertEqual((skip['state'], skip['reason']), ('skipped', 'disabled'))
        self.assertEqual(worktree._commit(path, 'HEAD'), row['base_commit'])
        self.assertEqual(worktree.dirty_files(path), ['pending.txt'])

    def test_auto_merge_saves_changes_and_keeps_checkout_for_another_turn(self):
        row, path = self.create()
        for idx in (1, 2):
            (path / 'example.txt').write_text(f'turn {idx}\n')
            (path / 'added.txt').write_text(f'untracked or modified in turn {idx}\n')
            merged = worktree.auto_merge_worktree(row, store=self.store)
            self.assertTrue(merged['ok'], merged)
            self.assertEqual((merged['state'], merged['merge_mode_used'], merged['auto_committed']),
                             ('merged', 'ff-only', True))
            self.assertEqual((merged['status'], merged['blockers'], merged['conflict_files']), ('merged', [], []))
            self.assertEqual((self.repo / 'example.txt').read_text(), f'turn {idx}\n')
            self.assertEqual(worktree._commit(self.repo, 'HEAD'), merged['merged_commit'])
            self.assertEqual(worktree._commit(path, 'HEAD'), merged['merged_head'])
            self.assertEqual(merged['head_commit'], merged['merged_head'])
            self.assertEqual(worktree._branch(path), row['branch_name'])
            saved = self.store.get_worktree(row['session_id'])
            self.assertEqual(saved['status'], 'active')
            self.assertEqual(saved['meta']['merged_target'], 'main')
            self.assertEqual(saved['meta']['auto_merge']['merged_commit'], merged['merged_commit'])
            changes = merged['merge_changes']
            self.assertEqual(changes, saved['meta']['last_merge_changes'])
            self.assertEqual((changes['summary'], changes['summary_source']), ('', ''))
            self.assertTrue(changes['auto_saved_only'])
            self.assertEqual((changes['commit_count'], changes['file_count']), (1, 2))
            self.assertEqual(worktree.dirty_files(path), [])
        self.assertTrue((self.repo / 'added.txt').is_file())

    def test_auto_merge_recognizes_retained_manual_squash(self):
        row, path = self.create()
        (path / 'example.txt').write_text('squashed\n')
        self.commit(path, 'squash me')
        merged = worktree.merge_worktree(row, mode='squash', cleanup_after=False, store=self.store)
        self.assertTrue(merged['ok'], merged)
        before = self.snapshot()
        result = worktree.auto_merge_worktree(row, store=self.store)
        self.assertEqual((result['state'], result['reason']), ('skipped', 'no_changes'))
        self.assertEqual(self.snapshot(), before)

    def test_auto_merge_no_changes_reuses_previous_merge_summary(self):
        row, path = self.create()
        (path / 'example.txt').write_text('first turn\n')
        self.commit(path, '保留首轮改动')
        merged = worktree.auto_merge_worktree(row, store=self.store)
        self.assertEqual(merged['state'], 'merged')
        original = merged['merge_changes']
        self.assertEqual((original['summary'], original['summary_source']), ('保留首轮改动', 'commit'))
        inspected = worktree.inspect_no_changes(merged['record'], store=self.store)
        self.assertEqual(inspected['merge_changes'], original)

        result = worktree.auto_merge_worktree(merged['record'], store=self.store)

        self.assertEqual((result['state'], result['reason']), ('skipped', 'no_changes'))
        self.assertEqual(result['merge_changes'], original)
        self.assertEqual(self.store.get_worktree(row['session_id'])['meta']['last_merge_changes'], original)

    def test_auto_merge_uses_original_branch_when_main_checkout_switches(self):
        self.git(self.repo, 'branch', 'original')
        row, path = self.create(base_ref='original')
        (self.repo / 'example.txt').write_text('local main changes\n')
        (path / 'example.txt').write_text('isolated changes\n')
        before = self.snapshot()
        merged = worktree.auto_merge_worktree(row, store=self.store, active_main_fn=lambda root: [root])
        self.assertTrue(merged['ok'], merged)
        self.assertEqual(merged['target_branch'], 'original')
        self.assertEqual(self.git(self.repo, 'show', 'original:example.txt').stdout, 'isolated changes\n')
        self.assertEqual(self.snapshot(), before)

    def test_auto_merge_busy_and_dirty_main_leave_both_checkouts_untouched(self):
        row, path = self.create()
        (path / 'pending.txt').write_text('pending\n')
        for blocker in ('main_checkout_busy', 'main_repo_dirty'):
            with self.subTest(blocker=blocker):
                if blocker == 'main_repo_dirty':
                    (self.repo / 'example.txt').write_text('unsaved main\n')
                before = self.snapshot()
                result = worktree.auto_merge_worktree(
                    row, store=self.store, active_main_fn=lambda root: blocker == 'main_checkout_busy',
                )
                self.assertEqual(result['blocker'], blocker)
                meta = self.store.get_worktree(row['session_id'])['meta']
                self.assertEqual(meta['auto_merge']['state'], 'queued')
                self.assertEqual(meta['auto_merge']['retry_count'], 0)
                self.assertTrue(meta['auto_merge_armed'])
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(worktree._commit(path, 'HEAD'), row['base_commit'])
                self.assertEqual(self.git(path, 'status', '--porcelain').stdout, '?? pending.txt\n')

    def test_auto_merge_conflict_leaves_main_untouched_and_records_conflict(self):
        row, path = self.create()
        (self.repo / 'example.txt').write_text('main\n')
        self.commit(self.repo, 'main change')
        (path / 'example.txt').write_text('worktree\n')
        before = self.snapshot()
        result = worktree.auto_merge_worktree(row, store=self.store)
        self.assertEqual((result['state'], result['blocker'], result['conflict_files']),
                         ('blocked', 'merge_conflict', ['example.txt']))
        self.assertEqual(result['status'], 'blocked')
        self.assertTrue(result['auto_committed'])
        self.assertEqual(result['head_commit'], worktree._commit(path, 'HEAD'))
        self.assertIsNone(result['merged_commit'])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((path / 'example.txt').read_text(), 'worktree\n')
        self.assertEqual(worktree.dirty_files(path), [])
        self.assertEqual(self.store.get_worktree(row['session_id'])['meta']['auto_merge']['blocker'], 'merge_conflict')

    def test_auto_merge_refuses_in_progress_operations_and_changed_branch(self):
        row, path = self.create()
        before = self.snapshot()
        (path / 'pending.txt').write_text('new\n')
        gitdir = Path(self.git(path, 'rev-parse', '--absolute-git-dir').stdout.strip())
        marker = gitdir / 'CHERRY_PICK_HEAD'
        marker.write_text(row['base_commit'] + '\n')
        result = worktree.auto_merge_worktree(row, store=self.store)
        self.assertEqual(result['blocker'], 'worktree_dirty')
        self.assertTrue(marker.is_file())
        marker.unlink()
        self.git(path, 'switch', '--detach')
        result = worktree.auto_merge_worktree(row, store=self.store)
        self.assertEqual(result['blocker'], 'worktree_branch_changed')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.git(path, 'status', '--porcelain').stdout, '?? pending.txt\n')

    def test_auto_merge_hook_failure_leaves_main_untouched_and_records_error(self):
        row, path = self.create()
        (path / 'new.txt').write_text('new\n')
        hook = self.repo / '.git' / 'hooks' / 'pre-commit'
        hook.write_text('#!/bin/sh\necho tower-hook-rejected >&2\nexit 1\n')
        hook.chmod(0o755)
        before = self.snapshot()
        result = worktree.auto_merge_worktree(row, store=self.store)
        self.assertEqual((result['state'], result['blocker']), ('blocked', 'git_error'))
        self.assertIn('tower-hook-rejected', result['message'])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(worktree._commit(path, 'HEAD'), row['base_commit'])
        self.assertEqual((path / 'new.txt').read_text(), 'new\n')
        self.assertEqual(self.store.get_worktree(row['session_id'])['meta']['auto_merge']['blocker'], 'git_error')

    def legacy_preview(self, row):
        run_git = worktree._git

        def emulate_old_git(cwd, *args, **kw):
            if args[:2] == ('merge-tree', '--write-tree'):
                return subprocess.CompletedProcess(args, 129, b'', b'error: unknown option')
            return run_git(cwd, *args, **kw)

        with patch.object(worktree, '_git', side_effect=emulate_old_git):
            return worktree.preview_merge(row)

    def test_preflight_size_cache_thresholds_preferences_and_low_disk(self):
        worktree.clear_worktree_estimate_cache()
        disk_usage = shutil._ntuple_diskusage
        with patch.object(worktree.shutil, 'disk_usage', return_value=disk_usage(100, 0, 100)), \
                patch.object(worktree, '_git_stdout', wraps=worktree._git_stdout) as stream:
            thresholds = {'min_remaining_disk_bytes': 0, 'max_checkout_bytes': 5, 'max_tracked_files': 1}
            first = worktree.preflight_worktree(self.repo, store=self.store, thresholds=thresholds)
            self.assertEqual(first['estimated_checkout_bytes'], 5)
            self.assertEqual(first['tracked_file_count'], 1)
            self.assertFalse(first['default_enable_worktree'])
            self.assertFalse(first['force_confirm_low_disk'])
            self.assertTrue(first['needs_disk_confirm'])
            self.assertEqual(len(first['confirm_reasons']), 2)
            self.assertTrue(first['git_history_shared'])
            self.store.set_repo_preference(self.repo, 'wait_main')
            second = worktree.preflight_worktree(self.repo, store=self.store, thresholds=thresholds)
            self.assertFalse(second['needs_disk_confirm'])
            self.assertEqual(second['repo_preference'], 'wait_main')
            self.assertEqual(stream.call_count, 1)
            third = worktree.preflight_worktree(self.repo, store=self.store, thresholds={
                **thresholds, 'max_disk_free_ratio': 0.04,
            })
            self.assertTrue(third['needs_disk_confirm'])
            self.assertTrue(third['force_confirm_low_disk'])
            fourth = worktree.preflight_worktree(self.repo, store=self.store, thresholds={
                **thresholds, 'min_remaining_disk_bytes': 96,
            })
            self.assertTrue(fourth['force_confirm_low_disk'])
            worktree.clear_worktree_estimate_cache()
            worktree.preflight_worktree(self.repo, store=self.store, thresholds=thresholds)
            self.assertEqual(stream.call_count, 2)
        self.assertFalse(worktree.preflight_worktree(self.root, store=self.store)['is_git_repo'])

    def test_smart_default_grouping_and_quota_with_linked_checkouts(self):
        row, path = self.create(title='Fix: path [ab] !')
        self.assertEqual(row['branch_name'], 'tower/1234567890-fix-path-ab')
        self.assertEqual(self.store.managed_total_bytes(), 5)
        self.assertEqual(project_groups.project_root(str(path)), str(self.repo))
        self.assertEqual(worktree.resolve_repo_root(path), str(self.repo))
        (self.repo / 'main.local').write_text('unsaved')
        (self.repo / 'nested').mkdir()
        sessions = [
            {'session_id': 'main', 'cwd': str(self.repo / 'nested'), 'status': 'running'},
            {'session_id': row['session_id'], 'cwd': str(self.repo), 'status': 'running'},
            {'session_id': 'linked', 'cwd': str(path)},
            {'session_id': 'done', 'cwd': str(self.repo), 'status': 'completed'},
        ]
        limits = {'max_total_quota_bytes': 9, 'min_remaining_disk_bytes': 0}
        with patch.object(worktree.shutil, 'disk_usage', return_value=shutil._ntuple_diskusage(1000, 0, 1000)):
            preview = worktree.preflight_worktree(path, store=self.store, active_sessions=sessions, thresholds=limits)
            isolated = worktree.preflight_worktree(path, store=self.store, active_sessions=sessions[1:], thresholds=limits)
        self.assertEqual(preview['repo_root'], str(self.repo))
        self.assertEqual(preview['active_main_sessions'], sessions[:1])
        self.assertEqual(preview['active_worktree_sessions'], sessions[1:3])
        self.assertTrue(preview['default_enable_worktree'])
        self.assertTrue(preview['main_concurrency_warning'])
        self.assertTrue(isolated['default_enable_worktree'])
        self.assertFalse(isolated['main_concurrency_warning'])
        self.assertTrue(preview['main_dirty'])
        self.assertEqual(preview['main_dirty_files'], ['main.local'])
        self.assertTrue(preview['needs_disk_confirm'])
        self.assertTrue(any('总配额' in reason for reason in preview['confirm_reasons']))

    def test_create_pins_selected_commit_ignores_main_dirt_and_resolves_collision(self):
        self.git(self.repo, 'branch', 'selected')
        (self.repo / 'example.txt').write_text('new main\n')
        self.commit(self.repo, 'other head')
        (self.repo / 'example.txt').write_text('dirty main\n')
        row, path = self.create(title='测试', base_ref='selected')
        second, _ = self.create(session_id='1234567890-another', title='测试', base_ref='selected')
        self.assertNotEqual(row['branch_name'], second['branch_name'])
        self.assertTrue(second['branch_name'].startswith(row['branch_name'] + '-'))
        self.assertEqual((path / 'example.txt').read_text(), 'base\n')
        self.assertEqual((self.repo / 'example.txt').read_text(), 'dirty main\n')
        repeat, _ = self.create()
        self.assertEqual(repeat['worktree_path'], str(path))

    def test_create_failure_rolls_back_after_checkout_hook(self):
        hooks = self.root / 'hooks'
        hooks.mkdir()
        post_checkout = hooks / 'post-checkout'
        post_checkout.write_text('#!/bin/sh\nexit 1\n')
        post_checkout.chmod(0o700)
        self.git(self.repo, 'config', 'core.hooksPath', str(hooks))
        result = worktree.create_worktree(self.repo, session_id='broken', store=self.store)
        self.assertFalse(result['ok'], result)
        row = self.store.get_worktree('broken')
        self.assertEqual(row['status'], 'broken')
        self.assertFalse(Path(row['worktree_path']).exists())
        self.assertEqual(self.git(self.repo, 'branch', '--list', 'tower/*').stdout, '')
        self.assertEqual(self.store.managed_total_bytes(), 0)

    def test_status_diff_filter_and_output_limit(self):
        row, path = self.create()
        (path / 'example.txt').write_text('committed\n')
        commit = self.commit(path, 'isolated change')
        (path / 'example.txt').write_text('staged\n')
        self.git(path, 'add', 'example.txt')
        (path / 'example.txt').write_text('unstaged\n')
        (path / 'new [file].txt').write_text('untracked\n')
        status = worktree.get_worktree_status(row)
        self.assertEqual(status['ahead_count'], 1)
        self.assertEqual(status['behind_count'], 0)
        self.assertEqual(status['unmerged_commits'], [{'commit': commit, 'subject': 'isolated change'}])
        self.assertCountEqual(status['uncommitted_files'], ['example.txt', 'new [file].txt'])
        self.assertGreater(status['disk_bytes'], 0)
        diff = worktree.get_worktree_diff(row)
        self.assertEqual({item['kind'] for item in diff['files']}, {'committed', 'staged', 'unstaged', 'untracked'})
        for text in ('+committed', '+staged', '+unstaged', '+untracked'):
            self.assertIn(text, diff['diff'])
        self.assertEqual(diff['commits'][0]['commit'], commit)
        filtered = worktree.get_worktree_diff(row, file_path='new [file].txt')
        self.assertIn('+untracked', filtered['diff'])
        self.assertNotIn('+staged', filtered['diff'])
        truncated = worktree.get_worktree_diff(row, max_chars=11)
        self.assertTrue(truncated['truncated'])
        self.assertEqual(len(truncated['diff']), 11)
        with self.assertRaises(ValueError):
            worktree.get_worktree_diff(row, file_path='../example.txt')

    def test_modern_preview_conflict_and_clean_preview_leave_main_index_intact(self):
        row, path = self.create()
        (path / 'example.txt').write_text('isolated\n')
        self.commit(path, 'isolated')
        (self.repo / 'separate.txt').write_text('independent change\n')
        self.commit(self.repo, 'main independent change')
        before = self.snapshot()
        clean = worktree.preview_merge(row)
        self.assertTrue(clean['can_merge'], clean)
        self.assertFalse(clean['can_fast_forward'])
        self.assertTrue(self.legacy_preview(row)['can_merge'])
        self.assertEqual(self.snapshot(), before)
        (self.repo / 'example.txt').write_text('conflicting main\n')
        self.commit(self.repo, 'conflict')
        before = self.snapshot()
        conflict = worktree.preview_merge(row)
        self.assertFalse(conflict['can_merge'])
        self.assertEqual(conflict['conflict_files'], ['example.txt'])
        self.assertIn('merge_conflict', conflict['blockers'])
        blocked = worktree.merge_worktree(row, store=self.store)
        self.assertFalse(blocked['ok'])
        self.assertEqual(blocked['conflict_files'], ['example.txt'])
        self.assertEqual(self.snapshot(), before)

        legacy = self.legacy_preview(row)
        self.assertFalse(legacy['can_merge'], legacy)
        self.assertEqual(legacy['conflict_files'], ['example.txt'])
        self.assertEqual(self.snapshot(), before)

    def test_legacy_preview_blocks_divergent_renames(self):
        row, path = self.create()
        self.git(path, 'mv', 'example.txt', 'isolated.txt')
        self.commit(path, 'isolated rename')
        self.git(self.repo, 'mv', 'example.txt', 'main.txt')
        self.commit(self.repo, 'main rename')
        index = self.repo / '.git' / 'index'
        before = index.read_bytes(), index.stat().st_mtime_ns
        result = self.legacy_preview(row)
        self.assertFalse(result['can_merge'], result)
        self.assertIn('merge_conflict', result['blockers'])
        self.assertTrue({'isolated.txt', 'main.txt'} <= set(result['conflict_files']))
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)

    def test_merge_fast_forward_off_checkout_preserves_dirty_main(self):
        self.git(self.repo, 'branch', 'target')
        row, path = self.create()
        (path / 'example.txt').write_text('isolated\n')
        head = self.commit(path, 'isolated')
        (self.repo / 'example.txt').write_text('main dirty\n')
        before = self.snapshot()
        result = worktree.merge_worktree(row, target_branch='target', mode='ff-only', store=self.store)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['status'], 'cleaned')
        self.assertEqual(self.git(self.repo, 'rev-parse', 'target').stdout.strip(), head)
        self.assertEqual(result['merge_changes']['commits'], [{'hash': head[:8], 'subject': 'isolated'}])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(path.exists())
        self.assertEqual(self.store.get_worktree(row['session_id'])['status'], 'cleaned')
        self.assertEqual(project_groups.project_root(str(path)), str(path))

    def test_merge_commit_and_ff_only_divergence(self):
        row, path = self.create()
        (path / 'worktree.txt').write_text('isolated\n')
        isolated = self.commit(path, 'isolated')
        (self.repo / 'main.txt').write_text('main\n')
        main = self.commit(self.repo, 'main')
        self.assertIn('not_fast_forward', worktree.preview_merge(row, mode='ff-only')['blockers'])
        result = worktree.merge_worktree(row, mode='merge', cleanup_after=False, store=self.store)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git(self.repo, 'rev-list', '--parents', '-n', '1', 'HEAD').stdout.split()[1:], [main, isolated])
        changes = result['merge_changes']
        self.assertEqual(changes['summary'], 'isolated')
        self.assertEqual((changes['commit_count'], changes['file_count']), (1, 1))
        self.assertEqual(changes['files_preview'], ['worktree.txt'])
        self.assertTrue(path.exists())
        self.assertFalse(worktree.get_worktree_status(result['record'])['has_unmerged_unpushed'])

    def test_squash_commit_dirty_and_keep_main_clean(self):
        row, path = self.create()
        (path / 'example.txt').write_text('new content\n')
        self.assertIn('worktree_dirty', worktree.preview_merge(row, mode='squash')['blockers'])
        result = worktree.merge_worktree(
            row, mode='squash', commit_dirty=True, commit_message='squash work', store=self.store,
        )
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['status'], 'cleaned')
        self.assertEqual((self.repo / 'example.txt').read_text(), 'new content\n')
        self.assertEqual(self.git(self.repo, 'log', '-1', '--format=%s').stdout.strip(), 'squash work')
        self.assertEqual(self.git(self.repo, 'rev-list', '--count', 'HEAD').stdout.strip(), '2')
        self.assertFalse(path.exists())
        self.assertEqual(self.store.managed_total_bytes(), 0)

    def test_squash_collects_source_commits_and_net_files_before_cleanup(self):
        row, path = self.create()
        (path / 'example.txt').write_text('transient change\n')
        first = self.commit(path, '临时修改')
        (path / 'example.txt').write_text('base\n')
        (path / 'new\nfile.txt').write_text('net change\n')
        second = self.commit(path, '修复合回转录')
        (path / 'generated.txt').write_text('auto saved\n')
        result = worktree.merge_worktree(row, mode='squash', commit_dirty=True, store=self.store)
        self.assertTrue(result['ok'], result)
        self.assertFalse(path.exists())
        self.assertNotEqual(result['merged_commit'], second)
        changes = result['merge_changes']
        self.assertEqual((changes['summary'], changes['summary_source']), ('修复合回转录', 'commit'))
        self.assertEqual((changes['commit_count'], changes['file_count']), (3, 2))
        self.assertEqual(changes['commits'][1:], [
            {'hash': second[:8], 'subject': '修复合回转录'}, {'hash': first[:8], 'subject': '临时修改'},
        ])
        self.assertEqual(changes['files_preview'], ['generated.txt', 'new\nfile.txt'])

    def test_deferred_deploy_reuses_merge_summary_or_falls_back_for_legacy_records(self):
        for cleanup, status in ((False, 'merged'), (True, 'cleaned')):
            with self.subTest(status=status):
                row, path = self.create(session_id=f'{status}-session')
                (path / 'example.txt').write_text(f'{status} changes\n')
                self.commit(path, f'Prepare {status}')
                merged = worktree.merge_worktree(row, cleanup_after=cleanup, store=self.store)
                self.assertTrue(merged['ok'], merged)
                self.assertEqual(merged['status'], status)
                original = merged['merge_changes']
                self.assertEqual(original['summary'], f'Prepare {status}')

                options = {'deferred_deploy': {'requested': True}, 'cleanup_after': False, 'store': self.store}
                repeated = worktree.merge_worktree(merged['record'], **options)
                self.assertTrue(repeated['ok'], repeated)
                self.assertTrue(repeated['already_merged'])
                self.assertEqual(repeated['merge_changes'], original)
                self.assertEqual(repeated['record']['meta']['last_merge_changes'], original)

                legacy_meta = dict(repeated['record']['meta'])
                del legacy_meta['last_merge_changes']
                legacy = self.store.update_worktree(row['session_id'], meta=legacy_meta)
                result = worktree.merge_worktree(legacy, **options)
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['merge_changes'], {})
                self.assertNotIn('last_merge_changes', result['record']['meta'])

    def test_first_manual_merge_of_empty_worktree_reports_no_changes(self):
        row, _ = self.create()
        result = worktree.merge_worktree(row, store=self.store)
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['already_merged'])
        changes = result['merge_changes']
        self.assertEqual((changes['summary'], changes['summary_source']), ('无新增代码改动', 'empty'))
        self.assertEqual((changes['commit_count'], changes['file_count']), (0, 0))
        self.assertEqual(result['record']['meta']['last_merge_changes'], changes)

    def test_merge_changes_counts_beyond_previews_and_finds_older_subject(self):
        row, path = self.create()
        (path / 'oldest.txt').write_text('oldest\n')
        subject = '有效标题' * 50
        self.commit(path, subject)
        mechanical = ('Save Worktree changes', 'Squash branch', 'Merge branch main', 'Merge commit abc')
        for index in range(12):
            (path / f'{index:02d}.txt').write_text('mechanical\n')
            self.commit(path, mechanical[index % len(mechanical)])
        result = worktree.merge_worktree(row, store=self.store)
        self.assertTrue(result['ok'], result)
        changes = result['merge_changes']
        self.assertEqual((changes['commit_count'], changes['file_count']), (13, 13))
        self.assertEqual((len(changes['commits']), len(changes['files_preview'])), (12, 8))
        self.assertEqual(changes['summary'], subject[:160])
        self.assertFalse(changes['auto_saved_only'])

    def test_merge_changes_falls_back_to_merged_range_and_tolerates_git_errors(self):
        before = worktree._commit(self.repo, 'HEAD')
        (self.repo / 'actual.txt').write_text('merged\n')
        merged = self.commit(self.repo, '实际合回提交')
        changes = worktree._collect_merge_changes(self.repo, before, before, merged)
        self.assertEqual((changes['commit_count'], changes['summary']), (1, '实际合回提交'))
        for error in (worktree.WorktreeError, OSError):
            with self.subTest(error=error), patch.object(worktree, '_commit_list', side_effect=error):
                self.assertEqual(worktree._collect_merge_changes(self.repo, before, merged, merged), {})

    def test_failed_merge_and_squash_commits_restore_main_checkout(self):
        for mode, hook_name in (('merge', 'commit-msg'), ('squash', 'pre-commit')):
            with self.subTest(mode=mode):
                row, path = self.create(session_id=mode)
                (path / 'example.txt').write_text(f'{mode} content\n')
                (path / 'isolated.txt').write_text('isolated new file\n')
                head = self.commit(path, mode)
                before = self.snapshot()
                index_tree = self.git(self.repo, 'write-tree').stdout

                hook = self.repo / '.git' / 'hooks' / hook_name
                hook.write_text('#!/bin/sh\necho "test hook rejected commit" >&2\nexit 1\n')
                hook.chmod(0o700)
                try:
                    result = worktree.merge_worktree(row, mode=mode, store=self.store)
                finally:
                    hook.unlink()

                self.assertFalse(result['ok'], result)
                self.assertIn('test hook rejected commit', result['error'])
                after = self.snapshot()
                for field in ('head', 'main', 'tracked', 'entries', 'merge_head'):
                    self.assertEqual(after[field], before[field], field)
                self.assertEqual(self.git(self.repo, 'write-tree').stdout, index_tree)
                self.assertEqual(worktree.dirty_files(self.repo), [])
                for marker in ('MERGE_HEAD', 'MERGE_MSG', 'SQUASH_MSG'):
                    self.assertFalse((self.repo / '.git' / marker).exists(), marker)
                self.assertEqual(self.git(path, 'rev-parse', 'HEAD').stdout.strip(), head)
                self.assertEqual(self.store.get_worktree(mode)['status'], 'active')

    def test_dirty_main_and_non_checked_out_merge_blockers(self):
        row, path = self.create()
        self.git(self.repo, 'branch', 'target')
        (path / 'example.txt').write_text('change\n')
        self.commit(path, 'isolated')
        (self.repo / 'example.txt').write_text('main dirty\n')
        (self.repo / 'staged.txt').write_text('staged\n')
        self.git(self.repo, 'add', 'staged.txt')
        before = self.snapshot()
        result = worktree.merge_worktree(row, store=self.store)
        self.assertFalse(result['ok'])
        self.assertIn('main_repo_dirty', result['blockers'])
        result = worktree.merge_worktree(row, target_branch='target', mode='merge', store=self.store)
        self.assertIn('target_requires_checkout', result['blockers'])
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(path.exists())

    def test_preview_reports_bounded_main_dirty_paths_without_writing_index(self):
        row, path = self.create()
        (path / 'isolated.txt').write_text('isolated\n')
        self.commit(path, 'isolated')
        (self.repo / 'example.txt').write_text('unstaged\n')
        (self.repo / 'staged.txt').write_text('staged\n')
        self.git(self.repo, 'add', 'staged.txt')
        for i in range(22):
            (self.repo / f'untracked {i:02d}.txt').write_text('untracked\n')
        before = self.snapshot()

        self.assertEqual(worktree.dirty_file_summary(self.repo, 3), {
            'files': ['example.txt', 'staged.txt', 'untracked 00.txt'], 'count': 24,
        })
        preview = worktree.preview_merge(row)
        self.assertEqual(preview['blockers'], ['main_repo_dirty'])
        self.assertEqual(preview['main_dirty_count'], 24)
        self.assertEqual(len(preview['main_dirty_files']), 20)
        self.assertEqual(preview['main_dirty_files'][:3], ['example.txt', 'staged.txt', 'untracked 00.txt'])
        self.assertEqual(self.snapshot(), before)

    def test_stash_merge_restores_staged_unstaged_and_untracked_changes(self):
        (self.repo / 'example.txt').write_text('older stash\n')
        self.git(self.repo, 'stash', 'push', '-m', 'previous user stash')
        old_stash = self.git(self.repo, 'stash', 'list', '--format=%H').stdout
        row, path = self.create()
        (path / 'isolated.txt').write_text('isolated\n')
        head = self.commit(path, 'isolated')
        (self.repo / 'example.txt').write_text('user staged\n')
        self.git(self.repo, 'add', 'example.txt')
        (self.repo / 'example.txt').write_text('user unstaged\n')
        (self.repo / 'untracked.txt').write_text('user untracked\n')

        result = worktree.stash_and_merge_worktree(row, cleanup_after=False, store=self.store)

        self.assertTrue(result['ok'], result)
        self.assertFalse(result['stash_preserved'])
        self.assertEqual(result['merged_commit'], head)
        self.assertEqual(self.git(self.repo, 'show', ':example.txt').stdout, 'user staged\n')
        self.assertEqual((self.repo / 'example.txt').read_text(), 'user unstaged\n')
        self.assertEqual((self.repo / 'untracked.txt').read_text(), 'user untracked\n')
        self.assertEqual(self.git(self.repo, 'status', '--porcelain').stdout, 'MM example.txt\n?? untracked.txt\n')
        self.assertEqual(self.git(self.repo, 'stash', 'list', '--format=%H').stdout, old_stash)

    def test_stash_merge_keeps_commit_and_recovery_ref_after_restore_conflict(self):
        row, path = self.create()
        (path / 'example.txt').write_text('merged version\n')
        head = self.commit(path, 'isolated')
        (self.repo / 'example.txt').write_text('user version\n')
        (self.repo / 'untracked.txt').write_text('user untracked\n')
        (self.repo / 'user link').symlink_to('untracked.txt')

        result = worktree.merge_worktree(row, stash_main=True, cleanup_after=False, store=self.store)

        self.assertTrue(result['ok'], result)
        self.assertTrue(result['stash_preserved'])
        self.assertIn('stash_error', result)
        self.assertEqual(result['merged_commit'], head)
        self.assertEqual(self.store.get_worktree(row['session_id'])['meta']['merged_commit'], head)
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(), head)
        self.assertEqual(self.git(self.repo, 'status', '--porcelain').stdout, '')
        self.assertEqual((self.repo / 'example.txt').read_text(), 'merged version\n')
        stash = result['stash_ref']
        self.assertEqual(self.git(self.repo, 'rev-parse', 'stash@{0}').stdout.strip(), stash)
        self.assertEqual(self.git(self.repo, 'show', stash + ':example.txt').stdout, 'user version\n')
        self.assertEqual(self.git(self.repo, 'show', stash + '^3:untracked.txt').stdout, 'user untracked\n')
        self.assertEqual(self.git(self.repo, 'show', stash + '^3:user link').stdout, 'untracked.txt')

    def test_stash_merge_preserves_stash_when_untracked_path_becomes_tracked(self):
        row, path = self.create()
        (path / 'collision.txt').write_text('merged file\n')
        head = self.commit(path, 'isolated')
        (self.repo / 'collision.txt').write_text('user file\n')
        (self.repo / 'example.txt').write_text('user draft\n')

        result = worktree.stash_and_merge_worktree(row, cleanup_after=False, store=self.store)

        self.assertTrue(result['ok'], result)
        self.assertTrue(result['stash_preserved'])
        self.assertIn('collision.txt', result['stash_error'])
        self.assertEqual(result['merged_commit'], head)
        self.assertEqual(self.git(self.repo, 'status', '--porcelain').stdout, '')
        self.assertEqual((self.repo / 'collision.txt').read_text(), 'merged file\n')
        self.assertEqual(self.git(self.repo, 'show', result['stash_ref'] + '^3:collision.txt').stdout, 'user file\n')

    def test_stash_merge_failure_rolls_back_and_restores_main_changes(self):
        row, path = self.create()
        (path / 'isolated.txt').write_text('isolated\n')
        self.commit(path, 'isolated')
        (self.repo / 'example.txt').write_text('user staged\n')
        self.git(self.repo, 'add', 'example.txt')
        (self.repo / 'example.txt').write_text('user unstaged\n')
        (self.repo / 'untracked.txt').write_text('user untracked\n')
        head = self.git(self.repo, 'rev-parse', 'HEAD').stdout
        hook = self.repo / '.git' / 'hooks' / 'commit-msg'
        hook.write_text('#!/bin/sh\necho "test hook rejected commit" >&2\nexit 1\n')
        hook.chmod(0o700)

        result = worktree.stash_and_merge_worktree(row, mode='merge', store=self.store)

        self.assertFalse(result['ok'], result)
        self.assertIn('test hook rejected commit', result['error'])
        self.assertFalse(result['stash_preserved'])
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout, head)
        self.assertEqual(self.git(self.repo, 'show', ':example.txt').stdout, 'user staged\n')
        self.assertEqual((self.repo / 'example.txt').read_text(), 'user unstaged\n')
        self.assertEqual((self.repo / 'untracked.txt').read_text(), 'user untracked\n')
        self.assertEqual(self.git(self.repo, 'status', '--porcelain').stdout, 'MM example.txt\n?? untracked.txt\n')
        self.assertEqual(self.git(self.repo, 'stash', 'list').stdout, '')
        self.assertFalse((self.repo / '.git' / 'MERGE_HEAD').exists())
        self.assertTrue(path.exists())
        self.assertEqual(self.store.get_worktree(row['session_id'])['status'], 'active')

    def test_remove_requires_force_for_dirty_and_unprotected_commits(self):
        row, path = self.create(host='claude')
        (path / 'new.txt').write_text('new\n')
        result = worktree.remove_worktree(row, store=self.store)
        self.assertTrue(result['requires_force'])
        self.assertTrue(result['has_uncommitted'])
        self.commit(path, 'new')
        result = worktree.remove_worktree(row, store=self.store)
        self.assertTrue(result['requires_force'])
        self.assertTrue(result['has_unmerged_unpushed'])
        with patch('scripts.claude_launch.revoke_trusted_folder', create=True) as revoke:
            result = worktree.remove_worktree(row, store=self.store, force=True)
            revoke.assert_called_once_with(str(path))
        self.assertTrue(result['ok'], result)
        self.assertFalse(path.exists())
        self.assertEqual(self.git(self.repo, 'branch', '--list', row['branch_name']).stdout, '')

    def test_pushed_commit_is_protected_and_branch_can_be_retained(self):
        row, path = self.create()
        (path / 'new.txt').write_text('new\n')
        head = self.commit(path, 'new')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/saved', head)
        self.assertFalse(worktree.get_worktree_status(row)['has_unmerged_unpushed'])
        result = worktree.remove_worktree(row, store=self.store, delete_branch=False)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git(self.repo, 'rev-parse', row['branch_name']).stdout.strip(), head)

    def test_remove_team_worktree_revokes_claude_trust(self):
        row, path = self.create(host='team')
        self.claude_config.write_text(json.dumps({'projects': {
            str(path): {'hasTrustDialogAccepted': True, 'keptSetting': True},
            str(self.repo): {'hasTrustDialogAccepted': True},
        }}))
        for _ in range(2):
            result = worktree.remove_worktree(row, store=self.store)
            self.assertTrue(result['ok'], result)
            self.assertFalse(path.exists())
            self.assertEqual(json.loads(self.claude_config.read_text())['projects'], {
                str(path): {'keptSetting': True},
                str(self.repo): {'hasTrustDialogAccepted': True},
            })

    def test_external_and_out_of_scope_checkouts_are_never_removed(self):
        path = self.root / 'external'
        self.git(self.repo, 'worktree', 'add', '-b', 'external', str(path))
        external = worktree.inspect_external_worktree(path, data_dir=self.data)
        self.assertFalse(external['managed_by_tower'])
        self.assertEqual(external['repo_root'], str(self.repo))
        self.assertEqual(external['branch_name'], 'external')
        self.assertFalse(worktree.remove_worktree(external, force=True, store=self.store)['ok'])
        falsely_managed = {**external, 'managed_by_tower': True, 'session_id': 'forged'}
        self.assertFalse(worktree.remove_worktree(falsely_managed, force=True, store=self.store)['ok'])
        self.assertTrue(path.is_dir())
        _, managed = self.create()
        self.assertIsNone(worktree.inspect_external_worktree(managed, data_dir=self.data))
        nested_manual = managed.parent / 'manual'
        self.git(self.repo, 'worktree', 'add', '-b', 'manual', str(nested_manual))
        falsely_managed.update(worktree_path=str(nested_manual), branch_name='manual')
        self.assertFalse(worktree.remove_worktree(falsely_managed, force=True, store=self.store)['ok'])
        self.assertTrue(nested_manual.is_dir())

    def test_reconcile_orphan_preserves_branch_and_invalidates_cached_group(self):
        row, path = self.create()
        self.assertEqual(project_groups.project_root(str(path)), str(self.repo))
        external = self.root / 'external'
        self.git(self.repo, 'worktree', 'add', '-b', 'external', str(external))
        shutil.rmtree(external)
        shutil.rmtree(path)
        result = worktree.reconcile_worktrees(self.store)
        self.assertEqual(result, {'orphaned': [row['session_id']], 'errors': {}})
        self.assertEqual(self.store.get_worktree(row['session_id'])['status'], 'orphaned')
        self.assertEqual(self.store.managed_total_bytes(), 0)
        self.assertNotIn(str(path), self.git(self.repo, 'worktree', 'list', '--porcelain').stdout)
        self.assertIn(str(external), self.git(self.repo, 'worktree', 'list', '--porcelain').stdout)
        self.assertTrue(self.git(self.repo, 'branch', '--list', row['branch_name']).stdout)
        self.assertEqual(project_groups.project_root(str(path)), str(path))

    def test_reconcile_queues_interrupted_merge_and_preserves_conflict_resolution(self):
        interrupted, _ = self.create('interrupted', meta={'auto_merge': {
            'state': 'merging', 'target_branch': 'main', 'attempt': 2,
        }})
        pending = {'state': 'resolving_conflict', 'conflict_files': ['example.txt']}
        resolving, _ = self.create('resolving', meta={'auto_merge': pending})
        self.assertEqual(worktree.reconcile_worktrees(self.store), {'orphaned': [], 'errors': {}})
        recovered = self.store.get_worktree(interrupted['session_id'])['meta']['auto_merge']
        self.assertEqual((recovered['state'], recovered['target_branch'], recovered['attempt']), ('queued', 'main', 2))
        self.assertIn('服务重启后已重新排队', recovered['message'])
        self.assertEqual(self.store.get_worktree(resolving['session_id'])['meta']['auto_merge'], pending)

    def test_gc_expires_merged_checkout_and_cleans_branch_trust_and_project_cache(self):
        with patch('tatai.storage.stores.time.time', return_value=1000):
            row, path = self.create('expired', host='claude')
            (path / 'new.txt').write_text('merged\n')
            result = worktree.auto_merge_worktree(row, store=self.store)
            self.assertTrue(result['ok'], result)
        self.claude_config.write_text(json.dumps({'projects': {
            str(path): {'hasTrustDialogAccepted': True},
        }}))
        self.assertEqual(project_groups.project_root(str(path)), str(self.repo))

        now = 1000 + worktree.DEFAULT_IDLE_CLEANUP_SECONDS
        result = worktree.gc_idle_worktrees(self.store, now=now)

        self.assertEqual(result, {'cleaned': ['expired'], 'skipped': [], 'errors': {}})
        self.assertFalse(path.exists())
        saved = self.store.get_worktree('expired')
        self.assertEqual(saved['status'], 'cleaned')
        self.assertEqual(saved['meta']['gc'], {'reason': 'idle_expired', 'cleaned_at': now})
        self.assertFalse(self.git(self.repo, 'branch', '--list', row['branch_name']).stdout)
        self.assertFalse(json.loads(self.claude_config.read_text())['projects'].get(str(path)))
        self.assertEqual(project_groups.project_root(str(path)), str(path))
        self.assertEqual((self.repo / 'new.txt').read_text(), 'merged\n')

    def test_gc_quota_uses_lru_and_latest_activity_timestamp(self):
        with patch('tatai.storage.stores.time.time', return_value=1000):
            touched, touched_path = self.create('touched', meta={'auto_merge': {'state': 'skipped', 'at': 1300}})
        with patch('tatai.storage.stores.time.time', return_value=1100):
            old, old_path = self.create('least-recent')
        with patch('tatai.storage.stores.time.time', return_value=1200):
            recent, recent_path = self.create('recent')
        quota = touched['size_bytes'] + recent['size_bytes']

        result = worktree.gc_idle_worktrees(self.store, now=1400, quota_bytes=quota)

        self.assertEqual(result['cleaned'], ['least-recent'])
        self.assertCountEqual(result['skipped'], ['recent', 'touched'])
        self.assertFalse(result['errors'])
        self.assertFalse(old_path.exists())
        self.assertTrue(touched_path.is_dir() and recent_path.is_dir())
        self.assertEqual(self.store.managed_total_bytes(), quota)
        self.assertEqual(self.store.get_worktree(old['session_id'])['meta']['gc']['reason'], 'quota_lru')

    def test_gc_preserves_unsafe_checkouts_even_when_expired_and_over_quota(self):
        protected = {
            'bound-running': {'bound_session_id': 'bound'}, 'direct-running': {},
            'queued': {'auto_merge': {'state': 'queued'}},
            'merging': {'auto_merge': {'state': 'merging'}},
            'resolving': {'auto_merge': {'state': 'resolving_conflict'}},
            'deploy-queued': {'deploy_handoff': {'state': 'queued'}},
            'deploy-started': {'deploy_handoff': {'state': 'started'}},
            'dirty': {}, 'unmerged': {}, 'pushed': {}, 'abandoned': {},
        }
        paths = {}
        with patch('tatai.storage.stores.time.time', return_value=1000):
            for sid, meta in protected.items():
                _, paths[sid] = self.create(sid, meta=meta)
            self.store.update_worktree('abandoned', status='abandoned')
            self.store.create_worktree(
                'external', repo_root=str(self.repo), worktree_path=str(self.root / 'external'),
                branch_name='external', base_ref='main', base_commit=worktree._commit(self.repo, 'HEAD'),
                host='codex', managed_by_tower=False, status='active', meta={},
            )
        paths['external'] = self.root / 'external'
        self.git(self.repo, 'worktree', 'add', '-b', 'external', str(paths['external']))
        (paths['dirty'] / 'pending.txt').write_text('dirty\n')
        (paths['unmerged'] / 'example.txt').write_text('unmerged\n')
        self.commit(paths['unmerged'], 'unmerged')
        (paths['pushed'] / 'example.txt').write_text('pushed\n')
        head = self.commit(paths['pushed'], 'pushed')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/saved', head)

        result = worktree.gc_idle_worktrees(
            self.store, active_session_ids=('bound', 'direct-running'), idle_seconds=0, quota_bytes=0, now=2000,
        )

        self.assertEqual(result['cleaned'], [])
        self.assertCountEqual(result['skipped'], paths)
        self.assertFalse(result['errors'])
        for path in paths.values():
            self.assertTrue(path.is_dir(), path)

    def test_gc_does_not_treat_prior_merge_receipt_as_proof_for_new_pushed_commit(self):
        row, path = self.create('second-turn')
        (path / 'example.txt').write_text('merged first turn\n')
        result = worktree.auto_merge_worktree(row, store=self.store)
        self.assertTrue(result['ok'], result)
        (path / 'example.txt').write_text('pushed second turn\n')
        head = self.commit(path, 'second turn')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/saved', head)

        result = worktree.gc_idle_worktrees(self.store, quota_bytes=0)

        self.assertEqual(result, {'cleaned': [], 'skipped': ['second-turn'], 'errors': {}})
        self.assertTrue(path.is_dir())

    def test_gc_protects_started_deployment_until_the_deploy_session_finishes(self):
        sid, deploy_sid = 'deployed-worktree', 'deployment-session'
        _, path = self.create(sid, meta={
            'deploy_handoff': {'state': 'started', 'deploy_session_id': deploy_sid},
        })

        active = worktree.gc_idle_worktrees(self.store, active_session_ids=(deploy_sid,), idle_seconds=0)
        self.assertEqual(active, {'cleaned': [], 'skipped': [sid], 'errors': {}})
        self.assertTrue(path.is_dir())

        finished = worktree.gc_idle_worktrees(self.store, idle_seconds=0)
        self.assertEqual(finished, {'cleaned': [sid], 'skipped': [], 'errors': {}})
        self.assertFalse(path.exists())
        self.assertEqual(self.store.get_worktree(sid)['status'], 'cleaned')

    def test_gc_skips_when_merge_is_queued_during_status_check(self):
        row, path = self.create('newly-queued')
        inspect = worktree.get_worktree_status

        def status_and_queue(record):
            result = inspect(record)
            self.store.update_worktree_meta(row['session_id'], {'auto_merge': {'state': 'queued'}})
            return result

        with patch.object(worktree, 'get_worktree_status', side_effect=status_and_queue):
            result = worktree.gc_idle_worktrees(self.store, quota_bytes=0)
        self.assertEqual(result, {'cleaned': [], 'skipped': ['newly-queued'], 'errors': {}})
        self.assertTrue(path.is_dir())

    def test_storage_prune_runs_gc_and_protects_persisted_running_session(self):
        active_id = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        with patch('tatai.storage.stores.time.time', return_value=1000):
            _, expired = self.create('expired')
            _, active = self.create('reserved', meta={'bound_session_id': active_id})
            upsert_observed_sessions(self.data, [{'session_id': active_id, 'provider': 'codex', 'status': 'running'}])
        now = 1000 + worktree.DEFAULT_IDLE_CLEANUP_SECONDS
        prune_ephemeral_files(self.data, now=now, dry_run=True)
        self.assertTrue(expired.is_dir())

        result = prune_ephemeral_files(self.data, now=now)

        self.assertEqual(result['worktree_gc'], {'cleaned': ['expired'], 'skipped': ['reserved'], 'errors': {}})
        self.assertTrue(active.is_dir())
        self.assertFalse(expired.exists())

    def test_unborn_head_repo_preflight_and_create_worktree(self):
        empty_repo = self.root / 'empty-repo'
        empty_repo.mkdir()
        self.git(empty_repo, 'init')

        preflight = worktree.preflight_worktree(empty_repo, store=self.store)
        self.assertFalse(preflight['is_git_repo'])
        self.assertTrue(preflight['unborn_head'])
        self.assertFalse(preflight['default_enable_worktree'])
        self.assertFalse(preflight['main_concurrency_warning'])

        created = worktree.create_worktree(empty_repo, session_id='unborn-head-test', store=self.store)
        self.assertFalse(created['ok'])
        self.assertIn('尚无任何提交', created['error'])
