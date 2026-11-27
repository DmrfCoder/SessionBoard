"""Regression tests for SessionBoard read/unread persistence, idle metadata flushes, and SSE sync."""
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import server
import session_hosts

CODEX_SID_A = '11111111-1111-4111-8111-111111111111'
CODEX_SID_B = '22222222-2222-4222-8222-222222222222'
AGY_NATIVE = '33333333-3333-4333-8333-333333333333'


class StopLoop(Exception):
    pass


def iso_ts(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace('+00:00', 'Z')


class UnreadStateBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.sessions_dir = self.data / 'codex-sessions'
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.global_state = self.data / 'global-state.json'
        self.global_state.write_text('{}', encoding='utf-8')
        patches = [
            patch.object(server, 'DATA_DIR', self.data),
            patch.object(server, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(server, 'ARCHIVED_FILE', self.data / 'archived-sessions.json'),
            patch.object(server, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(server, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(server, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(server, 'SESSIONS_DIR', self.sessions_dir),
            patch.object(server, 'GLOBAL_STATE', self.global_state),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'hosts.sqlite3'),
            patch.object(server, 'observation_boundary', return_value=1),
            patch.object(server, 'relay_health', return_value={'connected': False}),
            patch.object(server, 'relay_connected', return_value=False),
            patch.object(server, 'read_enabled', return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.board = server.Board(('127.0.0.1', 0), server.Handler)
        self.port = self.board.server_address[1]
        p_port = patch.object(server, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)
        self.board.questions = Mock()
        self.board.questions.get.return_value = {'connected': True, 'pending': []}
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_board)

    def _stop_board(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=2)

    def _get_sessions(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        conn.request('GET', '/api/sessions', headers={'Origin': f'http://127.0.0.1:{self.port}'})
        resp = conn.getresponse()
        body = json.loads(resp.read().decode('utf-8'))
        conn.close()
        self.assertEqual(resp.status, 200)
        return {row['session_id']: row for row in body['sessions']}

    def test_mark_read_clears_app_unread_uses_max_activity_persists_and_notifies_sse(self):
        self.board.sessions[CODEX_SID_A] = {
            'session_id': CODEX_SID_A,
            'provider': 'codex',
            'title': 'Synthetic timestamps',
            'status': 'completed',
            'created_at': 1,
            'updated_at': 15,
            'last_activity_at': 12,
            'observed_by_board': True,
            'app_unread': True,
        }
        seq_before = self.board.event_seq
        sig_before = server.board_signature(self.board)
        woke = threading.Event()

        def waiter():
            with self.board.events:
                if self.board.events.wait_for(lambda: self.board.event_seq > seq_before, timeout=2):
                    woke.set()

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.05)

        self.assertTrue(self.board.mark_read(CODEX_SID_A))
        t.join(timeout=2)

        self.assertEqual(self.board.read_markers[CODEX_SID_A], 15, 'seen_at must be max(last_activity_at, updated_at), not time.time()')
        self.assertFalse(self.board.sessions[CODEX_SID_A]['app_unread'], 'mark_read must clear app_unread')
        self.assertTrue(woke.is_set(), 'mark_read must notify board.events immediately for SSE clients')
        self.assertGreater(self.board.event_seq, seq_before)
        self.assertNotEqual(server.board_signature(self.board), sig_before, 'board_signature must reflect read state')

        # Observed sessions persisted with app_unread=False so restart keeps it read.
        persisted = json.loads((self.data / 'observed-sessions.json').read_text(encoding='utf-8'))
        self.assertFalse(persisted['sessions'][CODEX_SID_A]['app_unread'])
        self.assertFalse(self._get_sessions()[CODEX_SID_A]['unread'])

    def test_antigravity_post_stop_mtime_bump_does_not_resurrect_unread_until_real_new_turn(self):
        sid = session_hosts.register('antigravity', AGY_NATIVE, str(self.data))
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'native_session_id': AGY_NATIVE,
            'title': 'AGY Session',
            'cwd': str(self.data),
            'project_name': self.data.name,
            'status': 'completed',
            'created_at': 900.0,
            'updated_at': 1000.0,
            'last_activity_at': 1000.0,
            'observed_by_board': True,
            'app_unread': True,
        }
        self.assertTrue(self._get_sessions()[sid]['unread'])
        self.assertTrue(self.board.mark_read(sid))
        self.assertFalse(self._get_sessions()[sid]['unread'])

        # Simulate post-Stop summary/transcript flush bumping updated_at from 1000 -> 1006 while idle.
        discovered = [{
            'native_session_id': AGY_NATIVE,
            'cwd': str(self.data),
            'title': 'AGY Session',
            'summary_title': 'AGY Session Summary',
            'created_at': 900.0,
            'updated_at': 1006.0,
            'running': False,
            'idle': True,
        }]
        with patch.object(server.antigravity_sessions, 'discover_sessions', return_value=(discovered, [])):
            server.sync_antigravity_sessions(self.board)

        self.assertEqual(self.board.sessions[sid]['last_activity_at'], 1006.0)
        self.assertFalse(self._get_sessions()[sid]['unread'], 'post-Stop mtime bump must not resurrect unread')

        # Simulate restart from persisted files: still read.
        restarted = server.Board(('127.0.0.1', 0), server.Handler)
        self.addCleanup(restarted.server_close)
        self.assertFalse(restarted.sessions[sid]['app_unread'])

        # Simulate a real new turn running -> idle completion: must become unread again.
        self.board.sessions[sid].update(status='running', updated_at=1010.0, last_activity_at=1010.0, app_unread=False)
        discovered_next = [{
            'native_session_id': AGY_NATIVE,
            'cwd': str(self.data),
            'title': 'AGY Session',
            'created_at': 900.0,
            'updated_at': 1020.0,
            'running': False,
            'idle': True,
        }]
        with patch.object(server.antigravity_sessions, 'discover_sessions', return_value=(discovered_next, [])), \
                patch.object(server.time, 'time', return_value=1030.0):
            server.sync_antigravity_sessions(self.board)
        self.assertTrue(self._get_sessions()[sid]['unread'], 'real new completed turn must become unread again')

    def test_codex_watch_rollouts_idle_flush_keeps_read_while_new_turn_marks_unread(self):
        self.board.sessions[CODEX_SID_A] = {
            'session_id': CODEX_SID_A,
            'provider': 'codex',
            'title': 'Codex Task',
            'status': 'completed',
            'created_at': 900.0,
            'updated_at': 1000.0,
            'last_activity_at': 1000.0,
            'observed_by_board': True,
            'app_unread': True,
        }
        self.assertTrue(self.board.mark_read(CODEX_SID_A))
        # Simulate Codex Desktop App still keeping sid in unread_ids.
        self.board.sessions[CODEX_SID_A]['app_unread'] = True

        rollout = self.sessions_dir / f'rollout-2026-01-01T00-00-00-{CODEX_SID_A}.jsonl'
        # Trailing token_count flushed after turn completion (no turn event).
        trailing_line = json.dumps({
            'timestamp': iso_ts(1005.0),
            'type': 'event_msg',
            'payload': {'type': 'token_count', 'info': {'total_token_usage': {'total_tokens': 500}}},
        }) + '\n'
        rollout.write_text(trailing_line, encoding='utf-8')

        with patch.object(server.time, 'sleep', side_effect=StopLoop):
            with self.assertRaises(StopLoop):
                server.watch_rollouts(self.board)

        self.assertEqual(self.board.sessions[CODEX_SID_A]['last_activity_at'], 1005.0)
        self.assertEqual(self.board.read_markers[CODEX_SID_A], 1005.0,
                         'trailing non-turn rollout line must advance read_markers alongside last_activity_at')
        self.assertEqual(json.loads((self.data / 'read-markers.json').read_text(encoding='utf-8'))[CODEX_SID_A], 1005.0)
        self.assertFalse(self._get_sessions()[CODEX_SID_A]['unread'])

        # Now append a real new turn (task_started + task_complete) and re-run watch_rollouts.
        new_turn_lines = (
            json.dumps({
                'timestamp': iso_ts(1010.0),
                'type': 'event_msg',
                'payload': {'type': 'task_started', 'turn_id': 'turn-2'},
            }) + '\n'
            + json.dumps({
                'timestamp': iso_ts(1020.0),
                'type': 'event_msg',
                'payload': {'type': 'task_complete', 'turn_id': 'turn-2'},
            }) + '\n'
        )
        rollout.write_text(trailing_line + new_turn_lines, encoding='utf-8')
        with patch.object(server.time, 'sleep', side_effect=StopLoop):
            with self.assertRaises(StopLoop):
                server.watch_rollouts(self.board)

        self.assertEqual(self.board.sessions[CODEX_SID_A]['last_activity_at'], 1020.0)
        self.assertEqual(self.board.read_markers[CODEX_SID_A], 1005.0,
                         'a real new turn must NOT advance read_markers')
        self.assertTrue(self._get_sessions()[CODEX_SID_A]['unread'])

    def test_codex_refresh_display_metadata_idle_updated_at_does_not_resurrect_read_session(self):
        self.global_state.write_text(json.dumps({
            'electron-thread-read-state-v1': {
                'legacyMigration': {'identityKey': 'u1'},
                'unreadByIdentity': {'u1': {'local:default': [CODEX_SID_A, CODEX_SID_B]}},
            }
        }), encoding='utf-8')
        now = time.time()
        self.board.sessions[CODEX_SID_A] = {
            'session_id': CODEX_SID_A,
            'provider': 'codex',
            'title': 'Already Read',
            'status': 'completed',
            'created_at': now,
            'updated_at': 1000.0,
            'last_activity_at': 1000.0,
            'observed_by_board': True,
            'app_unread': True,
        }
        self.board.sessions[CODEX_SID_B] = {
            'session_id': CODEX_SID_B,
            'provider': 'codex',
            'title': 'Still Unread',
            'status': 'completed',
            'created_at': now,
            'updated_at': 1000.0,
            'last_activity_at': 1000.0,
            'observed_by_board': True,
            'app_unread': True,
        }
        self.assertTrue(self.board.mark_read(CODEX_SID_A))
        self.board.read_markers[CODEX_SID_B] = 500.0

        def fake_query_small_drift(calls):
            return [
                {'thread': {'name': 'Updated Title', 'cwd': str(self.data), 'updatedAt': 1002.0}}
                for _ in calls
            ]

        with patch.object(server, 'query_app_server', side_effect=fake_query_small_drift), \
                patch.object(server.time, 'sleep', side_effect=StopLoop):
            with self.assertRaises(StopLoop):
                server.refresh_display_metadata(self.board)

        sessions = self._get_sessions()
        self.assertEqual(self.board.sessions[CODEX_SID_A]['last_activity_at'], 1002.0)
        self.assertEqual(self.board.read_markers[CODEX_SID_A], 1002.0)
        self.assertEqual(json.loads((self.data / 'read-markers.json').read_text(encoding='utf-8'))[CODEX_SID_A], 1002.0)
        self.assertFalse(sessions[CODEX_SID_A]['unread'],
                         'small idle thread.updatedAt drift (+2s) must advance read_markers and stay read')
        self.assertEqual(self.board.read_markers[CODEX_SID_B], 500.0)
        self.assertTrue(sessions[CODEX_SID_B]['unread'],
                        'an unread Codex session must remain unread')

        # A much later Codex Desktop App turn (+60s, while still in unread_ids) must NOT be swallowed.
        def fake_query_later_turn(calls):
            return [
                {'thread': {'name': 'Updated Title', 'cwd': str(self.data), 'updatedAt': 1062.0}}
                for _ in calls
            ]

        with patch.object(server, 'query_app_server', side_effect=fake_query_later_turn), \
                patch.object(server.time, 'sleep', side_effect=StopLoop):
            with self.assertRaises(StopLoop):
                server.refresh_display_metadata(self.board)

        sessions = self._get_sessions()
        self.assertEqual(self.board.sessions[CODEX_SID_A]['last_activity_at'], 1062.0)
        self.assertEqual(self.board.read_markers[CODEX_SID_A], 1002.0,
                         'large thread.updatedAt jump (+60s) must NOT advance read_markers')
        self.assertEqual(json.loads((self.data / 'read-markers.json').read_text(encoding='utf-8'))[CODEX_SID_A], 1002.0)
        self.assertTrue(sessions[CODEX_SID_A]['unread'],
                        'large thread.updatedAt jump (+60s) with session_id in unread_ids must mark the session unread')

    def test_set_archived_updates_board_signature_and_notifies_sse(self):
        self.board.sessions[CODEX_SID_A] = {
            'session_id': CODEX_SID_A,
            'provider': 'codex',
            'title': 'Archive Test',
            'status': 'completed',
            'created_at': 100.0,
            'updated_at': 100.0,
            'last_activity_at': 100.0,
            'observed_by_board': True,
            'app_unread': False,
        }
        sig0 = server.board_signature(self.board)
        seq0 = self.board.event_seq
        woke = threading.Event()

        def waiter():
            with self.board.events:
                if self.board.events.wait_for(lambda: self.board.event_seq > seq0, timeout=2):
                    woke.set()

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.05)

        self.assertTrue(self.board.set_archived(CODEX_SID_A, True))
        t.join(timeout=2)
        sig1 = server.board_signature(self.board)
        seq1 = self.board.event_seq
        self.assertTrue(woke.is_set(), 'set_archived(True) must notify board.events immediately')
        self.assertGreater(seq1, seq0)
        self.assertNotEqual(sig1, sig0, 'board_signature must change on archive')

        self.assertTrue(self.board.set_archived(CODEX_SID_A, False))
        sig2 = server.board_signature(self.board)
        self.assertGreater(self.board.event_seq, seq1)
        self.assertNotEqual(sig2, sig1, 'board_signature must change on unarchive')


if __name__ == '__main__':
    unittest.main()
