import base64
from concurrent.futures import ThreadPoolExecutor
import json
import shutil
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import inline_images as images
import server
from tatai.core import transcripts as core_transcripts
from tatai import paths

SID = "01a13466-d540-77d1-aa45-31a91ffb6766"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7n8AAAAASUVORK5CYII=")


class InlineImageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.source = self.folder / "role-view.png"
        self.source.write_bytes(PNG)
        self.cache = self.folder / "board"

    def capture(self, text, first=0):
        return images.capture_images(text, SID, "2026-10-14T07:25:01Z", 42, first, self.cache)

    def test_local_image_is_exposed_only_by_numeric_message_endpoint(self):
        refs, locations = self.capture(f"![新版角色阅读入口]({self.source})")
        self.assertEqual(refs, [dict(source=str(self.source), url=f"/api/sessions/{SID}/images/42/0")])
        self.assertEqual(images.read_saved_image(locations[(42, 0)]), ("image/png", PNG))

    def test_cache_survives_source_cleanup_and_new_parser_instance(self):
        text = f"![image]({self.source})"
        before = self.capture(text)
        self.source.unlink()
        after = self.capture(text)
        self.assertEqual(before, after)
        self.assertEqual(images.read_saved_image(after[1][(42, 0)])[1], PNG)

    def test_angle_brackets_spaces_and_file_url_are_supported(self):
        path = self.folder / "role view.png"
        path.write_bytes(PNG)
        for source in (f"<{path}>", path.as_uri()):
            refs, _ = self.capture(f"![image]({source})")
            self.assertEqual(len(refs), 1)

    def test_remote_data_relative_non_image_and_malformed_urls_are_not_read(self):
        wrong = self.folder / "secret.png"
        wrong.write_text("not an image")
        for source in ("https://example.com/image.png", "data:image/png;base64,AA==", "relative.png", "/etc/passwd", str(wrong), "http://[broken"):
            self.assertEqual(self.capture(f"![image]({source})"), ([], {}))

    def test_unique_indexes_and_duplicate_references(self):
        second = self.folder / "second.png"
        second.write_bytes(PNG)
        refs, locations = self.capture(f"![a]({self.source}) ![a]({self.source}) ![b]({second})", first=2)
        self.assertEqual(len(refs), 2)
        self.assertEqual(set(locations), {(42, 2), (42, 3)})

    def test_oversized_files_are_not_copied(self):
        with patch.object(images, "MAX_BYTES", 1):
            self.assertEqual(self.capture(f"![image]({self.source})"), ([], {}))

    def test_native_jpeg_screenshot_with_png_extension_uses_actual_mime(self):
        self.source.write_bytes(b"\xff\xd8\xff\xe0JPEG fixture")
        refs, locations = self.capture(f"![image]({self.source})")
        self.assertEqual(len(refs), 1)
        self.assertEqual(images.read_saved_image(locations[(42, 0)])[0], "image/jpeg")

    def test_assistant_markdown_stays_original_and_does_not_duplicate_attachment(self):
        text = f"已完成。\n\n![新版角色阅读入口]({self.source})"
        path = self.folder / "rollout.jsonl"
        path.write_text(json.dumps(dict(type="response_item", timestamp="2026-10-14T07:25:01Z",
            payload=dict(type="message", role="assistant", phase="final_answer", content=[dict(type="output_text", text=text)]))) + "\n")
        board = SimpleNamespace(lock=threading.Lock(), transcript_lock=threading.Lock(),
                                rollout_paths={SID: path}, transcripts={})
        with patch.object(paths, "DATA_DIR", self.cache):
            message = core_transcripts.read_transcript(board, SID)["messages"][0]
            self.assertEqual(message["text"], text)
            self.assertEqual(message["images"], [])
            self.assertEqual(len(message["inline_images"]), 1)
            self.assertEqual(core_transcripts.read_transcript_image(board, SID, 0, 0), ("image/png", PNG))
            self.assertIsNone(core_transcripts.read_transcript_image(board, SID, 0, 1))

    def test_workspace_relative_and_tilde_images_captured_while_sensitive_and_traversal_blocked(self):
        fake_home = self.folder / "home"
        workspace = fake_home / "cdProjects" / "demo"
        cover = workspace / "assets" / "cover.png"
        cover.parent.mkdir(parents=True)
        cover.write_bytes(PNG)

        tilde_img = fake_home / "shots" / "tilde-shot.png"
        tilde_img.parent.mkdir(parents=True)
        tilde_img.write_bytes(PNG)

        ssh_img = fake_home / ".ssh" / "id_rsa.png"
        ssh_img.parent.mkdir(parents=True)
        ssh_img.write_bytes(PNG)

        outside_img = fake_home / "Documents" / "private.png"
        outside_img.parent.mkdir(parents=True)
        outside_img.write_bytes(PNG)

        evil_link = workspace / "assets" / "evil-link.png"
        evil_link.symlink_to(ssh_img)

        refs, locations = images.capture_images(
            "![cover](assets/cover.png)\n![tilde](~/shots/tilde-shot.png)",
            SID,
            "2026-11-24T01:00:00Z",
            10,
            0,
            self.cache,
            cwd=str(workspace),
            home=fake_home,
        )
        self.assertEqual(
            refs,
            [
                dict(source="assets/cover.png", url=f"/api/sessions/{SID}/images/10/0"),
                dict(source="~/shots/tilde-shot.png", url=f"/api/sessions/{SID}/images/10/1"),
            ],
        )
        self.assertEqual(images.read_saved_image(locations[(10, 0)]), ("image/png", PNG))
        self.assertEqual(images.read_saved_image(locations[(10, 1)]), ("image/png", PNG))

        for bad_source in (
            "../../.ssh/id_rsa.png",
            "../../Documents/private.png",
            "assets/evil-link.png",
            str(ssh_img),
            "~/.ssh/id_rsa.png",
        ):
            bad_refs, bad_locs = images.capture_images(
                f"![leak]({bad_source})",
                SID,
                "2026-11-24T01:00:00Z",
                11,
                0,
                self.cache,
                cwd=str(workspace),
                home=fake_home,
            )
            self.assertEqual((bad_refs, bad_locs), ([], {}), f"must reject {bad_source!r}")

    def test_transcript_readers_pass_session_cwd_for_relative_markdown_images(self):
        import cli_continuations
        from tatai.hosts.antigravity import transcript as agy_transcript
        from tatai.hosts.claude import transcript as claude_transcript
        from tatai.hosts.codex import transcript as codex_transcript

        workspace = self.folder / "workspace"
        cover = workspace / "assets" / "cover.png"
        cover.parent.mkdir(parents=True)
        cover.write_bytes(PNG)
        md = "生成结果：\n\n![cover](assets/cover.png)"

        # 1) Codex transcript
        codex_path = self.folder / "codex.jsonl"
        codex_path.write_text(json.dumps(dict(
            type="response_item", timestamp="2026-11-24T01:00:00Z",
            payload=dict(type="message", role="assistant", phase="final_answer", content=[dict(type="output_text", text=md)]),
        )) + "\n", encoding="utf-8")
        codex_board = SimpleNamespace(
            lock=threading.Lock(), transcript_lock=threading.Lock(),
            sessions={SID: {"session_id": SID, "cwd": str(workspace)}},
            rollout_paths={SID: codex_path}, transcripts={},
        )
        with patch.object(paths, "DATA_DIR", self.cache), patch.object(cli_continuations, "get", return_value=None):
            msg = codex_transcript._read_codex_transcript(codex_board, SID)["messages"][0]
            self.assertEqual(msg["inline_images"], [dict(source="assets/cover.png", url=f"/api/sessions/{SID}/images/0/0")])
            self.assertEqual(core_transcripts.read_transcript_image(codex_board, SID, 0, 0), ("image/png", PNG))

        # 2) Claude transcript
        claude_sid = "11111111-1111-4111-8111-111111111111"
        claude_path = self.folder / f"{claude_sid}.jsonl"
        claude_path.write_text(json.dumps({
            "type": "assistant", "entrypoint": "cli", "timestamp": "2026-11-24T01:00:01Z",
            "message": {"role": "assistant", "id": "m1", "content": [{"type": "text", "text": md}]},
        }) + "\n", encoding="utf-8")
        claude_board = SimpleNamespace(
            lock=threading.Lock(), transcript_lock=threading.Lock(),
            sessions={claude_sid: {"session_id": claude_sid, "native_session_id": claude_sid, "cwd": str(workspace), "status": "completed"}},
            claude_transcripts={claude_sid: str(claude_path)}, transcripts={},
        )
        with patch.object(paths, "DATA_DIR", self.cache), patch.object(cli_continuations, "get", return_value=None):
            msg = claude_transcript.read_claude_transcript(claude_board, claude_sid)["messages"][0]
            self.assertEqual(msg["inline_images"], [dict(source="assets/cover.png", url=f"/api/sessions/{claude_sid}/images/0/0")])

        # 3) Antigravity transcript
        agy_sid = "22222222-2222-4222-8222-222222222222"
        agy_path = self.folder / "agy.jsonl"
        agy_path.write_text(json.dumps({
            "step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-24T01:00:02Z", "status": "DONE", "content": md,
        }) + "\n", encoding="utf-8")
        agy_board = SimpleNamespace(
            lock=threading.Lock(), transcript_lock=threading.Lock(),
            sessions={agy_sid: {"session_id": agy_sid, "native_session_id": agy_sid, "cwd": str(workspace), "status": "completed"}},
            antigravity_transcripts={agy_sid: str(agy_path)}, transcripts={},
        )
        with patch.object(paths, "DATA_DIR", self.cache), patch.object(cli_continuations, "get", return_value=None):
            msg = agy_transcript.read_antigravity_transcript(agy_board, agy_sid)["messages"][0]
            self.assertEqual(msg["inline_images"], [dict(source="assets/cover.png", url=f"/api/sessions/{agy_sid}/images/0/0")])

    def test_relative_markdown_image_resolves_against_enclosing_git_repo_root_while_blocking_escapes(self):
        fake_home = self.folder / "home"
        repo = fake_home / "cdProjects" / "jofun-eat"
        (repo / ".git").mkdir(parents=True)
        sub_cwd = repo / "research" / "2026-11-21"
        sub_cwd.mkdir(parents=True)

        shot = repo / "research" / "2026-11-25" / "eat-me-tab-demo" / "shots" / "d01-chef-me.png"
        shot.parent.mkdir(parents=True)
        shot.write_bytes(PNG)

        outside = fake_home / "Documents" / "outside.png"
        outside.parent.mkdir(parents=True)
        outside.write_bytes(PNG)

        env_png = repo / ".env.png"
        env_png.write_bytes(PNG)

        escape_link = repo / "research" / "2026-11-25" / "escape.png"
        escape_link.symlink_to(outside)

        refs, locations = images.capture_images(
            "![shot](research/2026-11-25/eat-me-tab-demo/shots/d01-chef-me.png)",
            SID,
            "2026-11-25T01:00:00Z",
            20,
            0,
            self.cache,
            cwd=str(sub_cwd),
            home=fake_home,
        )
        self.assertEqual(
            refs,
            [dict(source="research/2026-11-25/eat-me-tab-demo/shots/d01-chef-me.png", url=f"/api/sessions/{SID}/images/20/0")],
        )
        self.assertEqual(images.read_saved_image(locations[(20, 0)]), ("image/png", PNG))

        for bad_source in (
            "../../../../Documents/outside.png",
            "research/2026-11-25/escape.png",
            ".env.png",
        ):
            bad_refs, bad_locs = images.capture_images(
                f"![leak]({bad_source})",
                SID,
                "2026-11-25T01:00:00Z",
                21,
                0,
                self.cache,
                cwd=str(sub_cwd),
                home=fake_home,
            )
            self.assertEqual((bad_refs, bad_locs), ([], {}), f"must reject {bad_source!r}")

        # $HOME/.git must NEVER allow repo-root fallback across unrelated folders under $HOME
        (fake_home / ".git").mkdir(exist_ok=True)
        notes_cwd = fake_home / "Documents" / "notes"
        notes_cwd.mkdir(parents=True)
        other_img = fake_home / "other" / "secret.png"
        other_img.parent.mkdir(parents=True)
        other_img.write_bytes(PNG)
        home_refs, home_locs = images.capture_images(
            "![leak](other/secret.png)",
            SID,
            "2026-11-25T01:00:00Z",
            22,
            0,
            self.cache,
            cwd=str(notes_cwd),
            home=fake_home,
        )
        self.assertEqual((home_refs, home_locs), ([], {}))

    def test_capture_images_skips_repo_walk_without_markdown_images_and_memoizes_repo_root(self):
        fake_home = self.folder / "home_memo"
        repo = fake_home / "cdProjects" / "memo-proj"
        (repo / ".git").mkdir(parents=True)
        sub_cwd = repo / "nested" / "dir"
        sub_cwd.mkdir(parents=True)
        shot = repo / "shot.png"
        shot.write_bytes(PNG)

        calls = []
        orig_find = images.file_preview._find_repo_root

        def counting_find(*args, **kwargs):
            calls.append(args[0])
            return orig_find(*args, **kwargs)

        with patch.object(images.file_preview, "_find_repo_root", side_effect=counting_find):
            for i in range(5):
                refs, locs = images.capture_images(
                    f"plain message {i} without images",
                    SID,
                    "2026-11-26T00:00:00Z",
                    i,
                    0,
                    self.cache,
                    cwd=str(sub_cwd),
                    home=fake_home,
                )
                self.assertEqual((refs, locs), ([], {}))
            self.assertEqual(len(calls), 0, "must not call _find_repo_root when text has no markdown images")

            for i in range(5):
                refs, locs = images.capture_images(
                    "![shot](shot.png)",
                    SID,
                    "2026-11-26T00:00:01Z",
                    100 + i,
                    0,
                    self.cache,
                    cwd=str(sub_cwd),
                    home=fake_home,
                )
                self.assertEqual(len(refs), 1)
                self.assertIn((100 + i, 0), locs)
            self.assertEqual(len(calls), 1, f"_find_repo_root must be memoized per cwd, got {len(calls)} calls")

    def test_team_ledger_inline_images_capture_incremental_cache_and_serve(self):
        from tatai.core import team_orchestrator, teams
        from tatai.storage.wal_keeper import close_wal_keeper

        root_sid = "33333333-3333-4333-8333-333333333333"
        fake_home = self.folder / "team_home"
        workspace = fake_home / "cdProjects" / "PersonalAI"
        rel_shot = workspace / "shots" / "rel.png"
        rel_shot.parent.mkdir(parents=True)
        rel_shot.write_bytes(PNG)
        abs_shot = fake_home / ".gemini" / "antigravity" / "brain" / "72c59377-01e8-4561-923e-d66034db903c" / "01-1440.png"
        abs_shot.parent.mkdir(parents=True)
        abs_shot.write_bytes(PNG)
        cp_shot = fake_home / ".gemini" / "antigravity" / "brain" / "72c59377-01e8-4561-923e-d66034db903c" / "02-cp.png"
        cp_shot.write_bytes(PNG)
        later_shot = fake_home / ".gemini" / "antigravity" / "brain" / "72c59377-01e8-4561-923e-d66034db903c" / "03-later.png"
        later_shot.write_bytes(PNG)

        self.addCleanup(teams._invalidate_cache)
        self.addCleanup(close_wal_keeper, self.cache)
        with patch.object(paths, "DATA_DIR", self.cache), \
             patch.object(Path, "home", return_value=fake_home):
            teams.ensure_seeded()
            cfg = teams.daily_dev_preset()
            teams.enable_team_session(root_sid, team_config=cfg)
            teams.append_ledger_entry(root_sid, "user", "看下实拍效果", role_id=None)
            teams.append_ledger_entry(
                root_sid,
                "role_reply",
                f"上线后实拍效果\n\n![绝对路径]({abs_shot})\n\n![相对路径](shots/rel.png)",
                role_id=cfg["roles"][0]["id"],
            )
            teams.append_ledger_entry(
                root_sid,
                "checkpoint",
                "待确认方案",
                role_id=cfg["roles"][0]["id"],
                meta={"checkpoint_kind": "design_confirm", "design_proposal": f"### 方案图\n![方案图]({cp_shot})"},
            )
            board = SimpleNamespace(
                lock=threading.Lock(),
                transcript_lock=threading.Lock(),
                sessions={root_sid: {"session_id": root_sid, "cwd": str(workspace), "status": "completed", "is_team_root": True}},
                transcripts={},
            )

            tr = team_orchestrator.read_team_transcript(board, root_sid)
            msgs = tr["messages"]
            reply_idx = next(i for i, m in enumerate(msgs) if (m.get("team_meta") or {}).get("kind") == "role_reply")
            cp_idx = next(i for i, m in enumerate(msgs) if (m.get("team_meta") or {}).get("kind") == "checkpoint")
            self.assertEqual(
                msgs[reply_idx].get("inline_images"),
                [
                    {"source": str(abs_shot), "url": f"/api/sessions/{root_sid}/images/{reply_idx}/0"},
                    {"source": "shots/rel.png", "url": f"/api/sessions/{root_sid}/images/{reply_idx}/1"},
                ],
            )
            self.assertEqual(
                msgs[cp_idx].get("inline_images"),
                [{"source": str(cp_shot), "url": f"/api/sessions/{root_sid}/images/{cp_idx}/0"}],
            )
            self.assertEqual(core_transcripts.read_transcript_image(board, root_sid, reply_idx, 0), ("image/png", PNG))
            self.assertEqual(core_transcripts.read_transcript_image(board, root_sid, reply_idx, 1), ("image/png", PNG))
            self.assertEqual(core_transcripts.read_transcript_image(board, root_sid, cp_idx, 0), ("image/png", PNG))

            # Cached copies must keep serving even if the original files are removed.
            abs_shot.unlink()
            rel_shot.unlink()
            self.assertEqual(core_transcripts.read_transcript_image(board, root_sid, reply_idx, 0), ("image/png", PNG))
            self.assertEqual(core_transcripts.read_transcript_image(board, root_sid, reply_idx, 1), ("image/png", PNG))

            # Incremental ledger append (message_offset > 0) must keep both old and new inline image indices valid.
            teams.append_ledger_entry(root_sid, "user", "再发一张新图", role_id=None)
            teams.append_ledger_entry(root_sid, "role_reply", f"新实拍：\n![新图]({later_shot})", role_id=cfg["roles"][0]["id"])
            tr2 = team_orchestrator.read_team_transcript(board, root_sid)
            msgs2 = tr2["messages"]
            later_idx = len(msgs2) - 1
            self.assertEqual(
                msgs2[later_idx].get("inline_images"),
                [{"source": str(later_shot), "url": f"/api/sessions/{root_sid}/images/{later_idx}/0"}],
            )
            self.assertEqual(core_transcripts.read_transcript_image(board, root_sid, reply_idx, 0), ("image/png", PNG))
            self.assertEqual(core_transcripts.read_transcript_image(board, root_sid, later_idx, 0), ("image/png", PNG))

    def test_commonmark_escapes_html_src_and_ordered_deduplication(self):
        shot = self.folder / "shot(1).png"
        shot.write_bytes(PNG)
        html_shot = self.folder / "a&b.png"
        html_shot.write_bytes(PNG)
        text = (
            f'<IMG alt="> before src=&quot;fake.png&quot;" SRC=\'{str(html_shot).replace("&", "&amp;")}\'>\n'
            + r'![escaped](shot\(1\).png)' + '\n'
            + '<img src="shot(1).png">\n'
            + f'![duplicate]({html_shot})'
        )
        refs, locations = images.capture_images(
            text, SID, "html-and-escapes", 7, 2, self.cache, cwd=self.folder,
        )
        self.assertEqual([ref["source"] for ref in refs], [str(html_shot), "shot(1).png"])
        self.assertEqual(set(locations), {(7, 2), (7, 3)})
        for location in locations.values():
            self.assertEqual(images.read_saved_image(location), ("image/png", PNG))
        for text in (None, 42, "", "plain"):
            self.assertFalse(images.has_inline_image_syntax(text))
        self.assertTrue(images.has_inline_image_syntax("<IMG SRC='x.png'>"))

    def test_concurrent_capture_uses_thread_specific_temporary_files(self):
        import os
        barrier = threading.Barrier(8)
        open_file = os.open
        names = []
        names_lock = threading.Lock()

        def synchronized_open(path, *args, **kwargs):
            with names_lock:
                names.append(str(path))
            barrier.wait(timeout=10)
            return open_file(path, *args, **kwargs)

        with patch.object(images.os, "open", side_effect=synchronized_open):
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: self.capture(f"![shot]({self.source})"), range(8)))
        self.assertEqual(len(set(names)), 8)
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(images.read_saved_image(results[0][1][(42, 0)]), ("image/png", PNG))
        self.assertEqual(list((self.cache / "inline-images").glob("*.tmp")), [])

    def test_failed_capture_cleans_temporary_file(self):
        with patch.object(images.os, "replace", side_effect=OSError("write failed")):
            self.assertEqual(self.capture(f"![shot]({self.source})"), ([], {}))
        self.assertEqual(list((self.cache / "inline-images").glob("*.tmp")), [])

    def test_extra_roots_resolve_worktree_and_external_repo_without_escapes(self):
        home = self.folder / "home"
        worktree = home / "worktree"
        worktree.mkdir(parents=True)
        external_repo = self.folder / "external-volume" / "project"
        (external_repo / ".git").mkdir(parents=True)
        nested = external_repo / "nested"
        nested.mkdir()
        (worktree / "work.png").write_bytes(PNG)
        (external_repo / "main.png").write_bytes(PNG)
        outside = self.folder / "private.png"
        outside.write_bytes(PNG)
        (external_repo / "escape.png").symlink_to(outside)
        (external_repo / ".env.png").write_bytes(PNG)
        refs, locations = images.capture_images(
            "![work](work.png) ![main](main.png)", SID, "dual-roots", 3, 0,
            self.cache, cwd=worktree, extra_roots=(None, nested, nested, ""), home=home,
        )
        self.assertEqual([ref["source"] for ref in refs], ["work.png", "main.png"])
        for location in locations.values():
            self.assertEqual(images.read_saved_image(location), ("image/png", PNG))
        for source in ("../private.png", "../../private.png", "escape.png", ".env.png"):
            self.assertEqual(images.capture_images(
                f"![leak]({source})", SID, "dual-roots", 4, 0, self.cache,
                cwd=worktree, extra_roots=(nested,), home=home,
            ), ([], {}), source)

    def test_ledger_write_caches_before_first_read_after_worktree_cleanup(self):
        from tatai.core import team_orchestrator, teams
        from tatai.storage.wal_keeper import close_wal_keeper
        root_sid = "77777777-7777-4777-8777-777777777777"
        worktree = self.folder / "managed-worktree"
        worktree.mkdir()
        main_repo = self.folder / "external-volume" / "main"
        main_repo.mkdir(parents=True)
        shot = worktree / "shot(1).png"
        shot.write_bytes(PNG)
        main_shot = main_repo / "main.png"
        main_shot.write_bytes(PNG)
        self.addCleanup(teams._invalidate_cache)
        self.addCleanup(close_wal_keeper, self.cache)
        with patch.object(paths, "DATA_DIR", self.cache):
            teams.ensure_seeded()
            cfg = teams.daily_dev_preset()
            role_id = cfg["roles"][0]["id"]
            teams.enable_team_session(root_sid, team_config=cfg)
            teams.append_ledger_entry(
                root_sid, "role_reply", r"![work](shot\(1\).png)", role_id=role_id,
                capture_cwd=worktree, capture_roots=(main_repo,),
            )
            teams.append_ledger_entry(
                root_sid, "checkpoint", "方案确认", role_id=role_id,
                meta={"design_proposal": '<img src="main.png">', "summary": r"![work](shot\(1\).png)"},
                capture_cwd=worktree, capture_roots=(main_repo,),
            )
            self.assertEqual(len(list((self.cache / "inline-images").glob("*.png"))), 3)
            shutil.rmtree(worktree)
            main_shot.unlink()
            # A fresh resolver must recover even after the enclosing repo cache is gone.
            with images._REPO_ROOT_CACHE_LOCK:
                images._REPO_ROOT_CACHE.clear()
            store = SimpleNamespace(list_worktrees=lambda: [{
                "session_id": root_sid, "worktree_path": str(worktree),
                "repo_root": str(main_repo), "meta": {},
            }])
            board = SimpleNamespace(
                lock=threading.Lock(), transcript_lock=threading.Lock(),
                sessions={root_sid: {"session_id": root_sid, "cwd": str(main_repo),
                                     "is_team_root": True, "status": "completed"}},
                transcripts={}, worktree_store=store,
            )
            context = team_orchestrator._team_capture_context(board, root_sid)
            self.assertEqual(context, (str(worktree), (str(main_repo),)))
            tr = team_orchestrator.read_team_transcript(board, root_sid)
            counts = []
            for index, msg in enumerate(tr["messages"]):
                refs = msg.get("inline_images") or []
                counts.append(len(refs))
                for slot, ref in enumerate(refs):
                    self.assertEqual(ref["url"], f"/api/sessions/{root_sid}/images/{index}/{slot}")
                    self.assertEqual(core_transcripts.read_transcript_image(board, root_sid, index, slot),
                                     ("image/png", PNG))
            self.assertEqual(counts, [1, 2])

    def test_ledger_precapture_is_outside_lock_and_best_effort(self):
        from tatai.core import teams
        from tatai.storage.wal_keeper import close_wal_keeper
        self.addCleanup(teams._invalidate_cache)
        self.addCleanup(close_wal_keeper, self.cache)
        observed = []

        def failing_capture(*args, **kwargs):
            def probe():
                acquired = teams._lock.acquire(timeout=1)
                observed.append(acquired)
                if acquired:
                    teams._lock.release()
            thread = threading.Thread(target=probe)
            thread.start()
            thread.join(timeout=3)
            raise OSError("cache unavailable")

        with patch.object(paths, "DATA_DIR", self.cache):
            teams.ensure_seeded()
            teams.enable_team_session(SID, team_config=teams.daily_dev_preset())
            with patch.object(images, "capture_images", side_effect=failing_capture):
                seq = teams.append_ledger_entry(SID, "role_reply", f"![shot]({self.source})")
            self.assertEqual(observed, [True])
            self.assertEqual(teams.list_ledger_entries(SID)[-1]["seq"], seq)

    def test_team_live_worker_and_timeline_remap_inline_images(self):
        import cli_continuations
        from tatai.core import team_orchestrator, teams
        from tatai.storage.wal_keeper import close_wal_keeper

        root_sid = "44444444-4444-4444-8444-444444444444"
        worker_sid = "55555555-5555-4555-8555-555555555555"
        parent_sid = "66666666-6666-4666-8666-666666666666"
        worker_jsonl = self.folder / "worker.jsonl"
        worker_jsonl.write_text(
            json.dumps(dict(
                type="response_item",
                timestamp="2026-11-26T01:00:00Z",
                payload=dict(
                    type="message",
                    role="assistant",
                    phase="final_answer",
                    content=[dict(type="output_text", text=f"实时截图：\n![live]({self.source})")],
                ),
            )) + "\n",
            encoding="utf-8",
        )
        self.addCleanup(teams._invalidate_cache)
        self.addCleanup(close_wal_keeper, self.cache)
        with patch.object(paths, "DATA_DIR", self.cache), \
             patch.object(cli_continuations, "get", return_value=None):
            teams.ensure_seeded()
            cfg = teams.daily_dev_preset()
            role_id = cfg["roles"][0]["id"]
            teams.enable_team_session(root_sid, team_config=cfg)
            teams.update_team_state(
                root_sid,
                status="running",
                active_role_id=role_id,
                active_worker_sid=worker_sid,
                active_worker_baseline=0,
            )
            teams.append_ledger_entry(root_sid, "user", "截个图", role_id=None)
            board = SimpleNamespace(
                lock=threading.Lock(),
                transcript_lock=threading.Lock(),
                sessions={
                    root_sid: {"session_id": root_sid, "cwd": str(self.folder), "status": "running", "is_team_root": True},
                    worker_sid: {"session_id": worker_sid, "cwd": str(self.folder), "status": "running", "provider": "codex"},
                },
                rollout_paths={worker_sid: worker_jsonl},
                transcripts={},
            )
            tr = team_orchestrator.read_team_transcript(board, root_sid)
            live_idx = next(i for i, m in enumerate(tr["messages"]) if (m.get("team_meta") or {}).get("kind") == "role_live")
            self.assertEqual(
                tr["messages"][live_idx].get("inline_images"),
                [{"source": str(self.source), "url": f"/api/sessions/{root_sid}/images/{live_idx}/0"}],
            )
            self.assertEqual(core_transcripts.read_transcript_image(board, root_sid, live_idx, 0), ("image/png", PNG))

        # Worktree merged timeline must remap both attachment images and inline_images without slot collision.
        sources = {}
        merged = core_transcripts._timeline_messages(
            [(
                1.0,
                worker_sid,
                {
                    "role": "assistant",
                    "text": f"![live]({self.source})",
                    "images": [{"url": f"/api/sessions/{worker_sid}/images/3/0", "alt": "att"}],
                    "inline_images": [{"source": str(self.source), "url": f"/api/sessions/{worker_sid}/images/3/1"}],
                },
            )],
            parent_sid,
            sources,
        )
        self.assertEqual(merged[0]["images"][0]["url"], f"/api/sessions/{parent_sid}/images/0/0")
        self.assertEqual(merged[0]["inline_images"][0]["url"], f"/api/sessions/{parent_sid}/images/0/1")
        self.assertEqual(sources[(0, 0)], (worker_sid, 3, 0))
        self.assertEqual(sources[(0, 1)], (worker_sid, 3, 1))


if __name__ == "__main__":
    unittest.main()
