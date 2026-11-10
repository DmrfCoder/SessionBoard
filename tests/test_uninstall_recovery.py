"""Full uninstall recovers through only the owning project's formal installer."""
from contextlib import ExitStack, contextmanager, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import project_lifecycle as lifecycle
import connection_lifecycle
import trae_integration


class UninstallRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / 'own-data'; self.data.mkdir()
        self.plist = self.root / 'own.plist'; self.plist.write_bytes(b'owned service')
        self.peer = self.root / 'peer-data'; self.peer.mkdir()
        (self.peer / 'service.pid').write_text('peer process remains alive')
        self.registry = self.data / 'trae-installations.json'
        self.registry.write_text(json.dumps({'workspaces': [{'workspace': '/retained/own/workspace'}]}))
        self.original_registry = self.registry.read_bytes()
        self.locked = False

    @contextmanager
    def lock(self, *args, **kwargs):
        self.assertFalse(self.locked)
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    @contextmanager
    def environment(self, *, trae_error=None, plugin_error=False, preflight_error=False, restore_code=0):
        control, install = lifecycle.control, lifecycle.install
        def restore(data, *, retained=False):
            self.assertIs(retained, True)
            self.assertFalse(self.locked, 'reinstall attempted while uninstall still holds startup_lock')
            self.assertEqual(Path(data), self.data)
            self.assertEqual(self.registry.read_bytes(), self.original_registry)
            print(json.dumps({'ok': restore_code == 0, 'service': control.SERVICE}))
            return restore_code
        with ExitStack() as stack:
            stack.enter_context(patch.object(control, 'startup_lock', side_effect=self.lock))
            stack.enter_context(patch.object(control, '_assert_idle'))
            stack.enter_context(patch.object(control, '_plist_path', return_value=self.plist))
            stack.enter_context(patch.object(install, '_plist_owned', return_value=({}, self.root)))
            stack.enter_context(patch.object(install, '_assert_managed_listener'))
            stack.enter_context(patch.object(control, '_launch_info', return_value={'pid': 123}))
            stack.enter_context(patch.object(control, '_listener_pids', return_value=[]))
            stack.enter_context(patch.object(control, '_launch'))
            idle = stack.enter_context(patch.object(connection_lifecycle, 'ensure_idle',
                side_effect=RuntimeError('MCP preflight refused') if preflight_error else None))
            stack.enter_context(patch.object(connection_lifecycle, 'shutdown'))
            stack.enter_context(patch.object(trae_integration, 'ensure_idle'))
            stack.enter_context(patch.object(trae_integration, 'shutdown'))
            stack.enter_context(patch.object(trae_integration, 'uninstall',
                side_effect=RuntimeError(trae_error) if trae_error else None,
                return_value={'extension': {'removed': True, 'extension': 'own-extension'}}))
            stack.enter_context(patch('app_server_bridge.resolve_codex_cli', return_value='/fake/codex'))
            cli = stack.enter_context(patch.object(subprocess, 'run',
                return_value=SimpleNamespace(returncode=1 if plugin_error else 0,
                                             stderr='official plugin removal failed' if plugin_error else '')))
            reinstall = stack.enter_context(patch.object(lifecycle, 'install_with_integrations', side_effect=restore))
            if control.SERVICE == 'session-board':
                import tunnel_control
                stack.enter_context(patch.object(tunnel_control, 'uninstall', return_value=True))
            yield reinstall, cli, idle
        self.assertEqual((self.peer / 'service.pid').read_text(), 'peer process remains alive')
        self.assertEqual(self.registry.read_bytes(), self.original_registry)

    def test_trae_cli_failure_recovers_own_install_after_releasing_lock(self):
        with self.environment(trae_error='isProtectedExtension undefined') as (reinstall, cli, _):
            with self.assertRaises(lifecycle.UninstallError) as caught:
                lifecycle.uninstall(self.data)
            reinstall.assert_called_once_with(self.data, retained=True)
            cli.assert_not_called()
        report = caught.exception.report
        self.assertIs(report['ok'], False)
        self.assertIn('isProtectedExtension undefined', report['error'])
        self.assertIs(report['rollback_success'], True)
        self.assertIn(lifecycle.control.LABEL, report['removed_before_failure'])
        self.assertEqual(report['rollback']['installation']['service'], lifecycle.control.SERVICE)

    def test_official_plugin_failure_recovers_only_this_projects_packages(self):
        with self.environment(plugin_error=True) as (reinstall, cli, _):
            with self.assertRaises(lifecycle.UninstallError) as caught:
                lifecycle.uninstall(self.data)
            reinstall.assert_called_once_with(self.data, retained=True)
            invoked = [call.args[0][3] for call in cli.call_args_list]
            self.assertTrue(set(invoked) <= {name + '@personal' for name in lifecycle.install.PLUGIN_NAMES})
        self.assertIn('Official plugin uninstall failed', caught.exception.report['error'])
        self.assertIs(caught.exception.report['rollback_success'], True)

    def test_preflight_failure_does_not_reinstall_or_change_installation(self):
        with self.environment(preflight_error=True) as (reinstall, cli, _):
            with self.assertRaisesRegex(RuntimeError, 'MCP preflight refused'):
                lifecycle.uninstall(self.data)
            reinstall.assert_not_called(); cli.assert_not_called()
        self.assertEqual(self.plist.read_bytes(), b'owned service')
        self.assertFalse((self.data / 'service-disabled.json').exists())

    def test_failed_recovery_reports_false_without_hiding_original_failure(self):
        with self.environment(trae_error='original TRAE CLI failure', restore_code=1):
            with self.assertRaises(lifecycle.UninstallError) as caught:
                lifecycle.uninstall(self.data)
        self.assertEqual(caught.exception.report['error'], 'original TRAE CLI failure')
        self.assertIs(caught.exception.report['rollback_success'], False)
        self.assertEqual(caught.exception.report['rollback']['exit_code'], 1)

    def test_service_only_failure_never_reinstalls_plugins(self):
        with self.environment() as (reinstall, _, idle):
            with patch.object(lifecycle.control, '_launch', side_effect=RuntimeError('stop failed')):
                with self.assertRaisesRegex(RuntimeError, 'stop failed'):
                    lifecycle.uninstall(self.data, plugins=False)
            reinstall.assert_not_called(); idle.assert_not_called()

    def test_cli_uninstall_failure_returns_nonzero_and_structured_rollback_result(self):
        report = {'ok': False, 'error': 'official removal failed', 'rollback_attempted': True,
                  'rollback_success': True}
        output = io.StringIO()
        with patch.object(sys, 'argv', ['project_lifecycle.py', 'uninstall', '--data-dir', str(self.data)]), \
             patch.object(lifecycle, 'uninstall', side_effect=lifecycle.UninstallError(report)), redirect_stdout(output):
            code = lifecycle.main()
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue()), report)


if __name__ == '__main__':
    unittest.main()
