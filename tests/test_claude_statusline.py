"""Claude quota on the board comes from the freshest source: status line or desktop App."""
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_launch
import claude_sessions
import claude_statusline

STATUS = {'rate_limits': {'five_hour': {'used_percentage': 23.5, 'resets_at': 1795070000},
                          'seven_day': {'used_percentage': 6, 'resets_at': '2026-11-23T08:00:00Z'}}}


class Result:
    returncode = 0
    stdout = stderr = ''


class StatusLineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.usage = self.base / 'claude-plan-usage.json'

    def tearDown(self):
        self.tmp.cleanup()

    def test_records_windows_with_reset_times(self):
        self.assertTrue(claude_statusline.record(STATUS, self.usage, now=100))
        data = json.loads(self.usage.read_text())
        self.assertEqual(data['sampledAt'], 100)
        self.assertEqual(data['windows'][0], {'windowDurationMins': 300, 'remainingPercent': 76.5,
                                              'resetsAt': 1795070000})
        self.assertEqual(data['windows'][1]['windowDurationMins'], 10080)
        self.assertEqual(data['windows'][1]['resetsAt'], datetime(2026, 11, 23, 8, tzinfo=timezone.utc).timestamp())

    def test_unchanged_usage_is_rewritten_only_when_old(self):
        claude_statusline.record(STATUS, self.usage, now=100)
        self.assertFalse(claude_statusline.record(STATUS, self.usage, now=110))
        self.assertTrue(claude_statusline.record(STATUS, self.usage, now=200))

    def test_no_rate_limits_writes_nothing(self):
        self.assertFalse(claude_statusline.record({'rate_limits': None}, self.usage))
        self.assertFalse(claude_statusline.record({}, self.usage))
        self.assertFalse(self.usage.exists())

    def test_board_uses_newer_of_app_and_status_line_samples(self):
        app = self.base / 'plan-usage-history.json'
        app.write_text(json.dumps({'samples': [{'t': 50_000, 'u': {'fh': 0, 'sd': 6}}]}))
        self.assertEqual(claude_sessions.latest_plan_usage(self.usage, app)['sampledAt'], 50)
        claude_statusline.record(STATUS, self.usage, now=100)
        latest = claude_sessions.latest_plan_usage(self.usage, app)
        self.assertEqual(latest['sampledAt'], 100)
        self.assertEqual(latest['windows'][0]['resetsAt'], 1795070000)
        app.write_text(json.dumps({'samples': [{'t': 500_000, 'u': {'fh': 10, 'sd': 6}}]}))
        self.assertEqual(claude_sessions.latest_plan_usage(self.usage, app)['sampledAt'], 500)

    def launch_settings(self, cwd, home):
        seen = {}

        def run(command, **kwargs):
            seen['command'] = command
            return Result()
        with unittest.mock.patch.object(claude_launch, 'SCREEN', sys.executable), \
                unittest.mock.patch.object(claude_launch.Path, 'home', return_value=home):
            claude_launch.launch(cwd, 'hi', run=run, claude='/bin/echo', usage_path=self.usage)
        command = seen['command']
        return json.loads(command[command.index('--settings') + 1]) if '--settings' in command else {}

    def test_launch_adds_recording_status_line_when_none_configured(self):
        home, cwd = self.base / 'home', self.base / 'project'
        cwd.mkdir()
        settings = self.launch_settings(str(cwd), home)
        parts = shlex.split(settings['statusLine']['command'])
        self.assertTrue(parts[2].endswith('claude_statusline.py'))
        self.assertEqual(parts[3], str(self.usage))

    def test_launch_keeps_users_own_status_line(self):
        home, cwd = self.base / 'home', self.base / 'project'
        (home / '.claude').mkdir(parents=True)
        cwd.mkdir()
        (home / '.claude' / 'settings.json').write_text(json.dumps({'statusLine': {'type': 'command', 'command': 'x'}}))
        self.assertNotIn('statusLine', self.launch_settings(str(cwd), home))


class UserStatusLineInstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / 'home'
        self.data = Path(self.tmp.name) / 'data'
        self.settings = self.home / '.claude' / 'settings.json'
        self.settings.parent.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def read(self):
        return json.loads(self.settings.read_text())

    def test_install_keeps_other_settings_and_uninstall_removes_only_its_own(self):
        self.settings.write_text(json.dumps({'model': 'opus', 'permissions': {'allow': ['Read']}}))
        result = claude_statusline.install_user_status_line(self.data, self.home)
        self.assertTrue(result['installed'])
        settings = self.read()
        self.assertEqual((settings['model'], settings['permissions']), ('opus', {'allow': ['Read']}))
        parts = shlex.split(settings['statusLine']['command'])
        self.assertEqual(parts[2:], [str(self.data / 'claude-statusline.py'), str(self.data / 'claude-plan-usage.json')])
        self.assertTrue((self.data / 'claude-statusline.py').is_file(), 'a stable copy outlives runtime upgrades')
        self.assertTrue(claude_statusline.install_user_status_line(self.data, self.home)['already'])
        self.assertTrue(claude_statusline.remove_user_status_line(self.data, self.home)['removed'])
        self.assertEqual(self.read(), {'model': 'opus', 'permissions': {'allow': ['Read']}})

    def test_users_own_status_line_is_never_replaced_or_removed(self):
        own = {'statusLine': {'type': 'command', 'command': 'my-line'}}
        self.settings.write_text(json.dumps(own))
        self.assertFalse(claude_statusline.install_user_status_line(self.data, self.home)['installed'])
        self.assertEqual(self.read(), own)
        claude_statusline.install_user_status_line(self.data, Path(self.tmp.name) / 'other-home')
        self.assertFalse(claude_statusline.remove_user_status_line(self.data, self.home)['removed'])
        self.assertEqual(self.read(), own)

    def test_unreadable_settings_are_left_alone(self):
        self.settings.write_text('{not json')
        self.assertFalse(claude_statusline.install_user_status_line(self.data, self.home)['installed'])
        self.assertEqual(self.settings.read_text(), '{not json')

    def test_installed_copy_records_usage_from_status_line_input(self):
        claude_statusline.install_user_status_line(self.data, self.home)
        import subprocess
        command = self.read()['statusLine']['command']
        result = subprocess.run(command, shell=True, input=json.dumps(STATUS), capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, ''))
        recorded = json.loads((self.data / 'claude-plan-usage.json').read_text())
        self.assertEqual(recorded['windows'][0]['remainingPercent'], 76.5)


import unittest.mock  # noqa: E402

if __name__ == '__main__':
    unittest.main()
