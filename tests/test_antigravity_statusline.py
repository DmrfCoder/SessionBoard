"""Unit tests for Antigravity CLI statusLine quota recording, settings management, and PTY sampling."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import antigravity_statusline as agy_sl

SAMPLE_STATUS = {
    'product': 'antigravity',
    'plan_tier': 'Pro',
    'quota': {
        'gemini-5h': {
            'remaining_fraction': 0.82,
            'reset_in_seconds': 7200,
        },
        'gemini-weekly': {
            'remaining_fraction': 0.9378,
            'reset_time': '2026-11-26T07:50:32Z',
            'reset_in_seconds': 560580,
        },
        'claude-weekly': {
            'remaining_fraction': 0.50,
            'reset_in_seconds': 500000,
        },
        'disabled-bucket': {
            'remaining_fraction': 0.10,
            'disabled': True,
        },
    },
}


class AntigravityStatuslineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.data = self.root / 'data'
        self.data.mkdir()
        self.usage = self.data / 'antigravity-plan-usage.json'
        with agy_sl._probe_lock:
            agy_sl._probe_state.update(last_at=0.0, running=False, auth_required=False, cli_missing=False)

    def test_windows_and_record_extract_5h_and_7d_gemini_quotas(self):
        self.assertTrue(agy_sl.record(SAMPLE_STATUS, self.usage, now=1000.0))
        saved = agy_sl.read_plan_usage(self.usage)
        self.assertEqual(saved['planTier'], 'Pro')
        self.assertEqual(saved['sampledAt'], 1000.0)
        self.assertEqual([w['windowDurationMins'] for w in saved['windows']], [300, 10080])
        self.assertAlmostEqual(saved['windows'][0]['remainingPercent'], 82.0)
        self.assertAlmostEqual(saved['windows'][0]['resetsAt'], 8200.0)
        self.assertAlmostEqual(saved['windows'][1]['remainingPercent'], 93.78)

        # Throttled within REFRESH_SECONDS when unchanged
        self.assertFalse(agy_sl.record(SAMPLE_STATUS, self.usage, now=1010.0))
        self.assertTrue(agy_sl.record(SAMPLE_STATUS, self.usage, now=1100.0))
        self.assertFalse(agy_sl.record({}, self.usage, now=1200.0))

    def test_install_and_remove_user_status_line_preserves_foreign_config(self):
        res = agy_sl.install_user_status_line(self.data, home=self.home)
        self.assertTrue(res['installed'])
        self.assertFalse(res['already'])
        settings_file = self.home / '.gemini/antigravity-cli/settings.json'
        cfg = json.loads(settings_file.read_text(encoding='utf-8'))
        self.assertTrue(cfg['statusLine']['stack_with_default'])
        self.assertEqual(cfg['statusLine']['padding'], 0)
        self.assertTrue((self.data / agy_sl.INSTALLED_SCRIPT).is_file())
        self.assertFalse(agy_sl.has_custom_status_line(self.data, home=self.home))

        # Idempotent re-install
        self.assertTrue(agy_sl.install_user_status_line(self.data, home=self.home)['already'])
        self.assertTrue(agy_sl.remove_user_status_line(self.data, home=self.home)['removed'])
        self.assertNotIn('statusLine', json.loads(settings_file.read_text(encoding='utf-8')))

        # Foreign user statusLine is never overwritten or removed
        settings_file.write_text(json.dumps({'statusLine': {'type': 'command', 'command': '~/my-bar.sh'}}), encoding='utf-8')
        self.assertTrue(agy_sl.has_custom_status_line(self.data, home=self.home))
        self.assertFalse(agy_sl.install_user_status_line(self.data, home=self.home)['installed'])
        self.assertFalse(agy_sl.remove_user_status_line(self.data, home=self.home)['removed'])

    def test_pty_sampler_detects_unauthenticated_and_captures_authenticated_quota(self):
        unauth_cli = self.root / 'fake-agy-unauth'
        unauth_cli.write_text('#!/bin/sh\nprintf "Welcome to the Antigravity CLI.\\nYou are currently not signed in.\\n"\nsleep 2\n', encoding='utf-8')
        unauth_cli.chmod(stat.S_IRWXU)
        snap1 = agy_sl.sample_now(self.data, cli=str(unauth_cli), home=self.home, timeout=3.0, force=True)
        self.assertEqual(snap1['windows'], [])
        self.assertTrue(snap1.get('authRequired'))

        # Reset cooldown and simulate signed-in agy executing --settings statusLine command
        with agy_sl._probe_lock:
            agy_sl._probe_state['last_at'] = 0.0
        auth_cli = self.root / 'fake-agy-auth'
        auth_cli.write_text(
            '#!/usr/bin/env python3\n'
            'import json, subprocess, sys\n'
            'idx = sys.argv.index("--settings")\n'
            'cmd = json.loads(sys.argv[idx + 1])["statusLine"]["command"]\n'
            'payload = ' + repr(json.dumps(SAMPLE_STATUS)) + '\n'
            'subprocess.run(cmd, shell=True, input=payload.encode(), check=True)\n',
            encoding='utf-8',
        )
        auth_cli.chmod(stat.S_IRWXU)
        snap2 = agy_sl.sample_now(self.data, cli=str(auth_cli), home=self.home, timeout=4.0, force=True)
        self.assertFalse(snap2.get('authRequired'))
        self.assertEqual(len(snap2['windows']), 2)
        self.assertAlmostEqual(snap2['windows'][0]['remainingPercent'], 82.0)
        self.assertAlmostEqual(snap2['windows'][1]['remainingPercent'], 93.78)


if __name__ == '__main__':
    unittest.main()
