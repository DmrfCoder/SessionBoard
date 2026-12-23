"""Unit tests for Phase 1: Linux headless first-class support."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import app_server_bridge
import claude_launch
import folder_picker
import read_session
import tower_schedule
from tatai import paths
from tatai.core import board as core_board


class LinuxObservationBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)

    def test_linux_reads_proc_stat_btime_without_invoking_sysctl(self):
        proc_boot_1 = 'cpu  0 0 0 0\nbtime 1000\nprocesses 10\n'
        proc_boot_2 = 'cpu  0 0 0 0\nbtime 2000\nprocesses 12\n'
        with patch.object(paths, 'DATA_DIR', self.data),                 patch.object(core_board.sys, 'platform', 'linux'),                 patch.object(core_board.subprocess, 'check_output', side_effect=AssertionError('sysctl must not run on linux')):
            with patch.object(Path, 'read_text', return_value=proc_boot_1):
                first = core_board.observation_boundary(1500.0)
                again = core_board.observation_boundary(1600.0)
            self.assertEqual(first, 1500.0)
            self.assertEqual(again, 1500.0)
            with patch.object(Path, 'read_text', return_value=proc_boot_2):
                after_reboot = core_board.observation_boundary(2100.0)
            self.assertEqual(after_reboot, 2100.0)

    def test_linux_gracefully_handles_missing_proc_stat(self):
        with patch.object(paths, 'DATA_DIR', self.data),                 patch.object(core_board.sys, 'platform', 'linux'),                 patch.object(core_board.subprocess, 'check_output', side_effect=AssertionError('sysctl must not run on linux')),                 patch.object(Path, 'read_text', side_effect=OSError('missing')):
            self.assertEqual(core_board.observation_boundary(1800.0), 1800.0)


class LinuxBinaryAndDataDirDiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def test_find_aiden_bin_checks_path_then_local_bin(self):
        local_bin = self.home / '.local' / 'bin'
        local_bin.mkdir(parents=True)
        aiden = local_bin / 'aiden'
        aiden.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        aiden.chmod(0o755)
        with patch.object(Path, 'home', return_value=self.home),                 patch.object(app_server_bridge.shutil, 'which', return_value=None):
            self.assertEqual(app_server_bridge._find_aiden_bin(), str(aiden))
        with patch.object(Path, 'home', return_value=self.home),                 patch.object(app_server_bridge.shutil, 'which', return_value='/custom/bin/aiden'):
            self.assertEqual(app_server_bridge._find_aiden_bin(), '/custom/bin/aiden')

    def test_resolve_codex_cli_on_linux_prefers_local_bin_fallback(self):
        local_bin = self.home / '.local' / 'bin'
        local_bin.mkdir(parents=True)
        codex = local_bin / 'codex'
        codex.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        codex.chmod(0o755)
        with patch.object(app_server_bridge.sys, 'platform', 'linux'),                 patch.object(Path, 'home', return_value=self.home),                 patch.dict(os.environ, {}, clear=True),                 patch.object(app_server_bridge.shutil, 'which', return_value=None):
            self.assertEqual(app_server_bridge.resolve_codex_cli(), str(codex))

    def test_read_session_and_schedule_discover_linux_board_data_dir_and_devbox(self):
        xdg = self.home / 'xdg-data'
        env = {'BOARD_DATA_DIR': str(self.home / 'custom-board'), 'XDG_DATA_HOME': str(xdg)}
        for mod in (read_session, tower_schedule):
            with self.subTest(module=mod.__name__),                     patch.object(mod.sys, 'platform', 'linux'),                     patch.object(Path, 'home', return_value=self.home),                     patch.dict(os.environ, env, clear=True):
                dirs = mod.data_directories(None)
                self.assertEqual(dirs[0], (self.home / 'custom-board').resolve())
                self.assertEqual(dirs[1], (self.home / '.tower-devbox').resolve())
                self.assertEqual(dirs[2], (xdg / 'tower').resolve())
                self.assertIn((self.home / '.codex/session-board-ui').resolve(), dirs)


class SafeWorkspaceRootAllowlistTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(claude_launch.real_path(tmp.name))
        self.home = self.root / 'home'
        self.home.mkdir()
        self.dedicated = self.root / 'devbox-workspaces'
        (self.dedicated / 'bot-project').mkdir(parents=True)
        (self.dedicated / '.hidden').mkdir()
        self.dot_workspace = self.home / '.tower-devbox' / 'workspaces'
        (self.dot_workspace / 'feishu').mkdir(parents=True)
        self.outside = self.root / 'forbidden-outside'
        self.outside.mkdir()
        (self.dedicated / 'escape-link').symlink_to(self.outside)
        self.data_dir = self.root / 'board-data'
        self.data_dir.mkdir()
        patcher = patch.object(folder_picker, 'HOME', self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_env_allowlist_permits_dedicated_workspaces_and_blocks_unsafe_paths(self):
        env_val = os.pathsep.join([str(self.dedicated), str(self.dot_workspace), '/etc', '/', '/tmp'])
        with patch.dict(os.environ, {'BOARD_WORKSPACE_ROOTS': env_val}, clear=False),                 patch.object(paths, 'DATA_DIR', self.data_dir):
            roots = folder_picker.allowed_workspace_roots()
            self.assertEqual(roots, (str(self.dedicated), str(self.dot_workspace)))
            self.assertEqual(folder_picker.inside_home(str(self.dedicated)), str(self.dedicated))
            self.assertEqual(folder_picker.inside_home(str(self.dedicated / 'bot-project')), str(self.dedicated / 'bot-project'))
            self.assertEqual(folder_picker.inside_home(str(self.dot_workspace / 'feishu')), str(self.dot_workspace / 'feishu'))
            # Hidden subdir, symlink escaping root, and non-allowlisted dirs stay rejected.
            self.assertIsNone(folder_picker.inside_home(str(self.dedicated / '.hidden')))
            self.assertIsNone(folder_picker.inside_home(str(self.dedicated / 'escape-link')))
            self.assertIsNone(folder_picker.inside_home(str(self.outside)))
            # list_folders stops parent navigation at the workspace root boundary.
            root_listing = folder_picker.list_folders(str(self.dedicated))
            self.assertIsNone(root_listing['parent'])
            self.assertEqual([f['name'] for f in root_listing['folders']], ['bot-project'])
            child_listing = folder_picker.list_folders(str(self.dedicated / 'bot-project'))
            self.assertEqual(child_listing['parent'], str(self.dedicated))
            # target_folder creates a safe subfolder inside the allowlisted workspace root.
            created = folder_picker.target_folder(str(self.dedicated), 'new-bot')
            self.assertEqual(created, str(self.dedicated / 'new-bot'))
            self.assertTrue(os.path.isdir(created))
            # Claude auto_trust covers allowlisted workspace roots and refuses outside paths.
            cfg = self.home / '.claude.json'
            self.assertEqual(claude_launch.auto_trust_folder(str(self.dedicated / 'bot-project'), config_path=cfg),
                             str(self.dedicated / 'bot-project'))
            self.assertIsNone(claude_launch.auto_trust_folder(str(self.outside), config_path=cfg))

    def test_workspace_roots_json_file_in_data_dir_is_loaded(self):
        cfg_file = self.data_dir / 'workspace-roots.json'
        cfg_file.write_text(json.dumps({'roots': [str(self.dedicated), '/etc']}), encoding='utf-8')
        with patch.dict(os.environ, {'BOARD_WORKSPACE_ROOTS': '', 'TOWER_WORKSPACE_ROOTS': ''}, clear=False),                 patch.object(paths, 'DATA_DIR', self.data_dir):
            self.assertEqual(folder_picker.allowed_workspace_roots(), (str(self.dedicated),))
            self.assertEqual(folder_picker.inside_home(str(self.dedicated / 'bot-project')),
                             str(self.dedicated / 'bot-project'))


class LinuxHeadlessScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.local_bin = self.home / '.local' / 'bin'
        self.sys_bin = self.root / 'sysbin'
        self.local_bin.mkdir(parents=True)
        self.sys_bin.mkdir(parents=True)
        for name in ('aiden', 'codex', 'claude'):
            for directory in (self.local_bin, self.sys_bin):
                exe = directory / name
                exe.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
                exe.chmod(0o755)
        self.script = ROOT / 'scripts' / 'linux-headless.sh'

    def test_script_is_executable_valid_bash_and_prioritizes_local_bin(self):
        mode = self.script.stat().st_mode
        self.assertTrue(bool(mode & stat.S_IXUSR))
        syntax = subprocess.run(['bash', '-n', str(self.script)], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        data_dir = self.root / 'devbox-data'
        env = {
            'HOME': str(self.home),
            'PATH': f'{self.sys_bin}:/usr/bin:/bin',
            'BOARD_DATA_DIR': str(data_dir),
            'BOARD_PORT': '51999',
            'BOARD_WORKSPACE_ROOTS': str(self.root),
            'TOWER_PYTHON': sys.executable,
        }
        res = subprocess.run([str(self.script), 'env'], env=env, capture_output=True, text=True, check=True)
        parsed = dict(line.split('=', 1) for line in res.stdout.strip().splitlines() if '=' in line)
        self.assertEqual(parsed['BOARD_DATA_DIR'], str(data_dir))
        self.assertEqual(parsed['BOARD_PORT'], '51999')
        self.assertTrue(parsed['PATH'].startswith(str(self.local_bin) + ':'))
        self.assertEqual(parsed['AIDEN_BIN'], str(self.local_bin / 'aiden'))
        self.assertEqual(parsed['CODEX_BIN'], str(self.local_bin / 'codex'))
        self.assertEqual(parsed['CLAUDE_BIN'], str(self.local_bin / 'claude'))

        status = subprocess.run([str(self.script), 'health', '--json'], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(status.returncode, 1)
        payload = json.loads(status.stdout)
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['port'], 51999)
        self.assertEqual(payload['binaries']['aiden'], str(self.local_bin / 'aiden'))
        self.assertEqual(payload['workspace_roots'], [str(self.root)])

    def test_health_accepts_real_tower_health_payload_without_ok_field(self):
        class HealthOnlyHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == '/health':
                    raw = json.dumps({'service': 'session-board', 'pid': 12345}).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(('127.0.0.1', 0), HealthOnlyHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(t.join, 2)
        self.addCleanup(srv.shutdown)

        data_dir = self.root / 'devbox-health-ok'
        data_dir.mkdir(mode=0o700)
        (data_dir / 'token').write_text('fake-token', encoding='ascii')
        (data_dir / 'token').chmod(0o600)
        env = {
            'HOME': str(self.home),
            'PATH': f'{self.sys_bin}:/usr/bin:/bin',
            'BOARD_DATA_DIR': str(data_dir),
            'BOARD_PORT': str(srv.server_port),
            'TOWER_PYTHON': sys.executable,
        }
        res = subprocess.run([str(self.script), 'health', '--json'], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['health'], {'service': 'session-board', 'pid': 12345})


class AidenPlaceholderEnvTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        (self.home / '.codex').mkdir(parents=True)

    def _write_codex_config(self, base_url, env_key=None):
        lines = ['[model_providers.aiden_gw]', f'base_url = "{base_url}"']
        if env_key is not None:
            lines.append(f'env_key = "{env_key}"')
        (self.home / '.codex' / 'config.toml').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def test_loopback_placeholder_injected_only_when_missing_or_empty(self):
        for url in ('http://127.0.0.1:24336/v1', 'http://localhost:24336/v1', 'http://[::1]:24336/v1'):
            with self.subTest(url=url):
                self._write_codex_config(url, 'AIDEN_CODEX_APP_PLACEHOLDER')
                with patch.object(Path, 'home', return_value=self.home):
                    env_missing = {}
                    app_server_bridge._apply_aiden_placeholder_env(env_missing)
                    self.assertEqual(env_missing.get('AIDEN_CODEX_APP_PLACEHOLDER'), 'aiden-local-placeholder')

                    env_empty = {'AIDEN_CODEX_APP_PLACEHOLDER': '   '}
                    app_server_bridge._apply_aiden_placeholder_env(env_empty)
                    self.assertEqual(env_empty.get('AIDEN_CODEX_APP_PLACEHOLDER'), 'aiden-local-placeholder')

    def test_existing_placeholder_value_is_never_overwritten(self):
        self._write_codex_config('http://127.0.0.1:24336/v1', 'AIDEN_CODEX_APP_PLACEHOLDER')
        with patch.object(Path, 'home', return_value=self.home):
            env = {'AIDEN_CODEX_APP_PLACEHOLDER': 'user-supplied-value'}
            app_server_bridge._apply_aiden_placeholder_env(env)
            self.assertEqual(env['AIDEN_CODEX_APP_PLACEHOLDER'], 'user-supplied-value')

    def test_non_loopback_and_other_env_keys_are_never_fabricated(self):
        # Non-loopback host must never inject placeholder.
        self._write_codex_config('https://aiden.internal.example/v1', 'AIDEN_CODEX_APP_PLACEHOLDER')
        with patch.object(Path, 'home', return_value=self.home):
            env = {}
            app_server_bridge._apply_aiden_placeholder_env(env)
            self.assertNotIn('AIDEN_CODEX_APP_PLACEHOLDER', env)

        # Loopback with any other env_key (e.g. OPENAI_API_KEY) must never fabricate secrets.
        self._write_codex_config('http://127.0.0.1:24336/v1', 'OPENAI_API_KEY')
        with patch.object(Path, 'home', return_value=self.home):
            env = {}
            app_server_bridge._apply_aiden_placeholder_env(env)
            self.assertNotIn('OPENAI_API_KEY', env)
            self.assertNotIn('AIDEN_CODEX_APP_PLACEHOLDER', env)

    def test_bridge_run_passes_placeholder_to_codex_app_server_subprocess(self):
        self._write_codex_config('http://127.0.0.1:24336/v1', 'AIDEN_CODEX_APP_PLACEHOLDER')
        log_path = self.home / 'companion.log'
        runner = app_server_bridge.AppServerBridge(
            '11111111-1111-4111-8111-111111111111', 'hello', lambda *a, **k: None, log_path,
            model='aiden_gw/gemini-4-neon', effort='high', cwd=str(self.home),
        )
        captured_env = {}

        def fake_start(cmd, **kwargs):
            captured_env.update(kwargs.get('env') or {})
            raise app_server_bridge.BridgeError('stop after env capture')

        clean_os_env = {k: v for k, v in os.environ.items() if k != 'AIDEN_CODEX_APP_PLACEHOLDER'}
        with patch.object(Path, 'home', return_value=self.home), \
                patch.dict(os.environ, clean_os_env, clear=True), \
                patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/usr/bin/codex'), \
                patch.object(app_server_bridge, '_ensure_aiden_gateway_running', return_value=True), \
                patch.object(runner, '_start_process', side_effect=fake_start):
            runner.run()
        self.assertEqual(captured_env.get('AIDEN_CODEX_APP_PLACEHOLDER'), 'aiden-local-placeholder')


if __name__ == '__main__':
    unittest.main()

