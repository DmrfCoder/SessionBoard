"""Host launchers preserve server-owned provenance and explicit execution channels."""
from contextlib import closing
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import session_hosts
from tatai.core import dispatch, dispatch_provenance as provenance, schedule_engine, teams
from tatai.hosts.antigravity import app
from tatai.web.handlers import antigravity, claude, codex
from tests import test_board_http as http_fixture

ROOT = '11111111-1111-4111-8111-111111111111'
NATIVE = '22222222-2222-4222-8222-222222222222'
TARGET = '33333333-3333-4333-8333-333333333333'
SOURCE = dict(kind='session', dispatched_at=1, source_session_id=ROOT, source_title='origin',
              channel_resolution='inherited_single', source_worker_session_id=None)


class DispatchHostLauncherTests(unittest.TestCase):
    setUp = http_fixture.BoardHTTPTest.setUp
    stop = http_fixture.BoardHTTPTest.stop
    call = http_fixture.BoardHTTPTest.call

    def test_claude_direct_and_worktree_responses_persist_source(self):
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                handler = SimpleNamespace(server=self.board, send_json=Mock())
                launch = Mock(main_readonly=False, record=None, reservation_id=TARGET) if wrapped else None
                if launch:
                    launch.images.return_value = []
                    launch.prepare.return_value = str(self.folder)
                with (patch.object(claude.cli_turn_runner, 'build_claude_command', return_value=['claude']),
                      patch.object(claude.cli_turn_runner, 'CliTurnRunner') as runner,
                      patch.object(claude.claude_launch, 'is_trusted', return_value=True),
                      patch.object(claude, 'resolve_launch_references', return_value=[])):
                    claude.ClaudeHandlers.handle_create_claude_session(handler,
                        dict(prompt='task', chat=True, model='opus', effort='high', _resolved_dispatch_source=SOURCE),
                        launch=launch)
                response = launch.respond if launch else handler.send_json
                status, body = response.call_args.args
                self.assertEqual(status, 201, body)
                self.assertEqual(body['dispatch_source']['source_session_id'], ROOT)
                sid = body['threadId']
                self.assertEqual(provenance.load_session_dispatch_sources(self.board)[sid], SOURCE)
                runner.return_value.start.assert_called_once()

    def test_antigravity_invalid_transport_is_400_before_host_launch(self):
        handler = SimpleNamespace(server=self.board, send_json=Mock())
        for value in ('unsupported', 3, [], {}):
            with self.subTest(value=value):
                antigravity.AntigravityHandlers.handle_create_antigravity_session(handler,
                    dict(prompt='task', chat=True, antigravity_transport=value))
                self.assertEqual(handler.send_json.call_args.args,
                                 (400, {'error': '不支持的 Antigravity 执行通道'}))

    def test_antigravity_cli_override_binds_and_persists(self):
        handler = SimpleNamespace(server=self.board, send_json=Mock())
        class Runner:
            def __init__(self, **kw):
                self.kw = kw
                self.stream_error = None
                self.session_ready = threading.Event()
                self.native_session_id = NATIVE
                self.root_session_id = None
            def start(self):
                self.kw['on_session_id'](NATIVE, self)
                self.session_ready.set()
            def interrupt(self):
                pass
        with (patch.object(antigravity, 'get_antigravity_transport_mode', return_value='app'),
              patch.object(antigravity, '_use_legacy_agy_cli', return_value=False),
              patch.object(antigravity.agy_acp, 'AcpTurnRunner', side_effect=Runner),
              patch.object(antigravity, 'resolve_launch_references', return_value=[]),
              patch.object(antigravity, 'finish_antigravity_launch', return_value=False)):
            antigravity.AntigravityHandlers.handle_create_antigravity_session(handler,
                dict(prompt='task', chat=True, model='gemini-4-neon-medium', effort='medium',
                     antigravity_transport='cli', _resolved_dispatch_source=SOURCE))
        status, body = handler.send_json.call_args.args
        self.assertEqual(status, 201, body)
        sid = body['threadId']
        self.assertEqual(self.board.sessions[sid]['endpoint'], 'antigravity_cli')
        self.assertEqual(body['dispatch_source']['source_session_id'], ROOT)
        self.assertEqual(provenance.load_session_dispatch_sources(self.board)[sid], SOURCE)

    def test_antigravity_app_override_carries_source_to_async_binding(self):
        handler = SimpleNamespace(server=self.board, send_json=Mock())
        def execute(job, **kwargs):
            self.assertEqual(antigravity.antigravity_launches(self.board)[job['launch_id']]['dispatch_source'], SOURCE)
            return {'ok': True, 'conversation_id': NATIVE}
        with (patch.object(antigravity, 'get_antigravity_transport_mode', return_value='cli'),
              patch.object(antigravity, 'direct_bridge_available', return_value=True),
              patch.object(antigravity, 'run_direct_agentapi_job', side_effect=execute),
              patch.object(antigravity, 'resolve_launch_references', return_value=[])):
            antigravity.AntigravityHandlers.handle_create_antigravity_session(handler,
                dict(prompt='task', chat=True, model='gemini-4-neon-medium', antigravity_transport='app',
                     _resolved_dispatch_source=SOURCE))
        status, body = handler.send_json.call_args.args
        self.assertEqual(status, 201, body)
        self.assertEqual(body['dispatch_source']['source_session_id'], ROOT)
        launch_id = body['launchId']
        sid = app._bind_antigravity_app_launch(self.board, launch_id, NATIVE, authoritative=True)
        self.assertIsNotNone(sid)
        self.assertEqual(provenance.load_session_dispatch_sources(self.board)[sid], SOURCE)
        self.assertEqual(app._bind_antigravity_app_launch(self.board, launch_id, NATIVE, authoritative=True), sid)

    def test_app_binding_provenance_failure_does_not_interrupt_binding(self):
        antigravity.antigravity_launches(self.board)[TARGET] = dict(cwd=str(self.folder), prompt='task',
                                                                  dispatch_source=SOURCE)
        with patch.object(app, 'set_session_dispatch_source', side_effect=OSError('disk full')):
            self.assertIsNotNone(app._bind_antigravity_app_launch(self.board, TARGET, NATIVE, authoritative=True))

    def test_codex_main_readonly_keeps_provider_profile_and_source(self):
        for supplied_model in ('aiden_gw/gpt-6.1-sol', None):
            with self.subTest(model=supplied_model):
                launch = Mock(board=self.board, payload=dict(prompt='task', projectId=ROOT, model=supplied_model,
                    model_provider='aiden_gw', codex_profile='test-profile', _resolved_dispatch_source=SOURCE))
                launch.images.return_value = []
                launch.prepare.return_value = str(self.folder)
                bridge = Mock(task_id=TARGET, start_error=None)
                self.board.available_models = Mock(side_effect=AssertionError('official catalog must not reject channel model'))
                with (patch.object(codex, 'AppServerBridge', return_value=bridge) as factory,
                      patch.object(codex, 'wait_for_bridge_thread_ready', return_value=True),
                      patch.object(codex, 'query_app_server', return_value=[{'roots': [{'path': str(self.folder)}]}]),
                      patch.object(codex, 'resolve_codex_profile', return_value={'model': 'gpt-6.2-sol', 'reasoning_effort': 'high'})):
                    dispatch.launch_codex_main_readonly(launch)
                self.assertEqual(factory.call_args.kwargs['model_provider'], 'aiden_gw')
                self.assertEqual(factory.call_args.kwargs['codex_profile'], 'test-profile')
                self.assertTrue(factory.call_args.kwargs['read_only'])
                self.assertEqual(self.board.sessions[TARGET]['provider'], 'codex')
                self.assertEqual(self.board.sessions[TARGET]['endpoint'], 'codex_cli')
                self.assertEqual(self.board.sessions[TARGET]['model'], supplied_model or 'gpt-6.2-sol')
                self.assertEqual(self.board.sessions[TARGET]['effort'], 'high')
                self.assertEqual(provenance.load_session_dispatch_sources(self.board)[TARGET], SOURCE)
                self.assertEqual(launch.respond.call_args.args[1]['dispatch_source']['source_session_id'], ROOT)
                bridge.proceed.set.assert_called_once()
        from tatai.web.handlers.worktree import WorktreeRequestError
        for key in ('model_provider', 'codex_profile'):
            launch.payload[key] = '../bad'
            with self.assertRaises(WorktreeRequestError):
                dispatch.launch_codex_main_readonly(launch)
            launch.payload[key] = 'valid'

    def test_schedule_launch_and_attach_are_schedule_owned_and_idempotent(self):
        cfg = teams.load_default_team_catalog()['presets'][2]
        self.board.sessions[ROOT] = {'session_id': ROOT, 'provider': 'codex', 'title': 'origin'}
        teams.enable_team_session(ROOT, cfg)
        teams.bind_worker_session(ROOT, '1-2', NATIVE, 'codex')
        job = dict(job_id='job-test', name='daily', created_by_session_id=NATIVE, target_kind='new_session')
        entry = SimpleNamespace(job=job, run={'request_id': 'launch_test'})
        engine = schedule_engine.ScheduleEngine(self.board, session_launcher=lambda board: SimpleNamespace())
        launch = Mock(reservation_id=TARGET)
        launch.run.return_value = 201, {'threadId': TARGET}
        with (patch.object(schedule_engine, 'WorktreeLaunch', return_value=launch),
              patch.object(engine, '_metadata'), patch.object(engine, '_attach_new_turn') as attach):
            engine._launch_session(entry, {'host': 'codex', 'cwd': str(self.folder)}, 'task', 10, {'kind': 'schedule_new'}, 'task')
        source = launch.payload['_resolved_dispatch_source']
        self.assertTrue(launch.payload['_dispatch_resolved'])
        self.assertEqual((source['kind'], source['source_session_id'], source['source_role_id'], source['schedule_job_id']),
                         ('schedule', ROOT, '1-2', 'job-test'))
        with (patch.object(engine, '_metadata'), patch.object(schedule_engine.turn_triggers, 'bind_turn_trigger_session'),
              patch.object(schedule_engine.turn_triggers, 'load_session_triggers', return_value={})):
            engine._attach_new_turn(entry, TARGET)
            before = provenance.load_session_dispatch_sources(self.board)[TARGET]
            engine._attach_new_turn(entry, TARGET)
            self.assertEqual(provenance.load_session_dispatch_sources(self.board)[TARGET], before)
        self.assertEqual(before['kind'], 'schedule')
