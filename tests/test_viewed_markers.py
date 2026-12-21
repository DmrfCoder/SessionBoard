"""A viewed session keeps its unread status until manually cleared."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import session_hosts
from tatai import paths, storage
from tatai.core import events, teams, worktree_integrator
from tatai.core.board import Board
from tatai.remote.routes import check_request
from tatai.web import routes
from tatai.web.handler import Handler

SID = '01a1bf0d-720f-7763-b544-b8daa71b4042'
OTHER = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'


class ViewedMarkersTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            paths, DATA_DIR=self.data, CREATED_THREADS_FILE=self.data / 'created.json',
            READ_MARKERS_FILE=self.data / 'read.json', ARCHIVED_FILE=self.data / 'archived.json',
            FOLLOWUP_REQUESTS_FILE=self.data / 'followups.json', SESSIONS_DIR=self.data / 'rollouts',
        ))
        self.enterContext(patch.multiple(session_hosts, DATA_DIR=self.data, DB=self.data / 'hosts.sqlite3'))
        self.board = self.enterContext(Board(('127.0.0.1', 0), Handler))
        self.at = time.time() - 86400
        self.board.sessions[SID] = {
            'session_id': SID, 'provider': 'codex', 'observed_by_board': True,
            'title': 'Viewed markers test', 'status': 'completed', 'app_unread': True,
            'updated_at': self.at, 'last_activity_at': self.at, 'created_at': self.at - 1,
        }

    def post(self, action='viewed', *, sid=SID, body=b'{}', valid_origin=True):
        handler = Handler.__new__(Handler)
        handler.server = self.board
        handler.path = f'/api/sessions/{sid}/{action}'
        handler.headers = {'Content-Type': 'application/json', 'Content-Length': str(len(body))}
        handler.rfile = BytesIO(body)
        handler.valid_write_origin = lambda: valid_origin
        handler._authenticate_request = Mock(return_value=True)
        handler.send_json = Mock()
        handler.do_POST()
        return handler.send_json.call_args.args

    def row(self, sid=SID, *, board=None):
        return routes._session_summary_rows(
            board or self.board, is_local=True, session_id=sid, antigravity_bridge_ready=False,
        )[0]

    def assert_view(self, row, *, unread=True, viewed=False):
        self.assertIs(row['unread'], unread)
        self.assertIs(row['unread_viewed'], viewed)

    def test_view_survives_restart_and_new_reply_and_manual_read_have_separate_effects(self):
        self.board.read_markers[SID] = self.at - 1
        self.board.save_observed_sessions()
        self.assert_view(self.row())
        self.assertEqual(self.post(), (200, {'ok': True}))
        self.assert_view(self.row(), viewed=True)
        self.assertEqual(self.board.read_markers[SID], self.at - 1)
        self.assertTrue(self.board.sessions[SID]['app_unread'])

        with Board(('127.0.0.1', 0), Handler) as restored:
            self.assertEqual(restored.viewed_markers[SID], self.at)
            self.assert_view(self.row(board=restored), viewed=True)
        self.board.record_rollout_event(SID, 'task_started', self.at + 1, turn_id='new-turn')
        self.board.record_rollout_event(SID, 'task_complete', self.at + 2, turn_id='new-turn')
        self.assert_view(self.row())
        self.assertEqual(self.post(), (200, {'ok': True}))
        self.assert_view(self.row(), viewed=True)
        self.assertEqual(self.post('read'), (200, {'ok': True}))
        self.assert_view(self.row(), unread=False)
        self.assertEqual(self.board.viewed_markers[SID], self.at + 2)

    def test_view_validates_origin_json_and_session_and_skips_read_sessions(self):
        self.assertEqual(self.post(valid_origin=False), (403, {'error': 'origin'}))
        for body in (b'!', b'[]'):
            self.assertEqual(self.post(body=body), (400, {'error': 'invalid request'}))
        self.assertEqual(self.post(sid=OTHER), (404, {'error': 'task not observed'}))
        self.board.sessions[SID]['app_unread'] = False
        self.assertEqual(self.post(), (200, {'ok': True}))
        self.assertEqual(self.board.viewed_markers, {})

    def test_completed_team_on_running_host_can_be_viewed_without_marking_read(self):
        self.board.sessions[SID]['status'] = 'running'
        self.board.read_markers[SID] = self.at - 1
        team_info = {'config': {}, 'state': {'status': 'completed'}, 'workers': {}}
        public = {'status': 'completed', 'checkpoint': None}
        with patch.object(teams, 'runtime_flags', return_value=({SID}, set(), {})), \
                patch.object(teams, 'resolve_single_model_target', return_value=None), \
                patch.object(teams, 'get_team_session', return_value=team_info), \
                patch.object(teams, 'serialize_team_session', return_value=public):
            self.assert_view(self.row())
            self.assertEqual(self.post(), (200, {'ok': True}))
            self.assertEqual(self.board.viewed_markers[SID], self.at)
            self.assert_view(self.row(), viewed=True)
        self.assertEqual(self.board.read_markers[SID], self.at - 1)
        self.assertTrue(self.board.sessions[SID]['app_unread'])
        self.assertEqual(self.board.sessions[SID]['status'], 'running')

    def test_view_invalidates_encoded_cold_row_and_sse_signature_without_changing_content_stamp(self):
        def project(cache):
            return routes._session_summary_rows(
                self.board, is_local=True, slim=True, row_cache=cache, antigravity_bridge_ready=False,
            )

        self.board.sessions.clear_aliases()
        with patch.object(routes, 'cached_host_stamp_probe', return_value=lambda *args, **kwargs: 'stable'):
            first = project(routes._SessionRowCache())
            before = first.cache.rows[SID]
            first_row = json.loads(before.encoded)
            self.assert_view(first_row)
            self.assertIs(project(first.cache).cache.rows[SID], before)
            signature = events.board_signature(self.board)
            sequence = self.board.event_seq

            self.assertEqual(self.post()[0], 200)
            self.assertGreater(self.board.event_seq, sequence)
            self.assertNotEqual(events.board_signature(self.board), signature)
            after = project(first.cache).cache.rows[SID]
            after_row = json.loads(after.encoded)
            self.assertNotEqual(after.key, before.key)
            self.assertEqual(after_row['content_stamp'], first_row['content_stamp'])
            self.assert_view(after_row, viewed=True)

    def test_conflict_alert_and_deploy_notice_each_require_a_new_view(self):
        self.assertTrue(self.board.mark_viewed(SID))
        repo, checkout = self.data / 'repo', self.data / 'checkout'
        row = self.board.sessions[SID]
        row['cwd'] = str(checkout)
        store = self.board.worktree_store
        guard = {
            'active': False, 'alert_unread': True, 'started_at': self.at + 1,
            'baseline': {'last_activity_at': self.at, 'app_unread': False, 'status': 'completed'},
        }
        store.create_worktree(
            SID, repo_root=str(repo), worktree_path=str(checkout), host='codex',
            branch_name='tower/test', base_ref='main', base_commit='a' * 40,
            managed_by_tower=True, status='active', meta={'conflict_activity_guard': guard},
        )
        self.assert_view(self.row())
        self.assertEqual(self.post()[0], 200)
        self.assert_view(self.row(), viewed=True)
        self.assertNotIn('_conflict_alert_at', self.row())
        self.assertEqual(self.board.viewed_markers[SID], self.at + 1)
        self.assertEqual(store.get_worktree(SID)['meta']['conflict_activity_guard'], guard)
        signature = events.board_signature(self.board)
        store.update_worktree_meta(SID, {'conflict_activity_guard': {**guard, 'settled_at': self.at + 2}})
        self.assertNotEqual(events.board_signature(self.board), signature)
        self.assert_view(self.row())
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.board.viewed_markers[SID], self.at + 2)

        notice = {'at': self.at + 3, 'callback_state': 'canceled'}
        store.update_worktree_meta(SID, {'deploy_terminal_notice': notice})
        self.assert_view(self.row())
        self.assertEqual(self.post()[0], 200)
        self.assert_view(self.row(), viewed=True)
        self.assertEqual(self.board.viewed_markers[SID], notice['at'])
        self.assertEqual(store.get_worktree(SID)['meta']['deploy_terminal_notice'], notice)
        self.assertTrue(row['app_unread'])
        self.assertEqual(self.board.read_markers, {})

    def test_repository_integrator_can_be_viewed_without_marking_read(self):
        repo = str(self.data / 'repo')
        sid = worktree_integrator.integrator_session_id(repo)
        self.board.worktree_store.upsert_repo_integrator(repo, sid, title='集成与发布', host='codex')
        self.assert_view(self.row(sid))
        self.assertEqual(self.post(sid=sid), (200, {'ok': True}))
        self.assert_view(self.row(sid), viewed=True)
        self.assertEqual(self.board.read_markers, {})

    def test_viewed_route_is_allowed_for_paired_remote_devices(self):
        path = f'/api/sessions/{SID}/viewed'
        headers = [('content-type', 'application/json')]
        self.assertTrue(check_request('POST', path, headers, 2, {}).allowed)
        self.assertEqual(check_request('POST', path, headers, 1025, {}).status, 413)

    def test_viewed_marker_writes_are_monotonic_without_schema_change(self):
        def save(stamp):
            return storage.save_viewed_marker(self.data, SID, stamp)

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(save, (20, 30, 10)))
        self.assertEqual(save(15), 30)
        self.assertEqual(storage.load_viewed_markers(self.data), {SID: 30.0})
        self.assertEqual(storage.load_read_markers(self.data), {})
        with storage.open_db(self.data, readonly=True) as conn:
            self.assertEqual(storage.read_schema_version(conn), storage.SCHEMA_VERSION)
