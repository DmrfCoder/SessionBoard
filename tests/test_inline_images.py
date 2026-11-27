import base64
import json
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


if __name__ == "__main__":
    unittest.main()
