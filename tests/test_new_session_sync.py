"""Creation responses and SSE wakeups use the same sessions exposed by the board."""
from contextlib import ExitStack
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cli_turn_runner
import folder_picker
import session_hosts

from tatai import paths
from tatai.core import team_orchestrator, teams, worktree
from tatai.core.board import Board
from tatai.hosts.antigravity.state import antigravity_sidecar
from tatai.web import routes
from tatai.web.handler import Handler
from tatai.web.handlers import antigravity, claude, codex
from tests.test_worktree_core import GitWorktreeFixture


class NewSessionSyncTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        fixture = ExitStack()
        self.addCleanup(fixture.close)
        fixture.enter_context(patch.multiple(
            paths, DATA_DIR=self.data, CREATED_THREADS_FILE=self.data / 'created.json',
        ))
        fixture.enter_context(patch.multiple(session_hosts, DATA_DIR=self.data, DB=self.data / 'hosts.sqlite3'))
        fixture.enter_context(patch.object(folder_picker, 'HOME', self.root))
        fixture.enter_context(patch.object(Handler, '_auth_enforce', return_value=False))
        fixture.enter_context(patch.object(routes, '_installed_hosts_map', return_value={}))
        fixture.enter_context(patch.object(routes, 'codex_project_roots', return_value={}))
        self.board = Board(('127.0.0.1', 0), Handler)
        self.port = self.board.server_address[1]
        fixture.enter_context(patch.object(paths, 'PORT', self.port))
        self.notifications = []

        def notify():
            # The hook runs on the caller's thread and must be outside the board lock.
            self.assertFalse(self.board.lock._is_owned())
            self.notifications.append((
                set(self.board.sessions),
                {row['meta'].get('bound_session_id') for row in self.store.list_worktrees()},
            ))
            Board.bump_event_seq(self.board)

        fixture.enter_context(patch.object(self.board, 'bump_event_seq', side_effect=notify))
        self.thread = threading.Thread(
            target=self.board.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.stop_board)

    def stop_board(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join()

    def request(self, path, payload=None, *, plugin=False):
        conn = HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            headers = {'X-Board-Token': self.board.token} if plugin else {
                'Origin': f'http://127.0.0.1:{self.port}',
            }
            if payload is not None:
                headers['Content-Type'] = 'application/json'
            conn.request('POST' if payload is not None else 'GET', path,
                         body=json.dumps(payload) if payload is not None else None, headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def create_session(self, **payload):
        return self.request('/api/threads', {
            'prompt': '首条消息', 'projectId': str(self.repo), 'worktree_mode': 'direct', **payload,
        })

    def assert_summary(self, body, *, provider):
        sid = str(uuid.UUID(body['threadId']))
        with self.board.lock:
            for key in self.board.sessions:
                self.assertEqual(str(uuid.UUID(key)), key)
        summary = body['session']
        self.assertEqual(summary['session_id'], sid)
        self.assertEqual(summary['provider'], provider)
        self.assertEqual(summary['auto_title'], '首条消息')
        for field in ('permission_tier', 'content_stamp', 'board_archived', 'unread', 'worktree', 'pinned'):
            self.assertIn(field, summary)
        code, listing = self.request('/api/sessions?detail=full')
        self.assertEqual(code, 200, listing)
        self.assertEqual(summary, next(row for row in listing['sessions'] if row['session_id'] == sid))
        return summary

    def test_codex_notifies_before_first_turn_and_returns_list_summary(self):
        sid = str(uuid.uuid4())
        ready = threading.Event()
        ready.set()
        proceed = Mock(set=lambda: self.assertEqual(self.notifications, [({sid}, set())]))
        bridge = Mock(task_id=sid, start_error=None, thread_ready=ready, proceed=proceed,
                      pending_questions=Mock(return_value=[]))
        project = {'project': {'roots': [{'path': str(self.repo)}], 'name': 'Codex 名称'}}
        with patch.object(codex, 'query_app_server', return_value=[project]), \
                patch.object(codex, 'AppServerBridge', return_value=bridge):
            code, body = self.create_session(projectId=str(uuid.uuid4()))
        self.assertEqual(code, 201, body)
        self.assertEqual(self.board.event_seq, 1)
        self.assertEqual(self.assert_summary(body, provider='codex')['project_name'], 'Codex 名称')

    def test_claude_notifies_before_start_and_on_rollback(self):
        def start():
            ids, _ = self.notifications[-1]
            self.assertTrue(ids)
            self.assertEqual(ids, set(self.board.sessions))

        runner = Mock(start=Mock(side_effect=start))
        with patch.object(claude.claude_launch, 'trusted_projects', return_value=[{'rootPath': str(self.repo)}]), \
                patch.object(cli_turn_runner, 'build_claude_command', return_value=['claude']), \
                patch.object(cli_turn_runner, 'CliTurnRunner', return_value=runner):
            code, body = self.create_session(host='claude')
            self.assertEqual(code, 201, body)
            sid = self.assert_summary(body, provider='claude')['session_id']
            self.assertEqual(self.board.event_seq, 1)
            runner.start.side_effect = RuntimeError('启动失败')
            code, body = self.create_session(host='claude')
        self.assertEqual(code, 503, body)
        self.assertEqual(self.board.event_seq, 3)
        self.assertEqual(len(self.notifications[-2][0]), 2)
        self.assertEqual(self.notifications[-1][0], {sid})

    def test_team_notifies_after_enable_and_on_rollback(self):
        config = {'id': 'sync-team', 'roles': [{'id': 'lead', 'host': 'codex'}]}

        def start(board, sid, **kwargs):
            self.assertTrue(teams.is_team_session(sid))
            self.assertEqual(self.notifications, [])

        with patch.object(team_orchestrator, 'start_team_turn', side_effect=start) as launch:
            code, body = self.create_session(host='team', team=config)
            self.assertEqual(code, 201, body)
            summary = self.assert_summary(body, provider='codex')
            self.assertEqual(summary['team'], body['team'])
            sid = summary['session_id']
            self.assertEqual(self.notifications, [({sid}, set())])
            launch.side_effect = RuntimeError('启动失败')
            code, body = self.create_session(host='team', team=config)
        self.assertEqual(code, 503, body)
        self.assertEqual(self.board.event_seq, 2)
        self.assertEqual(self.notifications[-1][0], {sid})

    def test_antigravity_app_bound_response_and_launch_lookup(self):
        native = str(uuid.uuid4())
        with patch.object(antigravity, 'direct_bridge_available', return_value=True), \
                patch.object(antigravity, 'run_direct_agentapi_job',
                             return_value={'ok': True, 'conversation_id': native}):
            code, body = self.create_session(host='antigravity')
        self.assertEqual(code, 201, body)
        self.assertFalse(body['pending'])
        self.assertEqual(self.board.event_seq, 1)
        summary = self.assert_summary(body, provider='antigravity')
        code, lookup = self.request('/api/antigravity-launch/' + body['launchId'])
        self.assertEqual(code, 200, lookup)
        self.assertEqual(lookup['session'], summary)

    def test_antigravity_cli_notifies_when_runner_binds(self):
        native = str(uuid.uuid4())

        class Runner(cli_turn_runner.CliTurnRunner):
            def start(self):
                self.bind_external_native_id(native)

        with patch.object(antigravity, 'get_antigravity_transport_mode', return_value='cli'), \
                patch.object(antigravity, '_use_legacy_agy_cli', return_value=True), \
                patch.object(cli_turn_runner, 'build_antigravity_command', return_value=['agy']), \
                patch.object(cli_turn_runner, 'CliTurnRunner', Runner):
            code, body = self.create_session(host='antigravity')
        self.assertEqual(code, 201, body)
        summary = self.assert_summary(body, provider='antigravity')
        self.assertEqual(self.notifications, [({summary['session_id']}, set())])
        self.assertEqual(self.board.event_seq, 1)

    def test_antigravity_sidecar_late_binding_notifies_and_updates_lookup(self):
        with patch.object(antigravity, 'direct_bridge_available', return_value=True), \
                patch.object(antigravity, 'run_direct_agentapi_job', return_value={'ok': True}):
            code, body = self.create_session(host='antigravity')
        self.assertEqual(code, 201, body)
        self.assertTrue(body['pending'])
        self.assertNotIn('session', body)
        self.assertEqual(self.board.event_seq, 0)
        lookup_path = '/api/antigravity-launch/' + body['launchId']
        self.assertNotIn('session', self.request(lookup_path)[1])

        job = antigravity_sidecar(self.board).enqueue('new_conversation', launch_id=body['launchId'])
        code, completed = self.request('/internal/antigravity-sidecar/complete', {
            'job_id': job['job_id'], 'ok': True, 'conversation_id': str(uuid.uuid4()),
        }, plugin=True)
        self.assertEqual(code, 200, completed)
        self.assertEqual(self.board.event_seq, 1)
        self.assert_summary(self.request(lookup_path)[1], provider='antigravity')

    def test_antigravity_app_bind_deduplicates_repeat_authoritative_notifications(self):
        with patch.object(antigravity, 'direct_bridge_available', return_value=True), \
                patch.object(antigravity, 'run_direct_agentapi_job', return_value={'ok': True}):
            code, body = self.create_session(host='antigravity')
        self.assertEqual(code, 201, body)
        self.assertTrue(body['pending'])
        launch_id = body['launchId']
        native = str(uuid.uuid4())

        sid = antigravity._bind_antigravity_app_launch(self.board, launch_id, native, authoritative=False)
        self.assertEqual(self.board.event_seq, 1)
        self.assertEqual(
            antigravity._bind_antigravity_app_launch(self.board, launch_id, native, authoritative=False), sid,
        )
        self.assertEqual(self.board.event_seq, 1)
        self.assertEqual(
            antigravity._bind_antigravity_app_launch(self.board, launch_id, native, authoritative=True), sid,
        )
        self.assertEqual(self.board.event_seq, 2)
        self.assertEqual(
            antigravity._bind_antigravity_app_launch(self.board, launch_id, native, authoritative=True), sid,
        )
        self.assertEqual(self.board.event_seq, 2)
        lookup_code, lookup = self.request('/api/antigravity-launch/' + launch_id)
        self.assertEqual(lookup_code, 200, lookup)
        self.assert_summary(lookup, provider='antigravity')

    def test_worktree_queue_and_bound_creation_return_final_metadata(self):
        project = {'project': {'roots': [{'path': str(self.repo)}], 'name': '仓库'}}
        with patch.object(codex, 'query_app_server', return_value=[project]):
            code, body = self.create_session(projectId=str(uuid.uuid4()), worktree_mode='wait_main')
        self.assertEqual(code, 202, body)
        self.assertTrue(body['queued'])
        queued = self.assert_summary(body, provider='codex')
        self.assertEqual(queued['status'], 'waiting_main')
        self.assertEqual(queued['worktree_wait'], body['worktree_wait'])
        self.assertEqual(self.board.event_seq, 1)
        self.assertIn(queued['session_id'], self.notifications[-1][0])

        with patch.object(worktree, '_disk_free', return_value=100 * 1024**3), \
                patch.object(team_orchestrator, 'start_team_turn'):
            code, body = self.create_session(
                host='team', worktree_mode='worktree',
                team={'id': 'sync-checkout', 'roles': [{'id': 'lead', 'host': 'codex'}]},
            )
        self.assertEqual(code, 201, body)
        summary = self.assert_summary(body, provider='codex')
        sid = summary['session_id']
        self.assertEqual(summary['worktree']['meta']['bound_session_id'], sid)
        self.assertEqual(summary['project_root'], str(self.repo))
        self.assertEqual(summary['cwd'], summary['worktree']['worktree_path'])
        self.assertEqual(self.board.event_seq, 3)
        self.assertNotIn(sid, self.notifications[-2][1])
        self.assertIn(sid, self.notifications[-1][1])

        codex_sid = str(uuid.uuid4())
        ready = threading.Event()
        ready.set()
        bridge = Mock(task_id=codex_sid, start_error=None, thread_ready=ready, proceed=Mock(),
                      pending_questions=Mock(return_value=[]))
        with patch.object(worktree, '_disk_free', return_value=100 * 1024**3), \
                patch.object(codex, 'query_app_server', return_value=[project]), \
                patch.object(codex, 'AppServerBridge', return_value=bridge):
            code, body = self.create_session(projectId=str(uuid.uuid4()), worktree_mode='worktree')
        self.assertEqual(code, 201, body)
        codex_summary = self.assert_summary(body, provider='codex')
        self.assertEqual(codex_summary['worktree']['meta']['bound_session_id'], codex_sid)
        self.assertEqual(codex_summary['project_root'], str(self.repo))
        self.assertEqual(self.board.event_seq, 4)
        self.assertIn(codex_sid, self.notifications[-1][0])
        self.assertIn(codex_sid, self.notifications[-1][1])


class SessionSerializationTests(unittest.TestCase):
    def test_lightweight_boards_and_project_group_parity(self):
        sid = str(uuid.uuid4())
        codex_sid = str(uuid.uuid4())
        claude_sid = str(uuid.uuid4())
        folder = str(paths.DATA_DIR / 'sample-project')
        for factory in (SimpleNamespace, Mock):
            with self.subTest(factory=factory):
                lock = threading.Lock()
                board = factory(lock=lock, sessions={
                    sid: {'session_id': sid, 'provider': 'antigravity', 'cwd': folder,
                          'status': 'running', 'created_by_board': True, 'updated_at': 1},
                    codex_sid: {'session_id': codex_sid, 'cwd': folder, 'project_name': '分组名',
                                'status': 'completed', 'created_by_board': True, 'updated_at': 2},
                    claude_sid: {'session_id': claude_sid, 'provider': 'claude', 'cwd': folder,
                                 'status': 'completed', 'created_by_board': True, 'updated_at': 3},
                })
                local = routes.serialize_session_by_id(board, sid)
                self.assertEqual(local['project_name'], '分组名')
                self.assertFalse(local['unread'])
                self.assertFalse(local['stop_requested'])
                self.assertIsNone(local['worktree'])
                claude_row = routes.serialize_session_by_id(board, claude_sid)
                self.assertEqual(claude_row['provider'], 'claude')
                self.assertFalse(claude_row['stop_requested'])
                self.assertIsNone(routes.serialize_session_by_id(board, str(uuid.uuid4())))

    def test_mock_board_with_team_external_workers_and_mock_attrs(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'data'
            data_dir.mkdir()
            team_sid = str(uuid.uuid4())
            claude_worker = session_hosts.canonical('claude', str(uuid.uuid4()))
            agy_worker = session_hosts.canonical('antigravity', str(uuid.uuid4()))
            with patch.object(paths, 'DATA_DIR', data_dir), \
                    patch.multiple(session_hosts, DATA_DIR=data_dir, DB=data_dir / 'hosts.sqlite3'):
                session_hosts.register('claude', claude_worker, str(data_dir))
                session_hosts.register('antigravity', agy_worker, str(data_dir))
                cfg = {
                    'id': 'mock-team',
                    'roles': [
                        {'id': 'lead', 'host': 'claude'},
                        {'id': 'helper', 'host': 'antigravity'},
                    ],
                }
                teams.enable_team_session(team_sid, cfg, virtual_root=True, data_dir=data_dir)
                teams.bind_worker_session(team_sid, 'lead', claude_worker, 'claude', claude_worker, data_dir=data_dir)
                teams.bind_worker_session(team_sid, 'helper', agy_worker, 'antigravity', agy_worker, data_dir=data_dir)
                teams.update_team_state(
                    team_sid,
                    status='running',
                    active_role_id='lead',
                    active_worker_sid=claude_worker,
                    active_roles=[
                        {'role_id': 'lead', 'worker_sid': claude_worker},
                        {'role_id': 'helper', 'worker_sid': agy_worker},
                    ],
                    data_dir=data_dir,
                )
                board = Mock(
                    lock=threading.Lock(),
                    followups={},
                    worktree_store=Mock(),
                    sessions={
                        team_sid: {
                            'session_id': team_sid, 'provider': 'claude', 'is_team_root': True,
                            'cwd': str(data_dir), 'status': 'running', 'created_by_board': True,
                            'updated_at': 10, 'last_activity_at': 10,
                        },
                        claude_worker: {
                            'session_id': claude_worker, 'provider': 'claude', 'is_team_worker': True,
                            'status': 'running', 'updated_at': 11,
                        },
                        agy_worker: {
                            'session_id': agy_worker, 'provider': 'antigravity', 'is_team_worker': True,
                            'status': 'running', 'updated_at': 12,
                        },
                    },
                )
                summary = routes.serialize_session_by_id(board, team_sid)
                self.assertIsNotNone(summary)
                self.assertEqual(summary['session_id'], team_sid)
                self.assertIsNotNone(summary.get('team'))
                self.assertFalse(summary.get('needs_input', False))

    def test_magic_mock_codex_bridge_serializes_cleanly_to_json(self):
        sid = str(uuid.uuid4())
        board = SimpleNamespace(
            lock=threading.Lock(),
            sessions={
                sid: {'session_id': sid, 'provider': 'codex', 'cwd': str(paths.DATA_DIR),
                      'status': 'running', 'created_by_board': True, 'updated_at': 1},
            },
            followups={sid: {'status': 'starting', 'bridge': MagicMock()}},
        )
        with patch.object(codex, 'AppServerBridge', MagicMock()):
            summary = routes.serialize_session_by_id(board, sid)
        self.assertIsNotNone(summary)
        self.assertNotIn('awaiting_ticket', summary)
        json.dumps(summary)
