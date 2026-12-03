"""Claude quota on the board comes from the freshest source: status line, `/usage` PTY sampler, or desktop App."""
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib import request
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_launch
import claude_sessions
import claude_statusline
import server
from tatai.web import handler as web_handler
from tatai.web import routes as web_routes
from tatai import paths
import session_hosts as hosts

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


class ClaudeUsageParserAndPtyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.data = self.root / 'data'
        self.data.mkdir()
        self.usage = self.data / 'claude-plan-usage.json'
        with claude_statusline._probe_lock:
            claude_statusline._probe_state.update(last_at=0.0, running=False, auth_required=False, cli_missing=False)

    def test_render_vt_screen_and_parse_usage_screen_handles_ink_diff_redraws(self):
        # Simulate initial cached Ink frame with "Refreshing usage…" followed by ANSI cursor-up + erase-line overwrite
        raw = (
            b'\x1b]0;Claude Code\x07'
            b'Current session\r\n'
            b'99% 99% used\r\n'
            b'Resets 4:40am (America/Los_Angeles)\r\n'
            b'Current week (all models)\r\n'
            b'80% 80% used\r\n'
            b'Resets Nov 23 at 4pm (America/Los_Angeles)\r\n'
            b'Current week (Fable)\r\n'
            b'90% 90% used\r\n'
            b'Resets Nov 23 at 4pm (America/Los_Angeles)\r\n'
            b'Refreshing usage\xe2\x80\xa6\r\n'
            # Ink redraws in-place: move up 9 rows to row 1 (99% -> 100%), down 2 to row 4 (80% -> 81%),
            # down 2 to row 7 (90% -> 91%), down 1 to row 9 and erase "Refreshing usage…"
            b'\x1b[9A\x1b[2K\x1b[1m100% 100% used\x1b[0m\r\n'
            b'\x1b[2B\x1b[2K81% 81% used\r\n'
            b'\x1b[2B\x1b[2K91% 91% used\r\n'
            b'\x1b[1B\x1b[2K'
            b'Usage credits\r\n'
            b'50% used\r\n'
            b'Resets Dec 1 (America/Los_Angeles)\r\n'
        )
        screen = claude_statusline.render_vt_screen(raw, rows=80, cols=160)
        self.assertNotIn('Refreshing usage', screen)
        self.assertIn('100% 100% used', screen)
        self.assertIn('81% 81% used', screen)
        self.assertIn('91% 91% used', screen)

        la = ZoneInfo('America/Los_Angeles')
        now = datetime(2026, 11, 22, 3, 15, tzinfo=la).timestamp()
        parsed_w, parsed_e = claude_statusline.parse_usage_screen(screen, now=now)
        self.assertEqual(len(parsed_w), 2)
        self.assertEqual(parsed_w[0]['windowDurationMins'], 300)
        self.assertEqual(parsed_w[0]['remainingPercent'], 0)
        self.assertEqual(parsed_w[0]['resetsAt'], datetime(2026, 11, 22, 4, 40, tzinfo=la).timestamp())

        self.assertEqual(parsed_w[1]['windowDurationMins'], 10080)
        self.assertEqual(parsed_w[1]['remainingPercent'], 19)
        self.assertEqual(parsed_w[1]['resetsAt'], datetime(2026, 11, 23, 16, 0, tzinfo=la).timestamp())

        self.assertEqual(len(parsed_e), 1)
        self.assertEqual(parsed_e[0]['model'], 'Fable')
        self.assertEqual(parsed_e[0]['remainingPercent'], 9)
        self.assertEqual(parsed_e[0]['resetsAt'], datetime(2026, 11, 23, 16, 0, tzinfo=la).timestamp())

        # Also verify "% left" / "% remaining" format
        alt = 'Current session\n42% left\nCurrent week\n73.5% remaining\n'
        alt_w, alt_e = claude_statusline.parse_usage_screen(alt, now=now)
        self.assertEqual(alt_w, [
            {'windowDurationMins': 300, 'remainingPercent': 42},
            {'windowDurationMins': 10080, 'remainingPercent': 73.5},
        ])
        self.assertEqual(alt_e, [])

    def test_parse_reset_time_formats_and_rollovers(self):
        la = ZoneInfo('America/Los_Angeles')
        local_tz = datetime.now().astimezone().tzinfo
        now_before = datetime(2026, 11, 22, 3, 15, tzinfo=la).timestamp()
        now_after = datetime(2026, 11, 22, 5, 0, tzinfo=la).timestamp()

        # Same-day & next-day rollover for time-only strings
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets 4:40am (America/Los_Angeles)', now=now_before),
            datetime(2026, 11, 22, 4, 40, tzinfo=la).timestamp(),
        )
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets 4:40am (America/Los_Angeles)', now=now_after),
            datetime(2026, 11, 23, 4, 40, tzinfo=la).timestamp(),
        )
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets 12am (America/Los_Angeles)', now=now_before),
            datetime(2026, 11, 23, 0, 0, tzinfo=la).timestamp(),
        )
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets 12:30pm (America/Los_Angeles)', now=now_before),
            datetime(2026, 11, 22, 12, 30, tzinfo=la).timestamp(),
        )
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets 16:40 (America/Los_Angeles)', now=now_before),
            datetime(2026, 11, 22, 16, 40, tzinfo=la).timestamp(),
        )

        # Month + day formats
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets Nov 23 at 4pm (America/Los_Angeles)', now=now_before),
            datetime(2026, 11, 23, 16, 0, tzinfo=la).timestamp(),
        )
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets Nov 23 at 3:59pm (America/Los_Angeles)', now=now_before),
            datetime(2026, 11, 23, 15, 59, tzinfo=la).timestamp(),
        )
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets Nov 23 (America/Los_Angeles)', now=now_before),
            datetime(2026, 11, 23, 0, 0, tzinfo=la).timestamp(),
        )
        # Missing/invalid timezone falls back to local system timezone
        now_local = datetime(2026, 11, 22, 10, 0, tzinfo=local_tz).timestamp()
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets 3:59 pm', now=now_local),
            datetime(2026, 11, 22, 15, 59, tzinfo=local_tz).timestamp(),
        )
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets Nov 23, 3:59 PM', now=now_local),
            datetime(2026, 11, 23, 15, 59, tzinfo=local_tz).timestamp(),
        )
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets November 23 at 15:59 (Invalid/Zone)', now=now_local),
            datetime(2026, 11, 23, 15, 59, tzinfo=local_tz).timestamp(),
        )

        # Dec -> Jan year rollover
        now_dec = datetime(2026, 12, 28, 12, 0, tzinfo=la).timestamp()
        self.assertEqual(
            claude_statusline.parse_reset_time('Resets Jan 3 at 4pm (America/Los_Angeles)', now=now_dec),
            datetime(2027, 1, 3, 16, 0, tzinfo=la).timestamp(),
        )

        # Relative fallback
        self.assertEqual(claude_statusline.parse_reset_time('Resets in 2h 15m', now=1000.0), 1000.0 + 2 * 3600 + 15 * 60)
        self.assertEqual(claude_statusline.parse_reset_time('Resets in 45m', now=1000.0), 1000.0 + 45 * 60)
        self.assertEqual(claude_statusline.parse_reset_time('Resets in 3d 4h', now=1000.0), 1000.0 + 3 * 86400 + 4 * 3600)
        self.assertIsNone(claude_statusline.parse_reset_time('not a reset time', now=1000.0))

    def test_sample_now_pty_captures_live_usage_and_handles_auth_trust_and_missing(self):
        # 1. Authenticated fake claude script: checks flags, stripped env, /usage injection, and Ink redraw
        meta_out = self.root / 'captured-env.json'
        fake_claude = self.root / 'fake-claude'
        fake_claude.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys, time, tty\n'
            'tty.setraw(0)\n'  # like Claude Code's Ink UI: no echo, so the exiting fake has no tty output left to drain
            f'open({str(meta_out)!r}, "w").write(json.dumps({{"argv": sys.argv[1:], '
            '"has_claudecode": "CLAUDECODE" in os.environ, '
            '"has_sb": any(k.startswith("SESSION_BOARD_") for k in os.environ)}))\n'
            'sys.stdout.write("Claude Code\\r\\nTry \\"help\\"\\r\\n")\n'
            'sys.stdout.flush()\n'
            'buf = ""\n'
            'while "/usage" not in buf:\n'
            '    ch = sys.stdin.read(1)\n'
            '    if not ch:\n'
            '        break\n'
            '    buf += ch\n'
            'sys.stdout.write('
            '"Current session\\r\\n99% 99% used\\r\\nResets 4:40am (America/Los_Angeles)\\r\\n'
            'Current week (all models)\\r\\n80% 80% used\\r\\nResets Nov 23 at 4pm (America/Los_Angeles)\\r\\n'
            'Current week (Fable)\\r\\n90% 90% used\\r\\nResets Nov 23 at 4pm (America/Los_Angeles)\\r\\n'
            'Refreshing usage\\u2026\\r\\n")\n'
            'sys.stdout.flush()\n'
            'time.sleep(0.08)\n'
            'sys.stdout.write("\\x1b[9A\\x1b[2K100% 100% used\\r\\n\\x1b[2B\\x1b[2K81% 81% used\\r\\n'
            '\\x1b[2B\\x1b[2K91% 91% used\\r\\n\\x1b[1B\\x1b[2K")\n'
            'sys.stdout.flush()\n'
            'time.sleep(2.0)\n',
            encoding='utf-8',
        )
        fake_claude.chmod(stat.S_IRWXU)

        with patch.dict(os.environ, {'CLAUDECODE': '1', 'SESSION_BOARD_TEST_VAR': '1'}):
            t0 = time.monotonic()
            snap = claude_statusline.sample_now(
                self.data, cli=str(fake_claude), home=self.home, cwd=str(self.root), timeout=5.0, force=True,
            )
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0, 'should exit right after Refreshing usage disappears')
        meta = json.loads(meta_out.read_text(encoding='utf-8'))
        self.assertEqual(meta['argv'], ['--safe-mode', '--ax-screen-reader'])
        self.assertFalse(meta['has_claudecode'])
        self.assertFalse(meta['has_sb'])
        self.assertEqual([w['windowDurationMins'] for w in snap['windows']], [300, 10080])
        self.assertEqual([w['remainingPercent'] for w in snap['windows']], [0, 19])
        self.assertTrue(all(isinstance(w.get('resetsAt'), float) for w in snap['windows']))
        self.assertEqual(snap['extraModels'][0]['model'], 'Fable')
        self.assertEqual(snap['extraModels'][0]['remainingPercent'], 9)

        # Verify board_plan_usage preserves extraModels
        loaded = claude_sessions.board_plan_usage(self.usage)
        self.assertEqual(loaded['extraModels'][0]['model'], 'Fable')
        self.assertEqual(loaded['extraModels'][0]['remainingPercent'], 9)

        # 2. Unauthenticated early exit
        self.usage.unlink()
        with claude_statusline._probe_lock:
            claude_statusline._probe_state['last_at'] = 0.0
        unauth_cli = self.root / 'fake-claude-unauth'
        unauth_cli.write_text('#!/bin/sh\nprintf "Not logged in. Please run /login\\r\\n"\nsleep 5\n', encoding='utf-8')
        unauth_cli.chmod(stat.S_IRWXU)
        t0 = time.monotonic()
        snap_unauth = claude_statusline.sample_now(
            self.data, cli=str(unauth_cli), home=self.home, cwd=str(self.root), timeout=4.0, force=True,
        )
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(snap_unauth['windows'], [])
        self.assertTrue(snap_unauth.get('authRequired'))

        # 3. Trust prompt early exit (no hang, not authRequired)
        with claude_statusline._probe_lock:
            claude_statusline._probe_state.update(last_at=0.0, auth_required=False)
        trust_cli = self.root / 'fake-claude-trust'
        trust_cli.write_text('#!/bin/sh\nprintf "Quick safety check\\r\\nDo you trust this folder?\\r\\n"\nsleep 5\n', encoding='utf-8')
        trust_cli.chmod(stat.S_IRWXU)
        t0 = time.monotonic()
        snap_trust = claude_statusline.sample_now(
            self.data, cli=str(trust_cli), home=self.home, cwd=str(self.root), timeout=4.0, force=True,
        )
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(snap_trust['windows'], [])
        self.assertFalse(snap_trust.get('authRequired'))

        # 4. Missing CLI
        with claude_statusline._probe_lock:
            claude_statusline._probe_state.update(last_at=0.0, cli_missing=False)
        snap_missing = claude_statusline.sample_now(
            self.data, cli=str(self.root / 'missing-claude'), home=self.home, force=True,
        )
        self.assertTrue(snap_missing.get('cliMissing'))

    def test_http_claude_usage_endpoint_refresh_and_hook_trigger(self):
        app_usage = self.root / 'plan-usage-history.json'
        projects = self.root / 'projects'
        projects.mkdir()
        patches = [
            patch.object(hosts, 'DATA_DIR', self.data),
            patch.object(hosts, 'DB', self.data / 'hosts.sqlite3'),
            patch.object(claude_sessions, 'PROJECTS_DIR', projects),
            patch.object(claude_sessions, 'PLAN_USAGE_PATH', app_usage),
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.usage),
            patch.object(web_routes, '_host_installed', return_value=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        board = ThreadingHTTPServer(('127.0.0.1', 0), web_handler.Handler)
        board.token = 'tok'
        board.lock = threading.RLock()
        board.transcript_lock = threading.Lock()
        board.sessions, board.excluded_sessions, board.transcripts = {}, set(), {}
        board.claude_transcripts, board.followups, board.rollout_paths, board.followup_requests = {}, {}, {}, {}
        t = threading.Thread(target=board.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (board.shutdown(), board.server_close(), t.join()))

        def get_json(path):
            req = request.Request(f'http://127.0.0.1:{board.server_port}{path}', headers={'Host': '127.0.0.1'})
            with request.urlopen(req, timeout=3) as resp:
                return resp.status, json.loads(resp.read())

        # Case 1: Desktop App only sample (fresh timestamp, but NO resetsAt) -> triggers background sample!
        app_usage.write_text(json.dumps({'samples': [{'t': int(time.time() * 1000), 'u': {'fh': 0, 'sd': 64}}]}))
        with patch.object(claude_statusline, 'trigger_background_sample', return_value=True) as bg:
            code, body = get_json('/api/claude-usage-limits')
        self.assertEqual(code, 200)
        self.assertTrue(body.get('sampling'))
        bg.assert_called_once_with(self.data)

        # Case 2: Fresh board sample WITH resetsAt -> does NOT trigger background sample
        claude_statusline.record_sampled_windows(
            [
                {'windowDurationMins': 300, 'remainingPercent': 0, 'resetsAt': time.time() + 3600},
                {'windowDurationMins': 10080, 'remainingPercent': 19, 'resetsAt': time.time() + 86400},
            ],
            self.usage,
            extra_models=[{'model': 'Fable', 'remainingPercent': 9}],
            now=time.time(),
        )
        with patch.object(claude_statusline, 'trigger_background_sample', return_value=True) as bg:
            code, body = get_json('/api/claude-usage-limits')
        self.assertEqual(code, 200)
        self.assertFalse(body.get('sampling'))
        self.assertEqual(body['extraModels'][0]['model'], 'Fable')
        bg.assert_not_called()

        # Case 3: ?refresh=1 forces synchronous sample_now(DATA_DIR, force=True)
        refreshed_snap = {
            'windows': [{'windowDurationMins': 300, 'remainingPercent': 12, 'resetsAt': time.time() + 7200}],
            'sampledAt': time.time(),
            'extraModels': [{'model': 'Fable', 'remainingPercent': 9}],
        }
        with patch.object(claude_statusline, 'sample_now', return_value=refreshed_snap) as sample_mock:
            code, body = get_json('/api/claude-usage-limits?refresh=1')
        self.assertEqual(code, 200)
        self.assertEqual(body['windows'][0]['remainingPercent'], 12)
        sample_mock.assert_called_once_with(self.data, force=True)

        # Case 4: Native Claude Stop hook triggers background sample with min_age=30, CLI Stop hook does not
        native = '1a2b3c4d-0000-4000-8000-0000000000cc'
        def post_hook(payload):
            req = request.Request(
                f'http://127.0.0.1:{board.server_port}/internal/claude-hooks',
                data=json.dumps(payload).encode(),
                headers={'Host': '127.0.0.1', 'Content-Type': 'application/json', 'X-Board-Token': 'tok'},
                method='POST',
            )
            with request.urlopen(req, timeout=3) as resp:
                return resp.status

        with patch.object(claude_statusline, 'trigger_background_sample', return_value=False) as bg:
            self.assertEqual(post_hook({'hook_event_name': 'Stop', 'session_id': native, 'cwd': str(self.root)}), 200)
            bg.assert_called_once_with(self.data, min_age=30)

        with patch.object(claude_statusline, 'trigger_background_sample', return_value=False) as bg:
            self.assertEqual(
                post_hook({'hook_event_name': 'Stop', 'session_id': native, 'cwd': str(self.root), 'cliRunner': True}),
                200,
            )
            bg.assert_not_called()


if __name__ == '__main__':
    unittest.main()
