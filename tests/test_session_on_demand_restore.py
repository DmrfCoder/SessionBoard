"""HTTP cold-cache recovery against real persisted session metadata."""
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tests import test_board_http as http_tests
SID, NATIVE_SID = http_tests.SID, http_tests.NATIVE_SID
from tatai import storage
from tatai.core import board as core_board, teams, team_orchestrator
from tatai.web import routes, handler
from tatai.web.handlers import followups
import cli_continuations
import session_hosts


class OnDemandRestoreHTTPTests(unittest.TestCase):
    stop = http_tests.BoardHTTPTest.stop
    call = http_tests.BoardHTTPTest.call
    messages = http_tests.BoardHTTPTest.messages

    def setUp(self):
        http_tests.BoardHTTPTest.setUp(self)
        self.board.sessions.clear()
        self.addCleanup(storage.close_wal_keeper, self.folder)
        for target, name, value in (
            (cli_continuations, 'root_for_child', None),
            (teams, 'is_team_session', False), (teams, 'has_team_history', False),
            (teams, 'resolve_single_model_target', None),
            (routes, 'read_transcript', {'messages': [], 'revision': '1'}),
            (followups, 'read_transcript', {'messages': [], 'revision': '1'}),
            (followups, 'launch_cli_followup_spec', None),
            (followups, 'register_followup_intent', None),
            (followups, '_manual_watch_context', ''),
            (followups, '_should_record_board_goal', False),
            (team_orchestrator, 'start_team_turn', 'req-00000001'),
        ):
            p = patch.object(target, name, return_value=value)
            p.start(); self.addCleanup(p.stop)
        for name, value in (
            ('_record_verified_human_input', None),
            ('_session_followup_payload', (None, [], None)),
            ('_public_queued_messages', []),
        ):
            p = patch.object(handler.Handler, name, return_value=value)
            p.start(); self.addCleanup(p.stop)

    def persist(self, provider='codex', source='observed'):
        row = {'session_id': SID, 'provider': 'codex' if provider == 'team' else provider, 'native_session_id': SID,
               'title': '持久化历史', 'status': 'completed', 'updated_at': 20}
        if source in ('created', 'both'):
            storage.save_created_threads(self.folder, {SID: dict(row, updated_at=10,
                created_by_board=True, is_team_root=True)})
        if source in ('observed', 'both'):
            storage.upsert_observed_sessions(self.folder, [row])
        return row

    def followup(self, payload=None):
        status, raw = self.call(f'/api/sessions/{SID}/followup', 'POST',
                               {'prompt': '继续', 'client_request_id': 'req-00000001'} if payload is None else payload)
        return status, json.loads(raw) if raw.startswith(b'{') else {}

    def test_cold_messages_each_table_and_merge_logs(self):
        for source in ('observed', 'created', 'both'):
            with self.subTest(source=source):
                self.persist(source=source)
                self.board.sessions.clear()
                with self.assertLogs(core_board._LOG, level='WARNING') as logs:
                    status, data = self.messages(query='?include_meta=1&tail=3')
                self.assertEqual(status, 200, data)
                self.assertIn('session_restored_to_memory', logs.output[0])
                self.assertIn('session_id=' + SID, logs.output[0])
                self.assertIn('provider=codex', logs.output[0])
                expected = {'observed': 'observed_sessions', 'created': 'created_threads',
                            'both': 'created_threads+observed_sessions'}[source]
                self.assertIn('source_table=' + expected, logs.output[0])
                if source == 'both':
                    self.assertTrue(self.board.sessions[SID]['created_by_board'])
                    self.assertTrue(self.board.sessions[SID]['is_team_root'])
                # Keep the next iteration a genuine single-table case.
                with storage.open_db(self.folder, readonly=False) as conn:
                    conn.execute('DELETE FROM observed_sessions')
                    conn.execute('DELETE FROM created_threads')

    def test_cold_followup_all_providers_and_sources(self):
        for provider in ('codex', 'claude', 'antigravity', 'trae', 'team'):
            for source in ('observed', 'created', 'both'):
                with self.subTest(provider=provider, source=source):
                    self.persist(provider, source)
                    self.board.sessions.clear()
                    self.board.followups.clear(); self.board.followup_requests.clear()
                    with patch.object(session_hosts, 'owner', return_value={'provider': provider}), \
                         patch.object(teams, 'is_team_session', return_value=provider == 'team'), \
                         patch.object(followups, 'effective_antigravity_transport', return_value='cli'), \
                         patch.object(followups, 'launch_cli_followup_spec'), \
                         patch('trae_native_bridge.TraeNativeBridge') as bridge, \
                         self.assertLogs(core_board._LOG, level='WARNING') as logs:
                        status, data = self.followup()
                    self.assertEqual(status, 202, data)
                    self.assertIn(SID, self.board.sessions)
                    self.assertIn('session_restored_to_memory', logs.output[0])
                    self.assertIn('provider=' + ('codex' if provider == 'team' else provider), logs.output[0])
                    if source == 'both':
                        self.assertTrue(self.board.sessions[SID]['created_by_board'])
                        self.assertTrue(self.board.sessions[SID]['is_team_root'])
                    with storage.open_db(self.folder, readonly=False) as conn:
                        conn.execute('DELETE FROM observed_sessions'); conn.execute('DELETE FROM created_threads')

    def test_concurrent_live_write_wins_for_both_endpoints(self):
        row = self.persist()
        for endpoint in ('messages', 'followup'):
            self.board.sessions.clear()
            def race(*args, **kwargs):
                self.assertFalse(self.board.lock._is_owned())
                self.board.sessions[SID] = dict(row, title='并发实时记录', updated_at=100)
                return None
            with patch.object(storage, 'load_created_thread', side_effect=race):
                status, data = self.messages() if endpoint == 'messages' else self.followup()
            self.assertEqual(status, 200 if endpoint == 'messages' else 202, data)
            self.assertEqual(self.board.sessions[SID]['title'], '并发实时记录')

    def test_filtered_rows_never_revive_through_either_endpoint(self):
        for reason in ('excluded', 'pending', 'background', 'child'):
            for endpoint in ('messages', 'followup'):
                with self.subTest(reason=reason, endpoint=endpoint):
                    row = self.persist()
                    self.board.sessions.clear()
                    self.board.excluded_sessions.clear(); self.board._pending_observed_deletions.clear()
                    if reason == 'excluded': self.board.excluded_sessions.add(SID)
                    if reason == 'pending': self.board._pending_observed_deletions.add(SID)
                    if reason == 'background':
                        storage.upsert_observed_sessions(self.folder, [dict(row, title='tower-probe')])
                    with patch.object(cli_continuations, 'root_for_child', return_value=NATIVE_SID if reason == 'child' else None):
                        status, data = self.messages() if endpoint == 'messages' else self.followup()
                    self.assertEqual(status, 404, data)
                    self.assertNotIn(SID, self.board.sessions)

    def test_archived_cold_read_and_followup(self):
        self.persist()
        self.board.archived_sessions[SID] = 10
        self.assertEqual(self.messages(query='?include_meta=1')[0], 200)
        self.assertIn(SID, self.board.archived_sessions)
        self.board.sessions.clear()
        self.assertEqual(self.followup()[0], 202)
        self.assertIn(SID, self.board.sessions)

    def test_storage_faults_are_503_all_entrypoints(self):
        for error in (sqlite3.DatabaseError('damaged'), storage.StorageError('store'), OSError('io')):
            for provider in ('codex', 'claude', 'antigravity', 'team'):
                with self.subTest(error=type(error), provider=provider):
                    with patch.object(storage, 'load_created_thread', side_effect=error), \
                         patch.object(session_hosts, 'owner', return_value={'provider': provider}), \
                         patch.object(teams, 'is_team_session', return_value=provider == 'team'):
                        self.assertEqual(self.messages()[0], 503)
                        status, data = self.followup()
                        self.assertEqual(status, 503, data)
                        self.assertEqual(data['error'], '会话存储暂时不可用，请稍后重试')
                    self.assertNotIn(SID, self.board.sessions)

    def test_corrupt_sqlite_metadata_returns_503(self):
        self.persist()
        with storage.open_db(self.folder, readonly=False) as conn:
            conn.execute('UPDATE observed_sessions SET metadata_json=? WHERE session_id=?', ('{', SID))
        self.assertEqual(self.messages()[0], 503)
        self.assertEqual(self.followup()[0], 503)

    def test_invalid_requests_and_denied_guests_do_not_read_storage(self):
        with patch.object(self.board, 'resolve_or_restore_session', side_effect=AssertionError('must validate first')):
            self.assertEqual(self.messages(query='?tail=bad')[0], 400)
            self.assertEqual(self.followup({'prompt': 123})[0], 400)
            self.assertEqual(self.call(f'/api/sessions/{SID}/followup', 'POST', '{', content_type='application/json')[0], 400)
            with patch.object(handler.Handler, 'read_browser_json', side_effect=PermissionError):
                self.assertEqual(self.followup()[0], 403)
            with patch.object(handler.Handler, '_guest_followup_context', return_value={'denied': True}):
                self.assertEqual(self.followup()[0], 403)

    def test_codex_queue_controls_restore_and_storage_failure(self):
        self.persist()
        for key, method in (('cancel', '_cancel_queued_cli_followup'), ('edit_queued', '_edit_queued_cli_followup'), ('send_now', '_send_now_queued_cli_followup')):
            self.board.sessions.clear()
            def respond(h, *args, **kwargs): h.send_json(202, {'ok': True})
            with patch.object(handler.Handler, method, respond):
                self.assertEqual(self.followup({key: True})[0], 202)
            self.board.sessions.clear()
            with patch.object(storage, 'load_created_thread', side_effect=OSError('io')):
                self.assertEqual(self.followup({key: True})[0], 503)

    def test_single_model_target_restores_root_and_target(self):
        self.persist()
        storage.upsert_observed_sessions(self.folder, [{'session_id': NATIVE_SID, 'provider': 'codex', 'status': 'completed', 'title': '底层', 'updated_at': 20}])
        with patch.object(teams, 'resolve_single_model_target', return_value=NATIVE_SID):
            status, data = self.followup()
        self.assertEqual(status, 202, data)
        self.assertIn(SID, self.board.sessions); self.assertIn(NATIVE_SID, self.board.sessions)
        self.board.sessions.clear()
        with patch.object(teams, 'resolve_single_model_target', return_value=NATIVE_SID), \
             patch.object(storage, 'load_created_thread', side_effect=OSError('io')):
            self.assertEqual(self.followup()[0], 503)

    def test_bare_stub_resolver_compatibility(self):
        with patch.object(self.board, 'resolve_or_restore_session', None):
            self.assertEqual(self.messages()[0], 404)
            self.assertEqual(self.followup()[0], 404)

    def test_alias_and_guest_regressions(self):
        self.board.sessions[SID] = {'session_id': SID, 'native_session_id': NATIVE_SID, 'status': 'completed', 'title': '历史'}
        http_tests.BoardHTTPTest.test_messages_guest_cannot_resolve_alias_or_read_private_metadata(self)

    def test_routes_child_pruning_logs_reason_source(self):
        for function in (routes._session_list_memory, routes._session_list_memory_snapshot):
            self.board.sessions[SID] = self.persist()
            with self.assertLogs(core_board._LOG, level='INFO') as logs:
                function(self.board, [SID])
            self.assertEqual(len(logs.output), 1)
            self.assertIn('session_removed_from_memory', logs.output[0])
            self.assertIn('reason=merged_cli_child', logs.output[0])
            self.assertIn('source=routes.' + function.__name__, logs.output[0])

    def test_routes_summary_child_pruning_logs_reason_source(self):
        self.board.sessions[SID] = self.persist()
        with patch.object(cli_continuations, 'all_child_ids', return_value={SID}), \
             self.assertLogs(core_board._LOG, level='INFO') as logs:
            routes._session_summary_rows(self.board, is_local=True, prune_children=True)
        removed = [line for line in logs.output if 'session_removed_from_memory' in line]
        self.assertEqual(len(removed), 1)
        self.assertIn('reason=merged_cli_child', removed[0])
        self.assertIn('source=routes._session_summary_rows', removed[0])

    def test_alias_resolution_stays_optional_and_unambiguous(self):
        self.board.sessions[SID] = {'session_id': SID, 'native_session_id': NATIVE_SID, 'status': 'completed'}
        self.assertEqual(self.messages(NATIVE_SID)[0], 404)
        status, data = self.messages(NATIVE_SID, '?resolve_alias=1&include_meta=1')
        self.assertEqual(status, 200, data)
        self.assertEqual(data['session_meta']['resolved_from'], NATIVE_SID)
        self.board.sessions['01000000-0000-4000-8000-000000000099'] = dict(self.board.sessions[SID])
        self.assertEqual(self.messages(NATIVE_SID, '?resolve_alias=1')[0], 404)

    def test_cli_guest_controls_keep_403_before_storage(self):
        for provider in ('claude', 'antigravity'):
            with patch.object(session_hosts, 'owner', return_value={'provider': provider}), \
                 patch.object(handler.Handler, '_guest_followup_context', return_value={'denied': False}), \
                 patch.object(self.board, 'resolve_or_restore_session', side_effect=AssertionError('guest first')):
                for payload in ({'cancel': True}, {'edit_queued': True}, {'send_now': True}):
                    self.assertEqual(self.followup(payload)[0], 403)

    def test_team_controls_resolve_before_queue_handling(self):
        with patch.object(teams, 'is_team_session', return_value=True):
            with patch.object(storage, 'load_created_thread', side_effect=OSError('io')):
                for payload in ({'cancel': True}, {'edit_queued': True}, {'send_now': True}):
                    self.assertEqual(self.followup(payload)[0], 503)
            self.assertEqual(self.followup({'cancel': True})[0], 404)
