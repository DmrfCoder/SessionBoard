"""Tests for user-customizable session titles in SessionBoard (HTTP, persistence, SSE, host isolation, fallback)."""
import http.client
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import server
import session_hosts

SID_A = '11111111-1111-4111-8111-111111111111'
SID_B = '22222222-2222-4222-8222-222222222222'
SID_MISSING = '99999999-9999-4999-8999-999999999999'
AGY_NATIVE = '33333333-3333-4333-8333-333333333333'


class CustomSessionTitlesTests(unittest.TestCase):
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
        if hasattr(server, 'CUSTOM_TITLES_FILE'):
            patches.append(patch.object(server, 'CUSTOM_TITLES_FILE', self.data / 'custom-titles.json'))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.board = self._start_board()

    def _start_board(self):
        board = server.Board(('127.0.0.1', 0), server.Handler)
        port = board.server_address[1]
        p_port = patch.object(server, 'PORT', port)
        p_port.start()
        self.addCleanup(p_port.stop)
        board.questions = Mock()
        board.questions.get.return_value = {'connected': True, 'pending': []}
        board.sessions[SID_A] = {
            'session_id': SID_A,
            'provider': 'codex',
            'title': 'eat-原始自动标题',
            'project_name': 'eat',
            'status': 'completed',
            'created_at': 100,
            'updated_at': 200,
            'last_activity_at': 200,
            'observed_by_board': True,
            'app_unread': True,
        }
        board.sessions[SID_B] = {
            'session_id': SID_B,
            'provider': 'claude',
            'title': '另一个会话',
            'status': 'completed',
            'created_at': 100,
            'updated_at': 150,
            'last_activity_at': 150,
            'observed_by_board': True,
        }
        thread = threading.Thread(target=board.serve_forever, daemon=True)
        thread.start()

        def stop():
            board.shutdown()
            board.server_close()
            thread.join(timeout=2)

        self.addCleanup(stop)
        self.port = port
        return board

    def call(self, path, method='GET', payload=None, origin=True):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        body = json.dumps(payload).encode('utf-8') if payload is not None else None
        headers = {}
        if origin is True:
            headers['Origin'] = f'http://127.0.0.1:{self.port}'
        elif isinstance(origin, str):
            headers['Origin'] = origin
        if body is not None:
            headers['Content-Type'] = 'application/json'
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode('utf-8')) if raw else None

    def _sessions_by_id(self):
        status, data = self.call('/api/sessions')
        self.assertEqual(status, 200)
        return {row['session_id']: row for row in data['sessions']}

    def test_set_normalize_persist_sse_and_reset_custom_title(self):
        # Initial /api/sessions exposes auto_title and custom_title=None
        by_id = self._sessions_by_id()
        self.assertEqual(by_id[SID_A]['title'], 'eat-原始自动标题')
        self.assertEqual(by_id[SID_A]['auto_title'], 'eat-原始自动标题')
        self.assertIsNone(by_id[SID_A]['custom_title'])

        sig_before = server.board_signature(self.board)
        seq_before = self.board.event_seq
        woke = threading.Event()

        def waiter():
            with self.board.events:
                if self.board.events.wait_for(lambda: self.board.event_seq > seq_before, timeout=2):
                    woke.set()

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.05)

        # Rename with whitespace, newlines, and >120 chars
        long_raw = '  我的\n\t自定义   标题  ' + ('x' * 150)
        expected = ' '.join(long_raw.split())[:120]
        status, res = self.call(f'/api/sessions/{SID_A}/title', 'POST', {'title': long_raw})
        t.join(timeout=2)

        self.assertEqual(status, 200)
        self.assertEqual(res, {
            'ok': True,
            'title': expected,
            'custom_title': expected,
            'auto_title': 'eat-原始自动标题',
        })
        self.assertTrue(woke.is_set(), 'set_custom_title must notify board.events immediately')
        self.assertGreater(self.board.event_seq, seq_before)
        sig_after = server.board_signature(self.board)
        self.assertNotEqual(sig_after, sig_before, 'board_signature must change on custom title')

        # File is persisted atomically with 0600 permissions
        titles_file = self.data / 'custom-titles.json'
        self.assertTrue(titles_file.is_file())
        self.assertEqual(stat.S_IMODE(titles_file.stat().st_mode), 0o600)
        self.assertEqual(json.loads(titles_file.read_text(encoding='utf-8')), {SID_A: expected})

        # Underlying board.sessions[SID_A]['title'] remains auto_title (zero clobber)
        self.assertEqual(self.board.sessions[SID_A]['title'], 'eat-原始自动标题')

        # GET /api/sessions returns effective title + custom_title + auto_title
        by_id = self._sessions_by_id()
        self.assertEqual(by_id[SID_A]['title'], expected)
        self.assertEqual(by_id[SID_A]['custom_title'], expected)
        self.assertEqual(by_id[SID_A]['auto_title'], 'eat-原始自动标题')
        self.assertEqual(by_id[SID_B]['title'], '另一个会话')
        self.assertIsNone(by_id[SID_B]['custom_title'])

        # Restart reloads persisted custom titles
        fresh = self._start_board()
        by_id = self._sessions_by_id()
        self.assertEqual(by_id[SID_A]['title'], expected)
        self.assertEqual(by_id[SID_A]['custom_title'], expected)
        self.assertEqual(by_id[SID_A]['auto_title'], 'eat-原始自动标题')

        # Reset via empty string clears custom_title and restores auto_title
        sig_fresh = server.board_signature(fresh)
        seq_fresh = fresh.event_seq
        status, res_reset = self.call(f'/api/sessions/{SID_A}/title', 'POST', {'title': '   \n  '})
        self.assertEqual(status, 200)
        self.assertEqual(res_reset, {
            'ok': True,
            'title': 'eat-原始自动标题',
            'custom_title': None,
            'auto_title': 'eat-原始自动标题',
        })
        self.assertGreater(fresh.event_seq, seq_fresh)
        self.assertNotEqual(server.board_signature(fresh), sig_fresh)
        self.assertEqual(json.loads(titles_file.read_text(encoding='utf-8')), {})

        # Reset via None also works
        self.assertEqual(self.call(f'/api/sessions/{SID_A}/title', 'POST', {'title': '临时名称'})[0], 200)
        status, res_null = self.call(f'/api/sessions/{SID_A}/title', 'POST', {'title': None})
        self.assertEqual(status, 200)
        self.assertIsNone(res_null['custom_title'])
        self.assertEqual(res_null['title'], 'eat-原始自动标题')

    def test_validation_origin_types_and_missing_session(self):
        # Bad origin -> 403
        self.assertEqual(
            self.call(f'/api/sessions/{SID_A}/title', 'POST', {'title': '新名'}, origin='http://evil.example')[0],
            403,
        )
        # Missing title key or non-str/non-None types -> 400
        for bad_payload in [
            {},
            {'title': True},
            {'title': False},
            {'title': 123},
            {'title': 3.14},
            {'title': ['a']},
            {'title': {'a': 1}},
        ]:
            status, _ = self.call(f'/api/sessions/{SID_A}/title', 'POST', bad_payload)
            self.assertEqual(status, 400, f'expected 400 for {bad_payload!r}')
        # Unknown session -> 404
        self.assertEqual(
            self.call(f'/api/sessions/{SID_MISSING}/title', 'POST', {'title': '不存在'})[0],
            404,
        )

    def test_symlink_target_is_refused(self):
        decoy = self.data / 'decoy.txt'
        decoy.write_text('KEEP_ME', encoding='utf-8')
        titles_file = self.data / 'custom-titles.json'
        titles_file.symlink_to(decoy)
        with self.assertRaises(PermissionError):
            self.board.set_custom_title(SID_A, '尝试覆盖')
        self.assertEqual(decoy.read_text(encoding='utf-8'), 'KEEP_ME')

    def test_host_sync_updates_auto_title_without_clobbering_custom_title(self):
        sid = session_hosts.register('antigravity', AGY_NATIVE, str(self.data))
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'native_session_id': AGY_NATIVE,
            'title': '初始 AGY 标题',
            'cwd': str(self.data),
            'project_name': self.data.name,
            'status': 'completed',
            'created_at': 900.0,
            'updated_at': 1000.0,
            'last_activity_at': 1000.0,
            'observed_by_board': True,
        }
        status, res = self.call(f'/api/sessions/{sid}/title', 'POST', {'title': '我的固定名称'})
        self.assertEqual(status, 200)
        self.assertEqual(res['custom_title'], '我的固定名称')

        # Simulate Antigravity host sync producing a new summary title
        discovered = [{
            'native_session_id': AGY_NATIVE,
            'cwd': str(self.data),
            'title': '同步后的新自动标题',
            'summary_title': '同步后的新自动标题',
            'created_at': 900.0,
            'updated_at': 1010.0,
            'running': False,
            'idle': True,
        }]
        with patch.object(server.antigravity_sessions, 'discover_sessions', return_value=(discovered, [])):
            server.sync_antigravity_sessions(self.board)

        by_id = self._sessions_by_id()
        self.assertEqual(by_id[sid]['title'], '我的固定名称')
        self.assertEqual(by_id[sid]['custom_title'], '我的固定名称')
        self.assertEqual(by_id[sid]['auto_title'], '同步后的新自动标题')

        # Clearing custom title now reveals the latest auto_title!
        status, cleared = self.call(f'/api/sessions/{sid}/title', 'POST', {'title': ''})
        self.assertEqual(status, 200)
        self.assertIsNone(cleared['custom_title'])
        self.assertEqual(cleared['title'], '同步后的新自动标题')
        self.assertEqual(cleared['auto_title'], '同步后的新自动标题')

    def test_read_endpoint_fallback_for_legacy_remote_gateway(self):
        # SID_A starts unread
        self.assertTrue(self._sessions_by_id()[SID_A]['unread'])

        # Rename via /read with mark_read=False must NOT mark the session read
        status, res = self.call(
            f'/api/sessions/{SID_A}/read',
            'POST',
            {'custom_title': '远程网关回退标题', 'mark_read': False},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res, {
            'ok': True,
            'title': '远程网关回退标题',
            'custom_title': '远程网关回退标题',
            'auto_title': 'eat-原始自动标题',
        })
        by_id = self._sessions_by_id()
        self.assertEqual(by_id[SID_A]['title'], '远程网关回退标题')
        self.assertEqual(by_id[SID_A]['custom_title'], '远程网关回退标题')
        self.assertTrue(by_id[SID_A]['unread'], 'mark_read=False must preserve unread state')
        self.assertNotIn(SID_A, self.board.read_markers)

        # Invalid custom_title via /read -> 400 and still unread
        status, _ = self.call(
            f'/api/sessions/{SID_A}/read',
            'POST',
            {'custom_title': 42, 'mark_read': False},
        )
        self.assertEqual(status, 400)
        self.assertTrue(self._sessions_by_id()[SID_A]['unread'])

        # Unknown session via /read fallback -> 404
        status, _ = self.call(
            f'/api/sessions/{SID_MISSING}/read',
            'POST',
            {'custom_title': '不存在', 'mark_read': False},
        )
        self.assertEqual(status, 404)

        # Normal /read with {} still marks read without touching custom_title
        status, read_res = self.call(f'/api/sessions/{SID_A}/read', 'POST', {})
        self.assertEqual(status, 200)
        self.assertEqual(read_res, {'ok': True})
        by_id = self._sessions_by_id()
        self.assertFalse(by_id[SID_A]['unread'])
        self.assertEqual(by_id[SID_A]['custom_title'], '远程网关回退标题')

        # Reset via /read fallback with empty string
        status, reset_res = self.call(
            f'/api/sessions/{SID_A}/read',
            'POST',
            {'custom_title': '', 'mark_read': False},
        )
        self.assertEqual(status, 200)
        self.assertEqual(reset_res, {
            'ok': True,
            'title': 'eat-原始自动标题',
            'custom_title': None,
            'auto_title': 'eat-原始自动标题',
        })


if __name__ == '__main__':
    unittest.main()
