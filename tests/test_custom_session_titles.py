"""Tests for user-customizable session titles in Tatai (HTTP, persistence, SSE, host isolation, fallback, remote routes)."""
import http.client
import json
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import events as core_events
from tatai.remote import routes as remote_routes
from tatai.web import handler as web_handler
from tatai.web import routes as web_routes
from tatai.web.handlers import antigravity as antigravity_handlers
from tatai.web.handlers import claude as claude_handlers
from tatai.web.handlers import followups as followup_handlers
from tatai.web.handlers import sessions as session_handlers

SID_A = '01a13323-1f19-7ec2-af68-1fe2ce0cd811'
SID_B = '01a13323-1f19-7ec2-af68-1fe2ce0cd812'
SID_MISSING = '01a13323-1f19-7ec2-af68-1fe2ce0cd999'


class TataiCustomSessionTitleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        values = {
            'DATA_DIR': self.folder,
            'READ_MARKERS_FILE': self.folder / 'read-markers.json',
            'ARCHIVED_FILE': self.folder / 'archived-sessions.json',
            'FOLLOWUP_REQUESTS_FILE': self.folder / 'followup-requests.json',
            'CREATED_THREADS_FILE': self.folder / 'created-threads.json',
            'UPLOADS_DIR': self.folder / 'uploads',
        }
        for name, value in values.items():
            p = patch.object(paths, name, value)
            p.start()
            self.addCleanup(p.stop)
        for p in [
            patch.object(session_hosts, 'DATA_DIR', self.folder),
            patch.object(session_hosts, 'DB', self.folder / 'hosts.sqlite3'),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(session_hosts, 'owner', return_value={'provider': 'codex'}),
            patch.object(session_hosts, 'status', return_value={}),
            patch.object(core_board, 'observation_boundary', return_value=1),
            patch.object(web_routes, 'relay_health', return_value={'connected': False}),
            patch.object(web_routes, 'relay_connected', return_value=False),
            patch.object(web_routes, 'read_enabled', return_value=False),
            patch.object(followup_handlers, 'read_enabled', return_value=False),
            patch.object(claude_handlers, 'read_enabled', return_value=False),
            patch.object(antigravity_handlers, 'read_enabled', return_value=False),
        ]:
            p.start()
            self.addCleanup(p.stop)
        self.board = self._start_board()

    def _start_board(self):
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        port = board.server_address[1]
        p = patch.object(paths, 'PORT', port)
        p.start()
        self.addCleanup(p.stop)
        board.sessions[SID_A] = {
            'session_id': SID_A,
            'title': 'eat-原始自动标题',
            'project_name': 'eat',
            'status': 'completed',
            'updated_at': 20,
            'last_activity_at': 20,
            'observed_by_board': True,
            'app_unread': True,
        }
        board.sessions[SID_B] = {
            'session_id': SID_B,
            'title': '普通会话 B',
            'status': 'completed',
            'updated_at': 10,
            'last_activity_at': 10,
            'observed_by_board': True,
        }
        board.available_models = Mock(return_value=[])
        board.questions = Mock()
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
        return {s['session_id']: s for s in data['sessions']}

    def test_title_lifecycle_persistence_signature_sse_and_validation(self):
        by_id = self._sessions_by_id()
        self.assertEqual(by_id[SID_A]['title'], 'eat-原始自动标题')
        self.assertEqual(by_id[SID_A]['auto_title'], 'eat-原始自动标题')
        self.assertIsNone(by_id[SID_A]['custom_title'])

        sig_before = core_events.board_signature(self.board)
        seq_before = self.board.event_seq
        woke = threading.Event()

        def waiter():
            with self.board.events:
                if self.board.events.wait_for(lambda: self.board.event_seq > seq_before, timeout=2):
                    woke.set()

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.05)

        long_raw = '  新版\n\t看板   标题 ' + ('z' * 140)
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
        self.assertTrue(woke.is_set())
        self.assertGreater(self.board.event_seq, seq_before)
        self.assertNotEqual(core_events.board_signature(self.board), sig_before)

        titles_file = self.folder / 'custom-titles.json'
        self.assertTrue(titles_file.is_file())
        self.assertEqual(stat.S_IMODE(titles_file.stat().st_mode), 0o600)
        self.assertEqual(json.loads(titles_file.read_text(encoding='utf-8')), {SID_A: expected})

        # Underlying session dict retains auto title so host sync keeps updating underneath
        self.assertEqual(self.board.sessions[SID_A]['title'], 'eat-原始自动标题')
        self.board.sessions[SID_A]['title'] = '宿主同步的新标题'

        by_id = self._sessions_by_id()
        self.assertEqual(by_id[SID_A]['title'], expected)
        self.assertEqual(by_id[SID_A]['custom_title'], expected)
        self.assertEqual(by_id[SID_A]['auto_title'], '宿主同步的新标题')

        # Validation: 403 origin, 400 invalid types, 404 unknown session
        self.assertEqual(self.call(f'/api/sessions/{SID_A}/title', 'POST', {'title': 'ok'}, origin='http://evil.example')[0], 403)
        for bad in ({}, {'title': True}, {'title': 99}, {'title': ['x']}, {'title': {'k': 'v'}}):
            self.assertEqual(self.call(f'/api/sessions/{SID_A}/title', 'POST', bad)[0], 400, bad)
        self.assertEqual(self.call(f'/api/sessions/{SID_MISSING}/title', 'POST', {'title': 'x'})[0], 404)

        # Fresh Board reloads custom-titles.json on startup
        fresh = self._start_board()
        by_id = self._sessions_by_id()
        self.assertEqual(by_id[SID_A]['title'], expected)
        self.assertEqual(by_id[SID_A]['custom_title'], expected)
        self.assertEqual(by_id[SID_A]['auto_title'], 'eat-原始自动标题')

        # Clearing custom title restores auto_title and bumps signature + event_seq
        sig_fresh = core_events.board_signature(fresh)
        seq_fresh = fresh.event_seq
        status, res2 = self.call(f'/api/sessions/{SID_A}/title', 'POST', {'title': ''})
        self.assertEqual(status, 200)
        self.assertEqual(res2, {
            'ok': True,
            'title': 'eat-原始自动标题',
            'custom_title': None,
            'auto_title': 'eat-原始自动标题',
        })
        self.assertGreater(fresh.event_seq, seq_fresh)
        self.assertNotEqual(core_events.board_signature(fresh), sig_fresh)
        self.assertEqual(json.loads(titles_file.read_text(encoding='utf-8')), {})

    def test_symlink_target_is_refused(self):
        decoy = self.folder / 'decoy.txt'
        decoy.write_text('DO_NOT_OVERWRITE', encoding='utf-8')
        sym_dir = self.folder / 'sym_titles'
        sym_dir.mkdir(mode=0o700)
        (sym_dir / 'custom-titles.json').symlink_to(decoy)
        with patch.object(paths, 'DATA_DIR', sym_dir):
            self.assertEqual(session_handlers.load_custom_titles(self.board), {})
            with self.assertRaises(PermissionError):
                session_handlers.set_custom_session_title(self.board, SID_A, '禁止覆盖')
        self.assertEqual(decoy.read_text(encoding='utf-8'), 'DO_NOT_OVERWRITE')

    def test_read_fallback_preserves_unread_when_mark_read_false(self):
        self.assertTrue(self._sessions_by_id()[SID_A]['unread'])
        status, res = self.call(
            f'/api/sessions/{SID_A}/read',
            'POST',
            {'custom_title': '兼容老网关名称', 'mark_read': False},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res, {
            'ok': True,
            'title': '兼容老网关名称',
            'custom_title': '兼容老网关名称',
            'auto_title': 'eat-原始自动标题',
        })
        by_id = self._sessions_by_id()
        self.assertTrue(by_id[SID_A]['unread'])
        self.assertEqual(by_id[SID_A]['custom_title'], '兼容老网关名称')
        self.assertEqual(by_id[SID_A]['title'], '兼容老网关名称')

        # Normal read still works without touching custom_title
        status, read_res = self.call(f'/api/sessions/{SID_A}/read', 'POST', {})
        self.assertEqual(status, 200)
        self.assertEqual(read_res, {'ok': True})
        by_id = self._sessions_by_id()
        self.assertFalse(by_id[SID_A]['unread'])
        self.assertEqual(by_id[SID_A]['custom_title'], '兼容老网关名称')

    def test_remote_routes_whitelist_allows_title_endpoint(self):
        caps = dict(remote_routes.CAPABILITY_DEFAULTS)
        ok = remote_routes.check_request(
            'POST',
            f'/api/sessions/{SID_A}/title',
            [('content-type', 'application/json')],
            64,
            caps,
        )
        self.assertTrue(ok.allowed)
        too_big = remote_routes.check_request(
            'POST',
            f'/api/sessions/{SID_A}/title',
            [('content-type', 'application/json')],
            1025,
            caps,
        )
        self.assertEqual((too_big.allowed, too_big.status), (False, 413))
        bad_ct = remote_routes.check_request(
            'POST',
            f'/api/sessions/{SID_A}/title',
            [('content-type', 'text/plain')],
            16,
            caps,
        )
        self.assertEqual((bad_ct.allowed, bad_ct.status), (False, 415))


if __name__ == '__main__':
    unittest.main()
