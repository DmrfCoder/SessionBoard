"""Model discovery follows the desktop runtime, including newly added models."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import app_native_bridge
import app_server_bridge


class ModelRuntimeTest(unittest.TestCase):
    def test_desktop_runtime_precedes_old_path_cli(self):
        bundled = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
        with patch.dict(os.environ, {"CODEX_ELECTRON_RESOURCES_PATH": ""}), \
             patch.object(Path, "is_file", lambda path: str(path) == bundled), \
             patch.object(os, "access", return_value=True), \
             patch.object(app_server_bridge.shutil, "which", return_value="/old/codex"):
            self.assertEqual(app_server_bridge.resolve_codex_cli(), bundled)

    def test_custom_app_location_is_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "codex-cli/bin/codex"
            executable.parent.mkdir(parents=True)
            executable.touch()
            executable.chmod(0o755)
            with patch.dict(os.environ, {"CODEX_ELECTRON_RESOURCES_PATH": directory}):
                self.assertEqual(app_server_bridge.resolve_codex_cli(), str(executable))

    def test_missing_or_non_executable_desktop_uses_path(self):
        for exists in (False, True):
            with self.subTest(exists=exists), \
                 patch.object(Path, "is_file", return_value=exists), \
                 patch.object(os, "access", return_value=False), \
                 patch.object(app_server_bridge.shutil, "which", return_value="/cli/codex"):
                self.assertEqual(app_server_bridge.resolve_codex_cli(), "/cli/codex")

    def test_no_runtime_returns_actionable_error(self):
        with patch.object(Path, "is_file", return_value=False), \
             patch.object(app_server_bridge.shutil, "which", return_value=None):
            with self.assertRaises(app_server_bridge.BridgeError):
                app_server_bridge.resolve_codex_cli()

    def test_new_model_and_effort_reach_native_relay_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            token = Path(directory) / "token"
            token.write_text("fixture")
            bridge = app_native_bridge.AppNativeBridge(
                "fixture-thread", "fixture prompt", lambda *a, **k: None,
                None, Path(directory) / "log", model="gpt-6.1-sol", effort="medium")
            with patch.object(app_native_bridge, "native_session_idle", return_value=True), \
                 patch.object(app_native_bridge, "TOKEN_FILE", token), \
                 patch.object(app_native_bridge.socket, "socket") as factory:
                client = factory.return_value.__enter__.return_value
                client.recv.side_effect = [b'{"ok":true}\n']
                bridge.dispatch()
                payload = json.loads(client.sendall.call_args.args[0])
            self.assertEqual(payload["model"], "gpt-6.1-sol")
            self.assertEqual(payload["effort"], "medium")


if __name__ == "__main__":
    unittest.main()
