"""An idle Claude App session with a queued board follow-up is reopened through the App's own link."""
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import claude_app_wake as wake
import claude_followups as cf
import server
from tatai.hosts.claude import state as claude_state
from tatai.hosts.claude import legacy as claude_legacy
from tatai import paths
import session_hosts as hosts

LOCAL_ID = 'local_d3014aa7-5502-47aa-8222-c0b02151f286'


class DueTests(unittest.TestCase):
    def task(self, **values):
        return {'provider': 'claude', 'desktop_local_id': LOCAL_ID, 'status': 'completed', **values}

    def request(self, created_at=100.0):
        return {'state': 'queued', 'created_at': created_at}

    def test_idle_app_session_without_receiver_is_due_after_grace(self):
        self.assertFalse(wake.due(self.task(), self.request(), receiver=False, now=101))
        self.assertTrue(wake.due(self.task(), self.request(), receiver=False, now=100 + wake.GRACE))

    def test_live_receiver_running_turn_or_terminal_session_is_left_alone(self):
        now = 200
        self.assertFalse(wake.due(self.task(), self.request(), receiver=True, now=now))
        self.assertFalse(wake.due(self.task(status='running'), self.request(), receiver=False, now=now))
        self.assertFalse(wake.due(self.task(desktop_local_id=None), self.request(), receiver=False, now=now),
                         'a terminal Claude Code session has no App link')
        self.assertFalse(wake.due(self.task(archived=True), self.request(), receiver=False, now=now))
        self.assertFalse(wake.due({**self.task(), 'provider': 'codex'}, self.request(), receiver=False, now=now))

    def test_attempts_are_spaced_and_capped(self):
        now = 1000
        self.assertFalse(wake.due(self.task(), self.request(), receiver=False, now=now,
                                  attempt={'count': 1, 'at': now - 10}))
        self.assertTrue(wake.due(self.task(), self.request(), receiver=False, now=now,
                                 attempt={'count': 1, 'at': now - wake.RETRY_AFTER}))
        self.assertFalse(wake.due(self.task(), self.request(), receiver=False, now=now,
                                  attempt={'count': wake.MAX_ATTEMPTS, 'at': 0}))

    def test_link_accepts_only_app_local_ids(self):
        self.assertEqual(wake.app_link(LOCAL_ID), 'claude://code/continue?session=' + LOCAL_ID)
        for bad in [None, '', 'last', '2df9c479-ed5a-402d-a91d-677c4cf44558', 'local_x&prompt=hi']:
            self.assertIsNone(wake.app_link(bad))

    def test_open_runs_the_app_link_in_background(self):
        calls = []
        ok = wake.open_session(LOCAL_ID, run=lambda args, **kw: calls.append(args) or SimpleNamespace(returncode=0))
        self.assertTrue(ok)
        self.assertEqual(calls, [['/usr/bin/open', '-g', 'claude://code/continue?session=' + LOCAL_ID]])
        self.assertFalse(wake.open_session('bad', run=lambda *a, **k: self.fail('must not run')))


class BoardWakeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for target, name, value in [(hosts, 'DATA_DIR', root), (hosts, 'DB', root / 'hosts.sqlite3'),
                                    (paths, 'DATA_DIR', root)]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(wake, 'available', return_value=True)
        p.start()
        self.addCleanup(p.stop)
        self.board = SimpleNamespace(lock=threading.RLock(), excluded_sessions=set(), sessions={})
        self.sid = hosts.canonical('claude', '2df9c479-ed5a-402d-a91d-677c4cf44558')
        self.board.sessions[self.sid] = {'session_id': self.sid, 'provider': 'claude', 'status': 'completed',
                                         'desktop_local_id': LOCAL_ID}
        self.opened = []

    def opener(self, local_id):
        self.opened.append(local_id)
        return True

    def test_queued_request_reopens_the_session_once_then_retries_later(self):
        cf.enqueue(self.sid, 'req_wake_0001', '确认，准备上线')
        created = cf.open_request(self.sid)['created_at']
        self.assertEqual(claude_legacy.wake_claude_app_sessions(self.board, now=created + 1, opener=self.opener), [])
        self.assertEqual(claude_legacy.wake_claude_app_sessions(self.board, now=created + 5, opener=self.opener), [self.sid])
        self.assertEqual(claude_legacy.wake_claude_app_sessions(self.board, now=created + 7, opener=self.opener), [])
        later = created + 5 + wake.RETRY_AFTER
        self.assertEqual(claude_legacy.wake_claude_app_sessions(self.board, now=later, opener=self.opener), [self.sid])
        self.assertEqual(claude_legacy.wake_claude_app_sessions(self.board, now=later + wake.RETRY_AFTER, opener=self.opener), [])
        self.assertEqual(self.opened, [LOCAL_ID, LOCAL_ID])

    def test_live_receiver_means_no_wake(self):
        cf.enqueue(self.sid, 'req_wake_0002', 'hi')
        claude_state.claude_waits(self.board).open(self.sid, 'rewake', 60)
        created = cf.open_request(self.sid)['created_at']
        self.assertEqual(claude_legacy.wake_claude_app_sessions(self.board, now=created + 10, opener=self.opener), [])
        self.assertEqual(self.opened, [])

    def test_delivered_request_forgets_its_attempts(self):
        cf.enqueue(self.sid, 'req_wake_0003', 'hi')
        created = cf.open_request(self.sid)['created_at']
        claude_legacy.wake_claude_app_sessions(self.board, now=created + 5, opener=self.opener)
        self.assertIn('req_wake_0003', claude_legacy.claude_app_wakes(self.board))
        cf.claim(self.sid)
        claude_legacy.wake_claude_app_sessions(self.board, now=created + 6, opener=self.opener)
        self.assertEqual(claude_legacy.claude_app_wakes(self.board), {})


if __name__ == '__main__':
    unittest.main()
