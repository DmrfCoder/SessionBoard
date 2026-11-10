"""Isolated lifecycle checks: no launchd, plugin CLI or live user data is used."""
from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import project_install as install
import project_lifecycle as lifecycle
import service_control as control
import tunnel_control


class ProjectLifecycleIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / 'board-data'; self.data.mkdir()
        self.plist = self.root / 'board.plist'

    def test_service_and_plugin_names_are_specific_to_independent_board(self):
        self.assertEqual(control.SERVICE, 'session-board')
        self.assertEqual(control.LABEL, 'com.codex.session-board-ui')
        self.assertEqual(control.PORT, 50544)
        self.assertEqual(install.PLUGIN_NAMES, ('session-board',))

    def test_uninstall_only_removes_own_service_plugin_and_tunnel_and_preserves_data(self):
        keep = self.data / 'read-markers.json'; keep.write_text('owned user data')
        self.plist.write_bytes(b'isolated plist')
        with patch.object(control, 'startup_lock', return_value=nullcontext()), \
             patch.object(control, '_assert_idle'), \
             patch.object(control, '_plist_path', return_value=self.plist), \
             patch.object(install, '_plist_owned', return_value=({}, self.root)), \
             patch.object(install, '_assert_managed_listener'), \
             patch.object(control, '_launch_info', return_value={'pid': 123}), \
             patch.object(control, '_listener_pids', return_value=[]), \
             patch.object(control, '_launch') as launch, \
             patch.object(tunnel_control, 'uninstall', return_value=True) as tunnel, \
             patch('app_server_bridge.resolve_codex_cli', return_value='/fake/codex'), \
             patch.object(subprocess, 'run', return_value=SimpleNamespace(returncode=0, stderr='')) as cli:
            result = lifecycle.uninstall(self.data)
        self.assertFalse(self.plist.exists())
        self.assertEqual(keep.read_text(), 'owned user data')
        self.assertEqual(launch.call_args.args[0], ['launchctl', 'bootout', control._job()])
        self.assertEqual(cli.call_args.args[0], ['/fake/codex', 'plugin', 'remove', 'session-board@personal', '--json'])
        tunnel.assert_called_once_with(self.data.resolve())
        self.assertNotIn('codex-topic-context@personal', result['removed'])
        self.assertNotIn('codex-delivery-workflow@personal', result['removed'])

    def test_foreign_plist_prevents_every_stop_and_plugin_removal(self):
        self.plist.write_text('foreign')
        with patch.object(control, 'startup_lock', return_value=nullcontext()), \
             patch.object(control, '_assert_idle'), \
             patch.object(control, '_plist_path', return_value=self.plist), \
             patch.object(install, '_plist_owned', side_effect=install.InstallError('foreign owner')), \
             patch.object(control, '_launch') as launch, \
             patch.object(tunnel_control, 'uninstall') as tunnel, \
             patch.object(subprocess, 'run') as cli:
            with self.assertRaises(install.InstallError):
                lifecycle.uninstall(self.data)
        launch.assert_not_called(); tunnel.assert_not_called(); cli.assert_not_called()
        self.assertEqual(self.plist.read_text(), 'foreign')

    def test_uninstall_cannot_be_undone_by_a_still_loaded_hook(self):
        release = self.data / 'runtime/releases/reviewed'; (release / 'scripts').mkdir(parents=True)
        (release / 'scripts/server.py').write_text('pass')
        (self.data / 'runtime-location.json').write_text(json.dumps({'root': str(release)}))
        with patch.object(control, '_plist_path', return_value=self.plist), \
             patch.object(control, '_assert_idle'), \
             patch.object(control, '_listener_pids', return_value=[]), \
             patch.object(tunnel_control, 'uninstall', return_value=False):
            lifecycle.uninstall(self.data, plugins=False)
            with patch.object(control, '_expected_version', return_value='reviewed-version'), \
                 patch.object(control, '_ready', return_value=None), \
                 patch.object(control, '_verified_listener', return_value=None), \
                 patch.object(control, '_wait_ready', return_value={'ok': True}), \
                 patch.object(subprocess, 'Popen') as start:
                self.assertFalse(control.ensure_server(root=release, data_dir=self.data))
                start.assert_not_called()

    def test_fresh_install_refuses_foreign_listener_before_writing_plist(self):
        with patch.object(control, 'startup_lock', return_value=nullcontext()), \
             patch.object(control, '_assert_idle'), \
             patch.object(control, '_plist_path', return_value=self.plist), \
             patch.object(control, '_listener_pids', return_value=[999]), \
             patch.object(control, '_launch') as launch:
            with self.assertRaises(install.InstallError):
                install.migrate_service({'data_dir': str(self.data), 'release_root': str(self.root),
                                         'runtime_version': 'version'}, self.root)
        launch.assert_not_called(); self.assertFalse(self.plist.exists())

    def test_fresh_install_timeout_still_cleans_its_plist(self):
        now = [100.0]
        def timeout(*args, **kwargs):
            now[0] = 200.0
            raise control.ServiceControlError('startup timed out')
        def launch_info(deadline):
            control._remaining(deadline)
            return None
        with patch.object(control, 'startup_lock', return_value=nullcontext()), \
             patch.object(control, '_assert_idle'), \
             patch.object(control, '_plist_path', return_value=self.plist), \
             patch.object(control, '_listener_pids', return_value=[]), \
             patch.object(control, '_launch'), \
             patch.object(control, '_launch_info', side_effect=launch_info), \
             patch.object(control, '_wait_ready', side_effect=timeout), \
             patch.object(install.time, 'monotonic', side_effect=lambda: now[0]):
            with self.assertRaises(Exception):
                install.migrate_service({'data_dir': str(self.data), 'release_root': str(self.root),
                                         'runtime_version': 'version'}, self.root, timeout=45)
        self.assertFalse(self.plist.exists(), 'failed fresh install left an auto-start LaunchAgent behind')

    def test_fresh_late_failure_rolls_back_tunnel_and_runtime_locator(self):
        self.plist.write_bytes(b'new service')
        locator = self.data / 'runtime-location.json'
        release = str(self.data / 'runtime/releases/new')
        locator.write_text(json.dumps({'root': release}))
        plan = {'data_dir': str(self.data), 'release_root': release, 'locator': str(locator)}
        report = {'service': {'changed': True, 'fresh_install': True},
                  'tunnel': {'enabled': True, 'label': tunnel_control.LABEL}}
        with patch.object(control, '_plist_path', return_value=self.plist), \
             patch.object(control, '_launch_info', return_value=None), \
             patch.object(tunnel_control, 'restore', return_value={'restored': False}) as tunnel:
            install.rollback_runtime(plan, self.root, report, timeout=45)
        self.assertFalse(self.plist.exists())
        self.assertFalse(locator.exists(), 'failed fresh installation left its launcher location active')
        tunnel.assert_called_once()
        self.assertEqual(Path(tunnel.call_args.args[0]), self.root)
        self.assertEqual(Path(tunnel.call_args.args[1]), self.data)


if __name__ == '__main__':
    unittest.main()
