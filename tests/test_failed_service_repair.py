"""Repair admission for an owned failed LaunchAgent, without fake health."""
from contextlib import nullcontext
import os
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import project_install as install


class FailedServiceRepairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.old = self.base / 'old'; (self.old / 'scripts').mkdir(parents=True)
        (self.old / 'scripts/server.py').write_text('original service')
        self.new = self.base / 'new'; (self.new / 'scripts').mkdir(parents=True)
        (self.new / 'scripts/server.py').write_text('fixed service')
        self.plist = self.base / 'own.plist'
        self.original = plistlib.dumps({'Label': install.control.LABEL,
            'ProgramArguments': ['/usr/bin/python3', str(self.old / 'scripts/server.py')]})
        install.atomic_bytes(self.plist, self.original, 0o600)
        self.data = self.base / 'own-data'; self.data.mkdir()
        self.identity = {'pid': 42, 'uid': os.getuid(),
                         'command': '/usr/bin/python3 ' + str(self.old / 'scripts/server.py')}

    def check(self, identity, *, exited=True):
        with patch.object(install.control, '_plist_path', return_value=self.plist), \
             patch.object(install.control, '_verified_listener', return_value=None), \
             patch.object(install.control, '_launch_info', return_value={'pid': 42}), \
             patch.object(install.control, '_process_identity', return_value=identity), \
             patch.object(install.os, 'kill', side_effect=ProcessLookupError if exited else None), \
             patch.object(install.control, '_stop_health') as health:
            result = install._assert_managed_listener(self.old, self.data, 999999999)
        health.assert_not_called()
        return result

    def test_crashloop_pid_with_exact_user_and_script_is_repairable(self):
        self.assertEqual(self.check(self.identity), (None, {'pid': 42}))

    def test_already_exited_pid_is_repairable_using_its_owned_job_label(self):
        self.assertEqual(self.check(None), (None, {'pid': 42}))

    def test_unreadable_but_live_pid_is_not_treated_as_an_exited_process(self):
        with self.assertRaises(install.InstallError):
            self.check(None, exited=False)

    def test_unknown_live_pid_or_different_user_is_rejected(self):
        for identity in [{**self.identity, 'uid': os.getuid() + 1},
                         {**self.identity, 'command': '/usr/bin/python3 /other-project/scripts/server.py'},
                         {**self.identity, 'command': '/bin/sh ' + str(self.old / 'scripts/server.py')}]:
            with self.subTest(identity=identity):
                with self.assertRaises(install.InstallError):
                    self.check(identity)

    def test_plist_changed_to_another_root_is_rejected_even_after_pid_exit(self):
        install.atomic_bytes(self.plist, plistlib.dumps({'Label': install.control.LABEL,
            'ProgramArguments': ['/usr/bin/python3', str(self.new / 'scripts/server.py')]}), 0o600)
        with self.assertRaises(install.InstallError):
            self.check(None)

    def test_formal_replacement_unloads_only_own_failed_job_and_checks_new_readiness(self):
        plan = {'data_dir': str(self.data), 'release_root': str(self.new), 'runtime_version': 'fixed-version'}
        report = self.base / 'report'; report.mkdir()
        ready = {'ok': True, 'pid': 43, 'runtime': {'root': str(self.new), 'version': 'fixed-version'}}
        with patch.object(install.control, 'startup_lock', return_value=nullcontext()), \
             patch.object(install.control, '_assert_idle'), \
             patch.object(install.control, '_plist_path', return_value=self.plist), \
             patch.object(install.control, '_verified_listener', return_value=None), \
             patch.object(install.control, '_launch_info', side_effect=[{'pid': 42}, None]), \
             patch.object(install.control, '_process_identity', return_value=self.identity), \
             patch.object(install.control, '_listener_pids', return_value=[]), \
             patch.object(install.control, '_stop_health') as health, \
             patch.object(install.control, '_launch') as launch, \
             patch.object(install.control, '_wait_ready', return_value=ready) as wait:
            result = install.migrate_service(plan, report)
        self.assertTrue(result['ok'])
        health.assert_not_called()
        self.assertEqual(launch.call_args_list[0].args[0], ['launchctl', 'bootout', install.control._job()])
        self.assertEqual(launch.call_args_list[1].args[0], ['launchctl', 'bootstrap', install.control._domain(), str(self.plist)])
        self.assertEqual(wait.call_args.args[:2], (self.new, 'fixed-version'))

    def test_failed_replacement_restores_old_plist_and_loaded_job(self):
        plan = {'data_dir': str(self.data), 'release_root': str(self.new), 'runtime_version': 'fixed-version'}
        report = self.base / 'report'; report.mkdir()
        with patch.object(install.control, 'startup_lock', return_value=nullcontext()), \
             patch.object(install.control, '_assert_idle'), \
             patch.object(install.control, '_plist_path', return_value=self.plist), \
             patch.object(install.control, '_verified_listener', return_value=None), \
             patch.object(install.control, '_launch_info', side_effect=[{'pid': 42}, None, None]), \
             patch.object(install.control, '_process_identity', return_value=self.identity), \
             patch.object(install.control, '_listener_pids', return_value=[]), \
             patch.object(install.control, '_launch', side_effect=[None, install.InstallError('bootstrap failed'), None]) as launch:
            with self.assertRaises(install.InstallError):
                install.migrate_service(plan, report)
        self.assertEqual(self.plist.read_bytes(), self.original)
        self.assertEqual(launch.call_args_list[-1].args[0], ['launchctl', 'bootstrap', install.control._domain(), str(self.plist)])


if __name__ == '__main__':
    unittest.main()
