"""Regression coverage for session list caching and permission partitioning."""
from contextlib import ExitStack
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_questions
import cli_continuations
import session_hosts
from app_server_bridge import AppServerBridge
from tatai import paths, storage
from tatai.core import teams
from tatai.storage.stores import WorktreeStore
from tatai.web import routes
from tatai.web.auth import Principal
from tatai.web.handler import BaseHandler


SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a1'


class SessionListCacheTest(unittest.TestCase):
    def setUp(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stack = self.enterContext(ExitStack())
        self.stack.enter_context(patch.object(paths, 'DATA_DIR', data))
        self.stack.enter_context(patch.object(session_hosts, 'DB', data / 'session-hosts.sqlite3'))
        self.session = {
            'session_id': SID, 'provider': 'codex', 'status': 'completed',
            'created_by_board': True, 'title': 'Session', 'updated_at': 1, 'cwd': str(data),
            'last_message': 'payload' * 250,
        }
        self.server = SimpleNamespace(
            sessions={SID: self.session}, booted_at=1, lock=threading.Lock(),
            worktree_store=WorktreeStore(data), followups={}, pinned_sessions={},
            claude_stop_requests={}, antigravity_stop_requests={}, questions=app_questions.QuestionService(),
            rollout_paths={},
        )
        self.relay = self.stack.enter_context(patch.object(routes, 'relay_connected', return_value=False))
        self.trae = self.stack.enter_context(patch.object(session_hosts, 'status', return_value={}))
        self.claude = self.stack.enter_context(patch.object(routes, 'claude_status', return_value={}))
        self.antigravity = self.stack.enter_context(patch.object(routes, 'antigravity_status', return_value={}))
        self.bridge_ready = self.stack.enter_context(
            patch.object(routes, 'antigravity_mid_turn_bridge_ready', return_value=False),
        )
        self.installed = self.stack.enter_context(
            patch.object(routes, '_installed_hosts_map', return_value={'codex': False, 'claude': False}),
        )
        self.roots = self.stack.enter_context(patch.object(routes, 'codex_project_roots', return_value={}))
        self.prefs = self.stack.enter_context(
            patch.object(routes, 'load_ui_preferences', side_effect=lambda server, include_known_computers: (
                {'computer_order': self.order, **({'known_computers': ['private']} if include_known_computers else {})}
            )),
        )
        self.order = []
        self.rows = self.stack.enter_context(patch.object(routes, '_session_summary_rows', wraps=routes._session_summary_rows))
        self.encode = self.stack.enter_context(patch.object(routes, '_encode_sessions', wraps=routes._encode_sessions))

    def request(self, *, tag=None, encoding=None, detail='', kind='browser', authenticated=True, local=True):
        handler = object.__new__(BaseHandler)
        handler.server = self.server
        handler.headers = {}
        if tag:
            handler.headers['If-None-Match'] = tag
        if encoding:
            handler.headers['Accept-Encoding'] = encoding
        handler.current_principal = lambda: Principal(kind, local, 'test', authenticated=authenticated)
        handler.from_local_browser = lambda: local
        handler.send_bytes = Mock()
        handler._send_not_modified = Mock()
        routes.get_sessions(handler, '/api/sessions' + detail, None)
        if handler._send_not_modified.called:
            etag, cache, headers = handler._send_not_modified.call_args.args
            return 304, dict(headers, ETag=etag, **{'Cache-Control': cache}), b''
        status, body, content_type = handler.send_bytes.call_args.args
        self.assertEqual(content_type, 'application/json; charset=utf-8')
        return status, handler.send_bytes.call_args.kwargs['extra_headers'], body

    def test_304_and_200_reuse_response_encoding_and_gzip(self):
        status, headers, raw = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(headers['Vary'], 'Accept-Encoding')
        tag = headers['ETag']
        with patch.object(routes.gzip, 'compress', wraps=gzip.compress) as compress:
            with patch('json.dumps', side_effect=AssertionError('304 serialized JSON')) as dumps:
                for _ in range(2):
                    self.assertEqual(self.request(tag='W/' + tag, encoding='gzip'),
                                     (304, {'Vary': 'Accept-Encoding', 'ETag': tag, 'Cache-Control': 'no-store'}, b''))
                dumps.assert_not_called()
            compress.assert_not_called()
            self.assertIs(self.request(encoding='gzip;q=0')[2], raw)
            status, headers, compressed = self.request(encoding='gzip')
            self.assertEqual((status, headers['ETag'], headers['Content-Encoding']), (200, tag, 'gzip'))
            self.assertEqual(gzip.decompress(compressed), raw)
            self.assertIs(self.request(encoding='gzip')[2], compressed)
            compress.assert_called_once_with(raw, compresslevel=1, mtime=0)
        self.rows.assert_called_once()
        self.encode.assert_called_once()

    def test_delta_miss_defers_full_encoding_until_full_request(self):
        _, _, initial = self.request()
        rev = json.loads(initial)['sessions_rev']
        self.session['title'] = 'Changed 会话'
        self.session['updated_at'] += 1
        status, _, delta = self.request(detail='?since_rev=' + rev)
        self.assertEqual(status, 200)
        delta = json.loads(delta)
        self.assertTrue(delta['delta'])
        self.assertEqual(delta['base_rev'], rev)
        self.assertEqual([row['title'] for row in delta['upserted']], ['Changed 会话'])
        self.assertEqual(self.encode.call_count, 2)
        entry = next(iter(self.server._sessions_cache.values()))
        self.assertIsNone(entry.encoded)
        self.assertEqual(entry.etag, '')
        status, headers, full = self.request()
        self.assertEqual(status, 200)
        self.assertIs(full, entry.encoded)
        self.assertEqual(full, json.dumps(json.loads(full), ensure_ascii=False).encode('utf-8'))
        tag = '"' + sha256(full).hexdigest()[:24] + '"'
        self.assertEqual(headers['ETag'], tag)
        self.assertEqual(self.request(tag=tag)[0], 304)
        self.assertEqual(self.encode.call_count, 2)

    def enable_cold_rows(self):
        self.server.session_row_revisions = lambda: {sid: 1 for sid in self.server.sessions}
        self.stack.enter_context(patch.object(routes, 'cached_host_stamp_probe', return_value=lambda *a, **kw: 'stable'))

    def test_rebuilt_response_reuses_cold_row_digest(self):
        self.enable_cold_rows()
        self.request()
        row = next(iter(self.server._session_row_caches.values())).rows[SID]
        self.assertEqual(row.digest, sha256(row.encoded).digest()[:16])
        self.order = ['changed']
        with patch.object(routes, 'sha256', wraps=sha256) as digest:
            self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.rows.call_count, 2)
        self.assertIs(next(iter(self.server._session_row_caches.values())).rows[SID], row)
        self.assertFalse(any(call.args == (row.encoded,) for call in digest.call_args_list))

    def test_expired_question_preserves_cold_rows_without_caching_response(self):
        self.enable_cold_rows()
        question_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a2'
        self.server.sessions[question_sid] = dict(self.session, session_id=question_sid)
        question = {'id': 'old', 'kind': 'blocking', 'turn_id': 'turn', 'questions': []}
        self.server.questions.cache[question_sid] = (time.monotonic() - 3, {'pending': [question]})
        with patch.object(self.server.questions, 'get', return_value={'connected': True, 'pending': []}) as get:
            self.request()
            row_cache = next(iter(self.server._session_row_caches.values()))
            self.assertEqual(set(row_cache.rows), {SID})
            self.assertFalse(self.server._sessions_cache)
            self.request()
        self.assertEqual(self.rows.call_count, 2)
        self.assertEqual(sum(call.args == (question_sid,) for call in get.call_args_list), 2)
        self.assertFalse(self.server._sessions_cache)
        self.assertIs(next(iter(self.server._session_row_caches.values())).rows[SID], row_cache.rows[SID])

    def test_single_direct_probe_and_signature_per_request(self):
        with patch.object(routes, 'board_signature', wraps=routes.board_signature) as signature:
            _, headers, _ = self.request()
            signature.assert_called_once_with(self.server)
            self.bridge_ready.assert_called_once_with(self.server, probe_direct=True)
            signature.reset_mock()
            self.bridge_ready.reset_mock()
            self.assertEqual(self.request(tag=headers['ETag'])[0], 304)
            signature.assert_called_once_with(self.server)
            self.bridge_ready.assert_called_once_with(self.server, probe_direct=True)

    def test_custom_send_json_is_used_on_miss_and_hit(self):
        handler = object.__new__(BaseHandler)
        handler.server = self.server
        handler.headers = {}
        handler.current_principal = lambda: Principal('browser', True, 'test')
        handler.from_local_browser = lambda: True
        handler.send_json = Mock()
        handler.send_bytes = Mock(side_effect=AssertionError('bypassed send_json'))

        routes.get_sessions(handler, '/api/sessions', None)
        status, first = handler.send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(first['sessions'][0]['session_id'], SID)
        self.request()
        self.rows.reset_mock()
        routes.get_sessions(handler, '/api/sessions', None)
        self.rows.assert_not_called()
        self.assertEqual(handler.send_json.call_args.args, (200, first))

    def test_views_and_principals_do_not_share_entries(self):
        status, headers, raw = self.request()
        self.assertEqual(status, 200)
        self.assertIn('known_computers', json.loads(raw)['ui_preferences'])
        for fields in (
            {'detail': '?detail=full'}, {'kind': 'local_tool'},
            {'kind': 'remote_device', 'local': False}, {'authenticated': False},
        ):
            with self.subTest(fields=fields):
                before = self.rows.call_count
                _, view_headers, body = self.request(**fields)
                self.assertEqual(self.rows.call_count, before + 1)
                if not fields.get('authenticated', True):
                    self.assertNotIn('known_computers', json.loads(body)['ui_preferences'])
                    self.assertEqual(self.request(tag=headers['ETag'], **fields)[0], 200)
                self.assertEqual(self.request(tag=view_headers['ETag'], **fields)[0], 304)
                self.assertEqual(self.rows.call_count, before + 1)

        for i in range(20):
            self.request(kind=f'test-{i}')
        self.assertLessEqual(len(self.server._sessions_cache), 16)

    def test_list_state_invalidates_on_each_change(self):
        _, headers, _ = self.request()
        for change in (
            lambda: self.session.update(title='New title', model='new model'),
            lambda: self.server.pinned_sessions.update({SID: 10}),
            lambda: storage.update_session_prefs(
                self.server.worktree_store.data_dir, 'worktree', SID, lambda row: {'main_readonly': True},
            ),
            lambda: self.relay.configure_mock(return_value=True),
            lambda: self.trae.configure_mock(return_value={'sessions': 1}),
            lambda: self.claude.configure_mock(return_value={'sessions': 1}),
            lambda: self.antigravity.configure_mock(return_value={'sessions': 1}),
            lambda: self.order.append('other'),
            lambda: self.roots.return_value.update({self.session['cwd']: 'renamed'}),
            lambda: self.installed.return_value.update(claude=True),
            lambda: self.server.worktree_store.set_settings({'auto_merge_on_complete': False}),
            lambda: setattr(self.server, 'booted_at', 2),
        ):
            with self.subTest(change=change.__code__.co_firstlineno):
                before = self.rows.call_count
                change()
                _, headers, _ = self.request(tag=headers['ETag'])
                self.assertEqual(self.rows.call_count, before + 1)
        before = self.rows.call_count
        self.bridge_ready.return_value = True
        self.request()
        self.assertEqual(self.rows.call_count, before + 1)

    def test_stop_stall_transition_invalidates_without_a_state_write(self):
        self.session.update(provider='claude', model='claude-sonnet', effort='high')
        self.server.claude_stop_requests[SID] = 100
        with patch.object(time, 'time', return_value=107.9):
            _, headers, body = self.request()
        self.assertIs(json.loads(body)['sessions'][0]['stop_stalled'], False)
        with patch.object(time, 'time', return_value=108):
            status, _, body = self.request(tag=headers['ETag'])
        self.assertEqual(status, 200)
        self.assertIs(json.loads(body)['sessions'][0]['stop_stalled'], True)

    def test_question_service_and_bridge_changes_invalidate(self):
        question = {'id': 'new', 'kind': 'blocking', 'turn_id': 'turn', 'questions': []}
        self.server.questions.cache[SID] = (time.monotonic(), {'connected': True, 'pending': [question]})
        _, headers, body = self.request()
        self.assertEqual(json.loads(body)['sessions'][0]['awaiting_ticket'], 'new')
        question['id'] = 'updated'
        status, _, body = self.request(tag=headers['ETag'])
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['sessions'][0]['awaiting_ticket'], 'updated')

        bridge = Mock(spec=AppServerBridge)
        bridge.can_steer.return_value = False
        bridge.pending_questions.return_value = [dict(question, id='bridge')]
        self.server.followups[SID] = {'bridge': bridge}
        _, headers, body = self.request()
        self.assertEqual(json.loads(body)['sessions'][0]['awaiting_ticket'], 'bridge')
        bridge.pending_questions.return_value = [dict(question, id='next')]
        status, _, body = self.request(tag=headers['ETag'])
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['sessions'][0]['awaiting_ticket'], 'next')

        bridge.pending_questions.return_value = []
        self.server.questions.cache[SID] = (time.monotonic() - 3, {'connected': True, 'pending': [question]})
        with patch.object(self.server.questions, 'get', return_value={'connected': True, 'pending': []}) as get:
            _, _, body = self.request()
        get.assert_called_with(SID)
        self.assertNotIn('awaiting_ticket', json.loads(body)['sessions'][0])

    def test_prunes_a_reappearing_cli_child_before_conditional_response(self):
        with patch.object(cli_continuations, 'all_child_ids', return_value={'child'}):
            _, headers, _ = self.request()
            self.server.sessions['child'] = dict(self.session, session_id='child')
            self.assertEqual(self.request(tag=headers['ETag'])[0], 304)
            self.assertNotIn('child', self.server.sessions)

    def test_state_changed_during_projection_is_not_cached(self):
        def project_then_update(*args, **kwargs):
            rows = original(*args, **kwargs)
            self.session['title'] = 'Updated during projection'
            return rows

        original = self.rows._mock_wraps
        self.rows.side_effect = project_then_update
        _, headers, raw = self.request()
        self.rows.side_effect = None
        self.assertEqual(json.loads(raw)['sessions'][0]['title'], 'Session')
        self.assertFalse(self.server._sessions_cache)
        status, _, raw = self.request(tag=headers['ETag'])
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['sessions'][0]['title'], 'Updated during projection')

    def test_projector_passes_cached_worktree_snapshot_without_annotation_sql(self):
        store = self.server.worktree_store
        store.create_worktree(
            SID, repo_root=self.session['cwd'], worktree_path=self.session['cwd'] + '-isolated',
            branch_name='isolated', base_ref='main', base_commit='head', host='codex',
            managed_by_tower=True, status='active',
        )
        from tatai.web.handlers import worktree
        annotate = worktree.annotate_sessions

        def verify_annotation(*args, **kwargs):
            self.assertIs(kwargs['snapshot'], self.server._worktree_snapshot_cache[1])
            with patch.object(sqlite3, 'connect', side_effect=AssertionError('annotation reopened SQLite')):
                return annotate(*args, **kwargs)

        with patch.object(worktree, 'annotate_sessions', side_effect=verify_annotation) as wrapped:
            self.request()
        wrapped.assert_called_once()

    def test_team_config_only_update_invalidates_full_view(self):
        teams.enable_team_session(SID, teams.daily_dev_preset())
        _, headers, raw = self.request(detail='?detail=full')
        original = teams.get_team_session(SID)['config']
        config = dict(original, name='Updated team', roles=[dict(role) for role in original['roles']])
        config['roles'][0]['prompt'] = 'Updated prompt'
        teams.enable_team_session(SID, config)
        status, _, body = self.request(detail='?detail=full', tag=headers['ETag'])
        self.assertEqual(status, 200)
        self.assertNotEqual(body, raw)
        self.assertEqual(json.loads(body)['sessions'][0]['team']['roles'][0]['prompt'], 'Updated prompt')
