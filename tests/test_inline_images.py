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


if __name__ == "__main__":
    unittest.main()
