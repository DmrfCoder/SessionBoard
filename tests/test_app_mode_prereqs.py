"""Tests for M4-5b menu-bar app prerequisites:
- POSIX run-python.sh wrapper (all 5 decision paths + Sidecar --wait mode)
- All 4 host plugin configs & TRAE hook installer using run-python.sh
- project_install schema-2 runtime-location.json, runtime/interpreter, and rollback
- service_control service-owner.json & app-mode ensure_server behavior
- GET /internal/service/activity and GET /api/summary endpoints
"""
from contextlib import nullcontext
import http.client
import json
import os
from pathlib import Path
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import antigravity_followups as agy_queue
import antigravity_integration as agy_int
from app_server_bridge import AppServerBridge
import claude_followups as claude_queue
import claude_integration as claude_int
import cli_continuations
import cli_turn_runner
import project_install as install
import service_control as control
import session_hosts
import trae_integration as trae_int
import tunnel_control

from tatai import paths
from tatai.core import board as core_board
from tatai.core.followup_state import pending_cli_followups
from tatai.hosts.antigravity import acp as agy_acp
from tatai.hosts.antigravity import state as agy_state
from tatai.hosts.claude import state as claude_state
from tatai.hosts.codex import app as codex_app
from tatai.web import handler as web_handler
from tatai.web import routes as web_routes

RUN_PYTHON_COPIES = (
    ROOT / 'scripts' / 'run-python.sh',
    ROOT / 'plugins' / 'session-board' / 'scripts' / 'run-python.sh',
    ROOT / 'plugins' / 'session-board-claude' / 'scripts' / 'run-python.sh',
    ROOT / 'plugins' / 'session-board-antigravity' / 'scripts' / 'run-python.sh',
)


def _make_fake_python(path, tag):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '#!/bin/sh\n'
        f'printf "{tag}|%s|" "$*"\n'
        'cat\n',
        encoding='utf-8',
    )
    os.chmod(path, 0o755)
    return path


class RunPythonWrapperTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.data = self.root / 'data'
        self.data.mkdir()
        self.wrapper = ROOT / 'scripts' / 'run-python.sh'

    def _base_env(self, *, path_dir=None, extra=None):
        env = {
            'HOME': str(self.home),
            'BOARD_DATA_DIR': str(self.data),
            'PATH': (str(path_dir) + ':/bin:/usr/bin') if path_dir else '/bin:/usr/bin',
        }
        if extra:
            env.update(extra)
        return env

    def test_all_wrapper_copies_are_identical_executable_and_valid_posix_sh(self):
        canonical = RUN_PYTHON_COPIES[0].read_bytes()
        for copy_path in RUN_PYTHON_COPIES:
            self.assertTrue(copy_path.is_file(), str(copy_path))
            self.assertEqual(copy_path.read_bytes(), canonical, str(copy_path))
            mode = stat.S_IMODE(copy_path.stat().st_mode)
            self.assertEqual(mode & 0o755, 0o755, f'{copy_path} must be 0755')
            syntax = subprocess.run(['/bin/sh', '-n', str(copy_path)], capture_output=True, text=True, timeout=5)
            self.assertEqual(syntax.returncode, 0, syntax.stderr)

    def test_service_disabled_exits_silently_without_invoking_any_interpreter(self):
        called = self.root / 'called.marker'
        fake_py = self.root / 'fake-py'
        fake_py.write_text(f'#!/bin/sh\ntouch "{called}"\nexit 9\n', encoding='utf-8')
        os.chmod(fake_py, 0o755)
        (self.data / 'runtime').mkdir(parents=True)
        (self.data / 'runtime' / 'interpreter').write_text(str(fake_py) + '\n', encoding='utf-8')
        (self.data / 'service-disabled.json').write_text('{"uninstalled_at": 1}\n', encoding='utf-8')

        res = subprocess.run(
            ['/bin/sh', str(self.wrapper), '-B', 'script.py'],
            input=b'{"event":"Stop"}',
            capture_output=True,
            env=self._base_env(),
            timeout=5,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, b'')
        self.assertEqual(res.stderr, b'')
        self.assertFalse(called.exists())

    def test_executable_runtime_interpreter_is_execd_with_args_and_stdin(self):
        interp = _make_fake_python(self.data / 'runtime' / 'python' / 'h1' / 'bin' / 'python3', 'BUNDLED')
        (self.data / 'runtime' / 'interpreter').write_text(str(interp) + '\n', encoding='utf-8')
        # Also verify symlink to executable file works (like python3 -> python3.12)
        sym = self.data / 'runtime' / 'python' / 'h1' / 'bin' / 'python-link'
        sym.symlink_to(interp)
        (self.data / 'runtime' / 'interpreter').write_text(str(sym) + '\n', encoding='utf-8')
        # Foreign PLUGIN_DATA must not redirect data_dir when BOARD_DATA_DIR is unset
        default_data = self.home / '.codex' / 'session-board-ui'
        (default_data / 'runtime').mkdir(parents=True)
        (default_data / 'runtime' / 'interpreter').write_text(str(sym) + '\n', encoding='utf-8')

        env = {
            'HOME': str(self.home),
            'PLUGIN_DATA': str(self.root / 'foreign-larkai-data'),
            'PATH': '/bin:/usr/bin',
        }
        (self.root / 'foreign-larkai-data').mkdir()
        (self.root / 'foreign-larkai-data' / 'service-disabled.json').write_text('{}', encoding='utf-8')

        res = subprocess.run(
            ['/bin/sh', str(self.wrapper), '-B', 'client.py', '--event', 'Stop'],
            input=b'hello-stdin',
            capture_output=True,
            env=env,
            timeout=5,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, b'BUNDLED|-B client.py --event Stop|hello-stdin')

    def test_app_owner_with_missing_or_directory_interpreter_never_falls_back_to_path_python(self):
        fake_bin = self.root / 'bin'
        called = self.root / 'fallback.marker'
        fallback_py = fake_bin / 'python3'
        fake_bin.mkdir()
        fallback_py.write_text(f'#!/bin/sh\ntouch "{called}"\necho FALLBACK\nexit 7\n', encoding='utf-8')
        os.chmod(fallback_py, 0o755)

        (self.data / 'service-owner.json').write_text(json.dumps({'owner': 'app', 'paused': False}), encoding='utf-8')

        # 1) Missing runtime/interpreter
        res1 = subprocess.run(
            ['/bin/sh', str(self.wrapper), '-B', 'client.py'],
            capture_output=True,
            env=self._base_env(path_dir=fake_bin),
            timeout=5,
        )
        self.assertEqual((res1.returncode, res1.stdout, res1.stderr), (0, b'', b''))
        self.assertFalse(called.exists())

        # 2) runtime/interpreter points to a symlink-to-directory -> rejected, still no fallback!
        real_dir = self.root / 'real-dir'
        real_dir.mkdir()
        link_dir = self.root / 'link-dir'
        link_dir.symlink_to(real_dir)
        (self.data / 'runtime').mkdir(parents=True)
        (self.data / 'runtime' / 'interpreter').write_text(str(link_dir) + '\n', encoding='utf-8')
        res2 = subprocess.run(
            ['/bin/sh', str(self.wrapper), '-B', 'client.py'],
            capture_output=True,
            env=self._base_env(path_dir=fake_bin),
            timeout=5,
        )
        self.assertEqual((res2.returncode, res2.stdout, res2.stderr), (0, b'', b''))
        self.assertFalse(called.exists())

        # 3) runtime/interpreter points to a missing binary (e.g. app trashed) -> silent exit 0
        (self.data / 'runtime' / 'interpreter').write_text(str(self.root / 'deleted' / 'python3') + '\n', encoding='utf-8')
        res3 = subprocess.run(
            ['/bin/sh', str(self.wrapper), '-B', 'client.py'],
            capture_output=True,
            env=self._base_env(path_dir=fake_bin),
            timeout=5,
        )
        self.assertEqual((res3.returncode, res3.stdout, res3.stderr), (0, b'', b''))
        self.assertFalse(called.exists())

    def test_bare_system_python_stub_without_clt_exits_silently_zero(self):
        # Test 1: real /usr/bin/python3 path match when CLT and Xcode are simulated absent
        env_real_path = self._base_env(extra={
            'RUN_PYTHON_CLT_CHECK': str(self.root / 'missing-clt-python3'),
            'RUN_PYTHON_XCODE_CHECK': str(self.root / 'missing-xcode-python3'),
        })
        res = subprocess.run(
            ['/bin/sh', str(self.wrapper), '-B', 'client.py'],
            capture_output=True,
            env=env_real_path,
            timeout=5,
        )
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, b'', b''))

        # Test 2: fake stub binary on PATH matching RUN_PYTHON_STUB_PATH is never executed
        stub_bin = self.root / 'stub-bin'
        called = self.root / 'stub-called.marker'
        stub_py = stub_bin / 'python3'
        stub_bin.mkdir()
        stub_py.write_text(f'#!/bin/sh\ntouch "{called}"\nexit 13\n', encoding='utf-8')
        os.chmod(stub_py, 0o755)
        env_fake_stub = self._base_env(path_dir=stub_bin, extra={
            'RUN_PYTHON_STUB_PATH': str(stub_py),
            'RUN_PYTHON_CLT_CHECK': str(self.root / 'missing-clt-python3'),
            'RUN_PYTHON_XCODE_CHECK': str(self.root / 'missing-xcode-python3'),
        })
        res2 = subprocess.run(
            ['/bin/sh', str(self.wrapper), '-B', 'client.py'],
            capture_output=True,
            env=env_fake_stub,
            timeout=5,
        )
        self.assertEqual((res2.returncode, res2.stdout, res2.stderr), (0, b'', b''))
        self.assertFalse(called.exists())

    def test_legacy_script_environment_falls_back_to_available_python3(self):
        fake_bin = self.root / 'usable-bin'
        _make_fake_python(fake_bin / 'python3', 'FALLBACK_PY')
        res = subprocess.run(
            ['/bin/sh', str(self.wrapper), '-B', 'hook_client.py'],
            input=b'payload',
            capture_output=True,
            env=self._base_env(path_dir=fake_bin),
            timeout=5,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, b'FALLBACK_PY|-B hook_client.py|payload')

    def test_wait_mode_for_sidecar_waits_for_interpreter_and_handles_sigterm(self):
        # 1) Under service-owner.json without interpreter, --wait stays alive instead of crash-looping,
        #    then execs as soon as runtime/interpreter appears.
        (self.data / 'service-owner.json').write_text(json.dumps({'owner': 'app', 'paused': False}), encoding='utf-8')
        marker = self.root / 'sidecar-ran.txt'
        interp = self.data / 'runtime' / 'python' / 'p1' / 'bin' / 'python3'
        interp.parent.mkdir(parents=True)
        interp.write_text(
            f'#!/bin/sh\nprintf "%s" "$*" > "{marker}"\nexit 0\n',
            encoding='utf-8',
        )
        os.chmod(interp, 0o755)

        env = self._base_env(extra={'RUN_PYTHON_WAIT_SLEEP': '0.05'})
        with subprocess.Popen(
            ['/bin/sh', str(self.wrapper), '--wait', '-B', 'bridge_client.py'],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc:
            try:
                time.sleep(0.15)
                self.assertIsNone(proc.poll(), '--wait must not crash-loop while interpreter is missing')
                (self.data / 'runtime' / 'interpreter').write_text(str(interp) + '\n', encoding='utf-8')
                rc = proc.wait(timeout=3.0)
                self.assertEqual(rc, 0)
                self.assertEqual(marker.read_text(encoding='utf-8'), '-B bridge_client.py')
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)

        # 2) Under service-disabled.json, --wait sleeps cleanly and exits 0 promptly on SIGTERM.
        (self.data / 'service-disabled.json').write_text('{}', encoding='utf-8')
        with subprocess.Popen(
            ['/bin/sh', str(self.wrapper), '--wait', '-B', 'bridge_client.py'],
            env=self._base_env(extra={'RUN_PYTHON_WAIT_SLEEP': '30'}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc2:
            try:
                time.sleep(0.15)
                self.assertIsNone(proc2.poll())
                proc2.send_signal(signal.SIGTERM)
                rc2 = proc2.wait(timeout=2.0)
                self.assertEqual(rc2, 0)
            finally:
                if proc2.poll() is None:
                    proc2.kill()
                    proc2.wait(timeout=2.0)


class PluginHookConfigsTests(unittest.TestCase):
    def test_all_four_host_plugins_use_run_python_sh_with_valid_configs(self):
        # 1. Codex hooks.json + .mcp.json
        codex_hooks = json.loads((ROOT / 'plugins/session-board/hooks/hooks.json').read_text(encoding='utf-8'))['hooks']
        self.assertTrue(codex_hooks)
        for event, groups in codex_hooks.items():
            for group in groups:
                for hook in group['hooks']:
                    cmd = hook['command']
                    self.assertTrue(cmd.startswith('/bin/sh '), (event, cmd))
                    self.assertIn('scripts/run-python.sh', cmd)
                    self.assertIn('scripts/hook_client.py', cmd)
                    self.assertNotIn('python3', cmd)
        codex_mcp = json.loads((ROOT / 'plugins/session-board/.mcp.json').read_text(encoding='utf-8'))
        relay = codex_mcp['mcpServers']['session_board_ui_relay']
        self.assertEqual(relay['command'], '/bin/sh')
        self.assertEqual(relay['args'], ['./scripts/run-python.sh', '-B', './scripts/relay_launcher.py'])
        self.assertIn('scripts/run-python.sh', install.package_info(ROOT, 'session-board')['files'])

        # 2. Claude hooks.json
        claude_hooks = json.loads((ROOT / 'plugins/session-board-claude/hooks/hooks.json').read_text(encoding='utf-8'))['hooks']
        self.assertTrue(claude_hooks)
        for event, groups in claude_hooks.items():
            for group in groups:
                for hook in group['hooks']:
                    cmd = hook['command']
                    self.assertTrue(cmd.startswith('/bin/sh '), (event, cmd))
                    self.assertIn('scripts/run-python.sh', cmd)
                    self.assertIn('scripts/claude_hook_client.py', cmd)
                    self.assertNotIn('python3', cmd)
        claude_pkg = claude_int.package(ROOT / 'plugins/session-board-claude')
        self.assertIn('scripts/run-python.sh', claude_pkg['files'])

        # 3. Antigravity hooks.json + sidecar.json
        agy_hooks = json.loads((ROOT / 'plugins/session-board-antigravity/hooks.json').read_text(encoding='utf-8'))['session-board']
        self.assertTrue(agy_hooks)
        for event, entries in agy_hooks.items():
            for entry in entries:
                handlers = entry.get('hooks', []) if 'hooks' in entry else [entry]
                for handler in handlers:
                    cmd = handler['command']
                    self.assertTrue(cmd.startswith('/bin/sh '), (event, cmd))
                    self.assertIn('scripts/run-python.sh', cmd)
                    self.assertIn('scripts/antigravity_hook_client.py', cmd)
                    self.assertNotIn('python3', cmd)
        sidecar = json.loads((ROOT / 'plugins/session-board-antigravity/sidecars/app_bridge/sidecar.json').read_text(encoding='utf-8'))
        self.assertEqual(sidecar['command'], '/bin/sh')
        self.assertEqual(sidecar['args'], ['../../scripts/run-python.sh', '--wait', '-B', 'bridge_client.py'])
        agy_pkg = agy_int.package(ROOT / 'plugins/session-board-antigravity')
        self.assertIn('scripts/run-python.sh', agy_pkg['files'])

        # 4. TRAE hook_plan + install_hooks + owned_command + uninstall
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            data = home / '.codex' / trae_int.DATA_NAME
            release = data / 'runtime' / 'releases' / 'rel1'
            (release / 'scripts').mkdir(parents=True)
            (release / 'scripts' / 'trae_hook.py').write_text('# stub\n', encoding='utf-8')
            (data / 'runtime-location.json').write_text(json.dumps({'root': str(release)}), encoding='utf-8')
            workspace = home / 'ws'
            workspace.mkdir()

            plan = trae_int.hook_plan(workspace, data, scope='both')
            receipt = trae_int.install_hooks(plan)
            self.assertTrue(receipt['ok'])
            runner = data / 'trae' / 'run-python.sh'
            self.assertTrue(runner.is_file())
            self.assertEqual(stat.S_IMODE(runner.stat().st_mode) & 0o755, 0o755)
            self.assertEqual(runner.read_bytes(), (ROOT / 'scripts' / 'run-python.sh').read_bytes())

            for item in plan['files']:
                cfg = json.loads(Path(item['path']).read_text(encoding='utf-8'))
                for event in trae_int.EVENTS:
                    cmd = cfg['hooks'][event][0]['hooks'][0]['command']
                    parts = shlex.split(cmd)
                    self.assertEqual(parts[0], '/bin/sh')
                    self.assertEqual(Path(parts[1]).resolve(), runner.resolve())
                    self.assertEqual(parts[2], '-B')
                    self.assertEqual(Path(parts[3]).resolve(), (data / 'trae-hook-client.py').resolve())
                    self.assertTrue(trae_int.owned_command(cmd, data))

            # Foreign /bin/sh wrapper must not be treated as owned
            foreign = shlex.join(['/bin/sh', str(home / 'other' / 'trae' / 'run-python.sh'), '-B', str(home / 'other' / 'trae-hook-client.py')])
            self.assertFalse(trae_int.owned_command(foreign, data))
            self.assertFalse(trae_int.owned_command('/bin/sh -c "echo hi"', data))

    def test_antigravity_sidecar_validation_accepts_legacy_and_rejects_tampered_sh(self):
        import shutil
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            # Legacy 1.1.0 python3 sidecar still passes ownership check for upgrade compatibility
            legacy = base / 'legacy-agy'
            shutil.copytree(ROOT / 'plugins/session-board-antigravity', legacy)
            (legacy / 'sidecars/app_bridge/sidecar.json').write_text(json.dumps({
                'command': '/usr/bin/python3',
                'args': ['-B', 'bridge_client.py'],
                'restart_policy': 'always',
            }), encoding='utf-8')
            self.assertTrue(agy_int._is_our_installed_dir(legacy))

            # Tampered /bin/sh wrapper pointing to an arbitrary script must be rejected
            evil = base / 'evil-agy'
            shutil.copytree(ROOT / 'plugins/session-board-antigravity', evil)
            (evil / 'sidecars/app_bridge/sidecar.json').write_text(json.dumps({
                'command': '/bin/sh',
                'args': ['/tmp/evil.sh', '-B', 'bridge_client.py'],
            }), encoding='utf-8')
            self.assertFalse(agy_int._is_our_installed_dir(evil))
            with self.assertRaises(agy_int.AntigravityIntegrationError):
                agy_int.package(evil)

            # Tampered /bin/sh wrapper with extra command flag must be rejected
            extra_flag = base / 'extra-flag-agy'
            shutil.copytree(ROOT / 'plugins/session-board-antigravity', extra_flag)
            (extra_flag / 'sidecars/app_bridge/sidecar.json').write_text(json.dumps({
                'command': '/bin/sh',
                'args': ['../../scripts/run-python.sh', '-c', 'bridge_client.py'],
            }), encoding='utf-8')
            self.assertFalse(agy_int._is_our_installed_dir(extra_flag))
            with self.assertRaises(agy_int.AntigravityIntegrationError):
                agy_int.package(extra_flag)


class RuntimeLocatorSchema2Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'home'
        self.data = self.root / 'data'
        self.project = self.root / 'project'
        self.home.mkdir()
        self.data.mkdir()
        (self.project / 'scripts').mkdir(parents=True)
        for name in ('server.py', 'service_control.py', 'service_runtime.py'):
            (self.project / 'scripts' / name).write_text('# v2\n', encoding='utf-8')
        (self.project / 'README.md').write_text('Independent SessionBoard\n', encoding='utf-8')

    def test_schema2_locator_and_interpreter_validation_for_script_and_app_modes(self):
        # App mode accepts executable python under <data>/runtime/python/
        app_py = _make_fake_python(self.data / 'runtime' / 'python' / 'pyhash1' / 'bin' / 'python3', 'APP')
        release = self.data / 'runtime' / 'releases' / 'relhash1'
        report_dir = self.root / 'report'
        report_dir.mkdir()
        written = install.write_runtime_locator(
            self.data, release, 'ver1', 'relhash1',
            python=str(app_py), installed_by='1.0.0', app_mode=True, report_dir=report_dir,
        )
        self.assertEqual(written['schema'], 2)
        self.assertEqual(written['root'], str(release))
        self.assertEqual(written['version'], 'ver1')
        self.assertEqual(written['content_hash'], 'relhash1')
        self.assertEqual(written['python'], str(app_py))
        self.assertEqual(written['installed_by'], '1.0.0')

        locator = json.loads((self.data / 'runtime-location.json').read_text(encoding='utf-8'))
        self.assertEqual(locator, written)
        interp = self.data / 'runtime' / 'interpreter'
        self.assertEqual(interp.read_text(encoding='utf-8'), str(app_py) + '\n')
        self.assertEqual(stat.S_IMODE(interp.stat().st_mode), 0o600)

        # App mode rejects python outside <data>/runtime/python/
        outside_py = _make_fake_python(self.root / 'outside' / 'python3', 'OUT')
        with self.assertRaises(install.InstallError):
            install.write_runtime_locator(
                self.data, release, 'ver1', 'relhash1',
                python=str(outside_py), app_mode=True,
            )
        # App mode rejects symlink escaping runtime/python/
        escape_link = self.data / 'runtime' / 'python' / 'pyhash1' / 'bin' / 'escape'
        escape_link.symlink_to(outside_py)
        with self.assertRaises(install.InstallError):
            install.write_runtime_locator(
                self.data, release, 'ver1', 'relhash1',
                python=str(escape_link), app_mode=True,
            )
        # App mode rejects non-executable file under runtime/python/
        non_exec = self.data / 'runtime' / 'python' / 'pyhash1' / 'bin' / 'not-exec'
        non_exec.write_text('#!/bin/sh\n', encoding='utf-8')
        os.chmod(non_exec, 0o600)
        with self.assertRaises(install.InstallError):
            install.write_runtime_locator(
                self.data, release, 'ver1', 'relhash1',
                python=str(non_exec), app_mode=True,
            )

    def test_apply_plan_writes_schema2_and_rollback_restores_interpreter_before(self):
        # 1) Runtime-only script install writes schema 2 + sys.executable + runtime/interpreter
        plan = install.make_plan(self.project, self.data, self.home, codex=False)
        self.assertEqual(plan['python'], sys.executable)
        plist = self.root / 'absent.plist'
        with patch.object(install.control, 'startup_lock', return_value=nullcontext()), \
             patch.object(install.control, '_assert_idle'), \
             patch.object(install.control, '_plist_path', return_value=plist), \
             patch.object(install, 'migrate_service', return_value={'changed': True, 'fresh_install': True, 'previous_root': None}), \
             patch.object(tunnel_control, 'install', return_value={'changed': False}):
            report_dir, report = install.apply_plan(plan)
        self.assertTrue(report['ok'])
        loc = json.loads((self.data / 'runtime-location.json').read_text(encoding='utf-8'))
        self.assertEqual(loc['schema'], 2)
        self.assertEqual(loc['root'], plan['release_root'])
        self.assertEqual(loc['python'], sys.executable)
        self.assertEqual((self.data / 'runtime' / 'interpreter').read_text(encoding='utf-8'), sys.executable + '\n')

        # 2) Upgrade to a newer python + release, then rollback restores both locator and interpreter-before
        old_release = Path(plan['release_root'])
        old_py = self.data / 'runtime' / 'python' / 'old' / 'bin' / 'python3'
        _make_fake_python(old_py, 'OLD')
        new_py = self.data / 'runtime' / 'python' / 'new' / 'bin' / 'python3'
        _make_fake_python(new_py, 'NEW')
        install.write_runtime_locator(
            self.data, old_release, plan['runtime_version'], plan['release_hash'],
            python=str(old_py), app_mode=True,
        )
        upgrade_report = self.root / 'upgrade-report'
        upgrade_report.mkdir()
        new_release = self.data / 'runtime' / 'releases' / 'new-rel'
        install.write_runtime_locator(
            self.data, new_release, 'new-ver', 'new-hash',
            python=str(new_py), app_mode=True, report_dir=upgrade_report,
        )
        self.assertEqual((upgrade_report / 'interpreter-before').read_text(encoding='utf-8'), str(old_py) + '\n')
        self.assertEqual((self.data / 'runtime' / 'interpreter').read_text(encoding='utf-8'), str(new_py) + '\n')

        rollback_plan = {
            'data_dir': str(self.data),
            'release_root': str(new_release),
            'locator': str(self.data / 'runtime-location.json'),
        }
        rollback_report = {'service': {'changed': True, 'previous_root': str(old_release)}}
        with patch.object(install, 'migrate_service', return_value={'changed': True}):
            install.rollback_runtime(rollback_plan, upgrade_report, rollback_report, timeout=15)
        self.assertTrue(rollback_report['runtime_rollback']['ok'])
        self.assertEqual(json.loads((self.data / 'runtime-location.json').read_text(encoding='utf-8'))['python'], str(old_py))
        self.assertEqual((self.data / 'runtime' / 'interpreter').read_text(encoding='utf-8'), str(old_py) + '\n')

        # 3) Rollback to a legacy schema-1 install (no interpreter-before, no python field) unlinks runtime/interpreter
        legacy_report = self.root / 'legacy-upgrade-report'
        legacy_report.mkdir()
        legacy_loc = {'schema': 1, 'root': str(old_release), 'version': plan['runtime_version'], 'content_hash': plan['release_hash']}
        (legacy_report / 'runtime-location-before.json').write_text(json.dumps(legacy_loc), encoding='utf-8')
        (self.data / 'runtime-location.json').write_text(json.dumps({'schema': 2, 'root': str(new_release), 'python': str(new_py)}), encoding='utf-8')
        (self.data / 'runtime' / 'interpreter').write_text(str(new_py) + '\n', encoding='utf-8')
        rollback_report2 = {'service': {'changed': True, 'previous_root': str(old_release)}}
        with patch.object(install, 'migrate_service', return_value={'changed': True}):
            install.rollback_runtime(rollback_plan, legacy_report, rollback_report2, timeout=15)
        self.assertEqual(json.loads((self.data / 'runtime-location.json').read_text(encoding='utf-8')), legacy_loc)
        self.assertFalse((self.data / 'runtime' / 'interpreter').exists())

        # 4) Fresh install rollback removes both runtime-location.json and runtime/interpreter
        fresh_report = self.root / 'fresh-report'
        fresh_report.mkdir()
        (self.data / 'runtime-location.json').write_text(json.dumps({'schema': 2, 'root': str(new_release)}), encoding='utf-8')
        (self.data / 'runtime' / 'interpreter').write_text(str(new_py) + '\n', encoding='utf-8')
        fresh_state = {'service': {'changed': True, 'fresh_install': True}}
        with patch.object(control, '_plist_path', return_value=plist), \
             patch.object(control, '_launch_info', return_value=None):
            install.rollback_runtime(rollback_plan, fresh_report, fresh_state, timeout=15)
        self.assertFalse((self.data / 'runtime-location.json').exists())
        self.assertFalse((self.data / 'runtime' / 'interpreter').exists())


class ServiceOwnerControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / 'data'
        self.data.mkdir()
        self.release = self.data / 'runtime' / 'releases' / 'r1'
        (self.release / 'scripts').mkdir(parents=True)
        (self.release / 'scripts' / 'server.py').write_text('# stub\n', encoding='utf-8')

    def test_read_and_write_service_owner_atomic_0600(self):
        self.assertIsNone(control.read_service_owner(self.data))
        written = control.write_service_owner(self.data, owner='app', bundle_id='net.jofun.tatai', paused=False)
        self.assertEqual(written['owner'], 'app')
        self.assertEqual(written['bundle_id'], 'net.jofun.tatai')
        self.assertFalse(written['paused'])
        owner_path = self.data / 'service-owner.json'
        self.assertEqual(stat.S_IMODE(owner_path.stat().st_mode), 0o600)
        loaded = control.read_service_owner(self.data)
        self.assertEqual(loaded['owner'], 'app')
        self.assertEqual(loaded['bundle_id'], 'net.jofun.tatai')
        self.assertFalse(loaded['paused'])

        # Corrupted JSON returns None gracefully
        owner_path.write_text('{bad json', encoding='utf-8')
        self.assertIsNone(control.read_service_owner(self.data))

    def test_ensure_server_app_owner_paused_skips_health_and_never_launches(self):
        control.write_service_owner(self.data, owner='app', bundle_id='net.jofun.tatai', paused=True)
        with patch.object(control, '_ready') as ready, \
             patch.object(control, '_health') as health, \
             patch.object(control, '_launch') as launch, \
             patch.object(control, '_launch_info') as launch_info, \
             patch.object(control, '_plist_path') as plist_path, \
             patch.object(control.subprocess, 'Popen') as popen:
            self.assertFalse(control.ensure_server(root=self.release, data_dir=self.data, timeout=1))
        ready.assert_not_called()
        health.assert_not_called()
        launch.assert_not_called()
        launch_info.assert_not_called()
        plist_path.assert_not_called()
        popen.assert_not_called()
        self.assertFalse((self.data / 'service-control.log').exists())

    def test_ensure_server_app_owner_offline_fails_fast_without_launchctl_or_popen(self):
        control.write_service_owner(self.data, owner='app', bundle_id='net.jofun.tatai', paused=False)
        with patch.object(control, '_expected_version', return_value='v1'), \
             patch.object(control, '_ready', return_value=None) as ready, \
             patch.object(control, '_launch') as launch, \
             patch.object(control, '_launch_info') as launch_info, \
             patch.object(control, '_plist_path') as plist_path, \
             patch.object(control.subprocess, 'Popen') as popen:
            self.assertFalse(control.ensure_server(root=self.release, data_dir=self.data, timeout=1))
        ready.assert_called_once()
        # managed must be False (app-owned, not launchd)
        self.assertIs(ready.call_args.args[3], False)
        launch.assert_not_called()
        launch_info.assert_not_called()
        plist_path.assert_not_called()
        popen.assert_not_called()

    def test_ensure_server_app_owner_online_returns_true_without_launchctl_or_popen(self):
        control.write_service_owner(self.data, owner='app', bundle_id='net.jofun.tatai', paused=False)
        with patch.object(control, '_expected_version', return_value='v1'), \
             patch.object(control, '_ready', return_value={'ok': True, 'pid': 1234, 'managed': False}) as ready, \
             patch.object(control, '_launch') as launch, \
             patch.object(control, '_launch_info') as launch_info, \
             patch.object(control, '_plist_path') as plist_path, \
             patch.object(control.subprocess, 'Popen') as popen:
            self.assertTrue(control.ensure_server(root=self.release, data_dir=self.data, timeout=1))
        ready.assert_called_once()
        self.assertIs(ready.call_args.args[3], False)
        launch.assert_not_called()
        launch_info.assert_not_called()
        plist_path.assert_not_called()
        popen.assert_not_called()

    def test_ensure_server_non_app_owner_preserves_script_mode_behavior(self):
        control.write_service_owner(self.data, owner='launchd', bundle_id=None, paused=True)
        plist = self.root / 'absent.plist'
        fake_proc = SimpleNamespace(poll=lambda: None)
        with patch.object(control, '_expected_version', return_value='v1'), \
             patch.object(control, '_plist_path', return_value=plist), \
             patch.object(control, '_ready', return_value=None), \
             patch.object(control, '_verified_listener', return_value=None), \
             patch.object(control, '_wait_ready', return_value={'ok': True}), \
             patch.object(control.subprocess, 'Popen', return_value=fake_proc) as popen:
            self.assertTrue(control.ensure_server(root=self.release, data_dir=self.data, timeout=1))
        popen.assert_called_once()


class ServiceActivityAndSummaryHttpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        for name, value in (
            ('DATA_DIR', self.folder),
            ('READ_MARKERS_FILE', self.folder / 'read-markers.json'),
            ('ARCHIVED_FILE', self.folder / 'archived-sessions.json'),
            ('FOLLOWUP_REQUESTS_FILE', self.folder / 'followup-requests.json'),
            ('CREATED_THREADS_FILE', self.folder / 'created-threads.json'),
            ('UPLOADS_DIR', self.folder / 'uploads'),
        ):
            p = patch.object(paths, name, value)
            p.start()
            self.addCleanup(p.stop)
        for p in (
            patch.object(session_hosts, 'DATA_DIR', self.folder),
            patch.object(session_hosts, 'DB', self.folder / 'hosts.sqlite3'),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(core_board, 'observation_boundary', return_value=1),
            patch.object(codex_app, 'relay_connected', return_value=True),
        ):
            p.start()
            self.addCleanup(p.stop)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=2)

    def _get(self, path, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            req_headers = {'Host': f'127.0.0.1:{self.port}'}
            if headers:
                req_headers.update(headers)
            conn.request('GET', path, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw.startswith(b'{') else raw)
        finally:
            conn.close()

    def test_activity_endpoint_auth_and_idle_vs_active_counts(self):
        # 1. Authentication checks
        st_no_tok, _ = self._get('/internal/service/activity')
        self.assertEqual(st_no_tok, 403)
        st_bad_tok, _ = self._get('/internal/service/activity', {'X-Board-Token': 'wrong-token'})
        self.assertEqual(st_bad_tok, 403)
        st_origin, _ = self._get('/internal/service/activity', {
            'X-Board-Token': self.board.token,
            'Origin': f'http://127.0.0.1:{self.port}',
        })
        self.assertEqual(st_origin, 403)

        # 2. Idle board
        auth = {'X-Board-Token': self.board.token}
        st, body = self._get('/internal/service/activity', auth)
        self.assertEqual(st, 200)
        self.assertEqual(body, {
            'active_cli_turns': 0,
            'pending_followups': 0,
            'active_count': 0,
            'idle': True,
        })

        # 3. Active runners (CliTurnRunner, AcpTurnRunner, AppServerBridge) + status-only active turn
        cli_runner = cli_turn_runner.CliTurnRunner('claude', root_session_id='s1', cwd='/tmp', command=['true'])
        acp_runner = agy_acp.AcpTurnRunner(root_session_id='s2', cwd='/tmp', prompt='hi', command=['true'])
        app_bridge = AppServerBridge('s3', 'hi', lambda *a, **k: None, self.folder / 'c.log')
        done_runner = cli_turn_runner.CliTurnRunner('claude', root_session_id='s4', cwd='/tmp', command=['true'])
        done_runner.completed = True

        with self.board.lock:
            self.board.followups['s1'] = {'status': 'running', 'bridge': cli_runner}
            self.board.followups['s2'] = {'status': 'running', 'bridge': acp_runner}
            self.board.followups['s3'] = {'status': 'starting', 'bridge': app_bridge}
            self.board.followups['s4'] = {'status': 'completed', 'bridge': done_runner}
            self.board.followups['s5'] = {'status': 'sending'}
            # Queued CLI followup (must be counted once in pending_followups, not double-counted)
            pending_cli_followups(self.board)['s6'] = {'provider': 'claude', 'request_id': 'r6', 'prompt': 'next'}
            self.board.followups['s6'] = {'status': 'waiting_session'}

        # Sidecar job in-flight (must be counted once in pending_followups, not double-counted as active_cli_turns)
        sidecar = agy_state.antigravity_sidecar(self.board)
        job = sidecar.enqueue('send_message', job_id='sc_job1', session_id='s7', prompt='hi')
        with self.board.lock:
            self.board.followups['s7'] = {
                'provider': 'antigravity',
                'transport': 'app_sidecar',
                'sidecar_job_id': job['job_id'],
                'status': 'starting',
            }

        # Native receipts: 1 sending, 1 dispatching, 1 completed (ignored)
        receipts = self.folder / 'native-receipts'
        receipts.mkdir()
        (receipts / 'a.json').write_text(json.dumps({'state': 'sending'}), encoding='utf-8')
        (receipts / 'b.json').write_text(json.dumps({'state': 'dispatching'}), encoding='utf-8')
        (receipts / 'c.json').write_text(json.dumps({'state': 'completed'}), encoding='utf-8')

        st2, active = self._get('/internal/service/activity', auth)
        self.assertEqual(st2, 200)
        self.assertEqual(active['active_cli_turns'], 4)   # s1, s2, s3, s5
        self.assertEqual(active['pending_followups'], 4)  # s6 (cli queue) + sc_job1 (sidecar) + a.json + b.json
        self.assertEqual(active['active_count'], 8)
        self.assertFalse(active['idle'])

        # Clearing everything returns idle=True
        cli_runner.completed = True
        acp_runner.completed = True
        app_bridge.completed = True
        sidecar.complete('sc_job1', {'ok': True})
        with self.board.lock:
            self.board.followups['s1']['status'] = 'completed'
            self.board.followups['s2']['status'] = 'completed'
            self.board.followups['s3']['status'] = 'completed'
            self.board.followups['s5']['status'] = 'completed'
            self.board.followups['s6']['status'] = 'completed'
            self.board.followups['s7']['status'] = 'completed'
            pending_cli_followups(self.board).clear()
        (receipts / 'a.json').write_text(json.dumps({'state': 'completed'}), encoding='utf-8')
        (receipts / 'b.json').unlink()

        st3, idle_body = self._get('/internal/service/activity', auth)
        self.assertEqual(st3, 200)
        self.assertEqual(idle_body, {
            'active_cli_turns': 0,
            'pending_followups': 0,
            'active_count': 0,
            'idle': True,
        })

    def test_summary_endpoint_counts_archive_filtering_hosts_and_no_side_effects(self):
        (self.folder / 'antigravity-integration.json').write_text(json.dumps({'enabled': True}), encoding='utf-8')
        sidecar = agy_state.antigravity_sidecar(self.board)
        sidecar.last_poll_at = time.time()

        s_codex_run = '11111111-1111-4111-8111-111111111111'
        s_codex_unread = '22222222-2222-4222-8222-222222222222'
        s_codex_archived = '33333333-3333-4333-8333-333333333333'
        s_claude_wait = '44444444-4444-4444-8444-444444444444'
        s_agy_desktop_q = '55555555-5555-4555-8555-555555555555'
        s_trae_read = '66666666-6666-4666-8666-666666666666'
        s_hidden_child = '77777777-7777-4777-8777-777777777777'

        now = time.time()
        with self.board.lock:
            self.board.sessions[s_codex_run] = {
                'session_id': s_codex_run, 'provider': 'codex', 'status': 'running',
                'observed_by_board': True, 'updated_at': now, 'last_activity_at': now,
            }
            self.board.followups[s_codex_run] = {'status': 'needs_approval'}

            self.board.sessions[s_codex_unread] = {
                'session_id': s_codex_unread, 'provider': 'codex', 'status': 'completed',
                'observed_by_board': True, 'app_unread': True, 'updated_at': now, 'last_activity_at': now,
            }

            # Archived session: running + unread + needs_input, must NOT count in top-level totals
            self.board.sessions[s_codex_archived] = {
                'session_id': s_codex_archived, 'provider': 'codex', 'status': 'completed',
                'observed_by_board': True, 'app_unread': True, 'needs_input': True,
                'updated_at': now - 100, 'last_activity_at': now - 100,
            }
            self.board.archived_sessions[s_codex_archived] = now - 50

            self.board.sessions[s_claude_wait] = {
                'session_id': s_claude_wait, 'provider': 'claude', 'status': 'running',
                'observed_by_board': True, 'updated_at': now, 'last_activity_at': now,
            }
            claude_state.claude_waits(self.board).open(s_claude_wait, 'question', 60, {'questions': []})

            self.board.sessions[s_agy_desktop_q] = {
                'session_id': s_agy_desktop_q, 'provider': 'antigravity', 'status': 'running',
                'observed_by_board': True, 'desktop_awaiting_question': True,
                'updated_at': now, 'last_activity_at': now,
            }

            self.board.sessions[s_trae_read] = {
                'session_id': s_trae_read, 'provider': 'trae', 'status': 'completed',
                'observed_by_board': True, 'app_unread': True,
                'updated_at': now - 10, 'last_activity_at': now - 10,
            }
            self.board.read_markers[s_trae_read] = now  # already read

            self.board.sessions[s_hidden_child] = {
                'session_id': s_hidden_child, 'provider': 'claude', 'status': 'running',
                'observed_by_board': True, 'updated_at': now, 'last_activity_at': now,
            }

        with self.board.events:
            self.board.event_seq = 17

        with patch.object(cli_continuations, 'all_child_ids', return_value={s_hidden_child}), \
             patch.object(claude_state, 'backfill_claude_effort', side_effect=AssertionError('must not backfill')), \
             patch.object(session_hosts, 'status', side_effect=AssertionError('must not probe TRAE sqlite/sockets')):
            st, summary = self._get('/api/summary')

        self.assertEqual(st, 200)
        self.assertEqual(summary['running_count'], 3)       # s_codex_run, s_claude_wait, s_agy_desktop_q
        self.assertEqual(summary['needs_action_count'], 3)  # codex needs_approval, claude question, agy desktop_awaiting_question
        self.assertEqual(summary['unread_count'], 1)        # s_codex_unread only (trae is read, archived is excluded)
        self.assertEqual(summary['total_count'], 5)         # excludes archived & hidden child
        self.assertEqual(summary['booted_at'], self.board.booted_at)
        self.assertEqual(summary['event_seq'], 17)

        hosts = summary['hosts']
        self.assertTrue(hosts['codex']['relay_connected'])
        self.assertEqual(hosts['codex']['sessions'], 3)
        self.assertEqual(hosts['claude']['status'], 'hooks_observed')
        self.assertEqual(hosts['claude']['sessions'], 1)
        self.assertEqual(hosts['antigravity']['status'], 'hooks_observed')
        self.assertTrue(hosts['antigravity']['sidecar_connected'])
        self.assertEqual(hosts['antigravity']['sessions'], 1)
        self.assertEqual(hosts['trae']['status'], 'hooks_observed')
        self.assertEqual(hosts['trae']['sessions'], 1)
        # Summary must not mutate board.sessions (e.g. child stays untouched, desktop_awaiting_question preserved)
        self.assertIn(s_hidden_child, self.board.sessions)
        self.assertTrue(self.board.sessions[s_agy_desktop_q]['desktop_awaiting_question'])


if __name__ == '__main__':
    unittest.main()
