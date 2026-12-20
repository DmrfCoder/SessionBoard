"""Unit tests for Phase 1: Linux headless first-class support."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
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


if __name__ == '__main__':
    unittest.main()

