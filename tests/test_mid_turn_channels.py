from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_server_bridge
from tatai.core import mid_turn, team_orchestrator, teams
from tatai.hosts.antigravity import app as agy_app, state as agy_state, watch as agy_watch


class CodexMidTurnTests(unittest.TestCase):
    def setUp(self):
        self.bridge = app_server_bridge.AppServerBridge('thread', 'original', Mock(), MagicMock())
        self.process = Mock()
        self.process.poll.return_value = None
        self.bridge.process = self.process
        self.bridge.active_turn_id = 'turn'

    def test_can_steer_only_while_turn_and_process_are_active(self):
        self.assertTrue(self.bridge.can_steer())
        self.bridge.interrupt_requested.set()
        self.assertFalse(self.bridge.can_steer())
        self.bridge.interrupt_requested.clear()
        self.bridge._pending_question = {'kind': 'blocking'}
        self.assertFalse(self.bridge.can_steer())
        self.bridge._pending_question = {'kind': 'async'}
        self.assertTrue(self.bridge.can_steer())
        self.bridge.waiting_on_approval = True
        self.assertFalse(self.bridge.can_steer())
        self.bridge.waiting_on_approval = False
        self.bridge._open_approvals[1] = {}
        self.assertFalse(self.bridge.can_steer())
        self.bridge._open_approvals.clear()
        self.bridge.completed = True
        self.assertFalse(self.bridge.can_steer())
        self.bridge.completed = False
        self.process.poll.return_value = 1
        self.assertFalse(self.bridge.can_steer())
        self.process.poll.return_value = None
        self.bridge.active_turn_id = None
        self.assertFalse(self.bridge.can_steer())

    def test_steer_waits_for_matching_success_with_existing_image_format(self):
        def respond(message):
            self.assertEqual(message['method'], 'turn/steer')
            self.assertEqual(message['params']['threadId'], 'thread')
            self.assertEqual(message['params']['expectedTurnId'], 'turn')
            content, = message['params']['input']
            self.assertEqual(content['type'], 'text')
            self.assertIn('请再看这张图', content['text'])
            self.assertIn('"path": "screenshots/sample.png"', content['text'])
            self.bridge.handle_message({'id': message['id'] + 1, 'result': {}})
            self.assertEqual(self.bridge.steered_prompts, [])
            self.bridge.handle_message({'id': message['id'], 'result': {'turnId': 'turn'}})

        with patch.object(self.bridge, 'send', side_effect=respond):
            result = self.bridge.steer('请再看这张图', [Path('screenshots/sample.png')])
        self.assertEqual(result, {'ok': True, 'turn_id': 'turn'})
        self.assertEqual(self.bridge.steered_prompts, ['请再看这张图'])
        self.assertEqual(self.bridge._pending_steers, {})
        self.assertFalse(self.bridge.completed)

    def test_steer_error_and_timeout_do_not_record_prompt(self):
        def respond(message):
            self.bridge.handle_message({'id': message['id'], 'error': {'message': 'turn mismatch'}})

        with patch.object(self.bridge, 'send', side_effect=respond):
            with self.assertRaisesRegex(app_server_bridge.BridgeError, 'turn mismatch'):
                self.bridge.steer('first')
        with patch.object(self.bridge, 'send') as ignored_send:
            with self.assertRaisesRegex(app_server_bridge.BridgeError, '响应超时'):
                self.bridge.steer('second', timeout=0)
        self.bridge.handle_message({'id': ignored_send.call_args.args[0]['id'], 'result': {}})
        self.assertEqual(self.bridge._pending_steers, {})
        self.assertEqual(self.bridge.steered_prompts, [])

    def test_process_exit_releases_waiting_steer(self):
        turn_ready = threading.Event()
        sent = threading.Event()
        self.bridge.process = None
        self.bridge.active_turn_id = None
        self.bridge.on_change.side_effect = lambda sid, **kw: turn_ready.set() if kw.get('turn_id') else None

        def request(method, params, timeout=60):
            return {'turn': {'id': 'turn'}} if method == 'turn/start' else {}

        def send(message):
            if message['method'] == 'turn/steer':
                sent.set()

        def receive(timeout):
            if not sent.wait(2):
                raise AssertionError('steer was never sent')
            self.process.poll.return_value = 1
            raise app_server_bridge.BridgeError('Codex App Server 已退出')

        with (
            patch.object(app_server_bridge, 'resolve_codex_cli', return_value='codex'),
            patch.object(app_server_bridge, 'resolve_model_provider_and_wire_model', return_value=(None, None)),
            patch.object(app_server_bridge.subprocess, 'Popen', return_value=self.process),
            patch.object(self.bridge, 'request', side_effect=request),
            patch.object(self.bridge, 'send', side_effect=send),
            patch.object(self.bridge, 'receive', side_effect=receive),
        ):
            runner = threading.Thread(target=self.bridge.run, daemon=True)
            runner.start()
            try:
                self.assertTrue(turn_ready.wait(2), self.bridge.on_change.call_args_list)
                with self.assertRaisesRegex(app_server_bridge.BridgeError, '进程已退出'):
                    self.bridge.steer('追问', timeout=3)
            finally:
                sent.set()
                runner.join(3)
        self.assertFalse(runner.is_alive())
        self.assertEqual(self.bridge._pending_steers, {})
        self.assertFalse(self.bridge.can_steer())

    def test_codex_capability_excludes_native_cli_and_board_starting(self):
        board = SimpleNamespace(
            sessions={'thread': {'provider': 'codex', 'origin': 'cli', 'status': 'running'}},
            followups={},
        )
        self.assertFalse(mid_turn.single_session_supports_mid_turn_followup(board, 'thread'))
        board.followups['thread'] = {'status': 'starting', 'bridge': self.bridge}
        self.assertFalse(mid_turn.codex_supports_mid_turn_followup(board, 'thread'))
        board.followups['thread']['status'] = 'running'
        self.assertTrue(mid_turn.single_session_supports_mid_turn_followup(board, 'thread'))
        board.followups['thread']['waiting_on_approval'] = True
        self.assertFalse(mid_turn.codex_supports_mid_turn_followup(board, 'thread'))

    def test_legacy_missing_provider_fallback_is_scoped_to_codex_cli(self):
        board = SimpleNamespace(
            sessions={},
            followups={'thread': {'status': 'running', 'bridge': self.bridge}},
        )
        for task in (
            {'endpoint': 'codex_cli', 'status': 'running'},
            {'provider': None, 'endpoint': 'codex_cli', 'status': 'running'},
            {'provider': '', 'endpoint': 'codex_cli', 'status': 'running'},
        ):
            with self.subTest(allowed=task):
                self.assertTrue(mid_turn.single_session_supports_mid_turn_followup(board, 'thread', task=task))
        for task in (
            {'endpoint': 'codex_cli', 'status': 'running', 'needs_approval': True},
            {'endpoint': 'codex_cli', 'status': 'running', 'needs_input': True},
            {'endpoint': 'codex_cli', 'status': 'running', 'desktop_awaiting_question': True},
            {'endpoint': 'codex_cli', 'status': 'running', 'stop_requested': True},
            {'endpoint': 'codex_app', 'status': 'running'},
            {'status': 'running'},
            {'provider': 'claude', 'endpoint': 'codex_cli', 'status': 'running'},
        ):
            with self.subTest(rejected=task):
                self.assertFalse(mid_turn.single_session_supports_mid_turn_followup(board, 'thread', task=task))


class AntigravityMidTurnTests(unittest.TestCase):
    def setUp(self):
        self.sid = 'agy-session'
        self.task = {
            'provider': 'antigravity', 'status': 'running', 'origin': 'app',
            'endpoint': 'antigravity_app', 'native_session_id': 'native', 'turn_started_at': 10,
            'updated_at': 10, 'last_activity_at': 10, 'last_event': 'background_wait',
        }
        self.primary = {
            'status': 'running', 'transport': 'app_sidecar', 'client_request_id': 'original',
            'sidecar_job_id': 'sc_original', 'submitted_at': 10, 'updated_at': 10,
        }
        self.board = SimpleNamespace(
            lock=threading.RLock(), events=threading.Condition(), event_seq=0,
            sessions={self.sid: self.task}, followups={self.sid: self.primary},
            antigravity_transcripts={}, excluded_sessions=set(), pending_cli_followups={},
        )
        self.spec = {'request_id': 'mid', 'prompt': '补充问题'}
        self._patch(agy_app, 'get_antigravity_transport_mode', return_value='app')
        self.outbox = self._patch(agy_app.followup_outbox, 'sync_from_followup')

    def _patch(self, target, attr, **kw):
        patcher = patch.object(target, attr, **kw)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_direct_success_updates_only_mid_turn_and_activity(self):
        before = dict(self.primary)
        self._patch(agy_app, 'direct_bridge_available', return_value=True)

        def send(job):
            self.assertFalse(self.board.lock._is_owned())
            self.assertTrue(job['mid_turn'])
            self.assertEqual(job['kind'], 'send_message')
            self.assertEqual(job['native_session_id'], 'native')
            return {'ok': True}

        run = self._patch(agy_app, 'run_direct_agentapi_job', side_effect=send)
        result = agy_app.send_antigravity_mid_turn_followup(self.board, self.sid, self.spec)
        self.assertEqual(result, {'ok': True, 'transport': 'direct', 'job_id': run.call_args.args[0]['job_id']})
        self.assertEqual({k: self.primary[k] for k in before}, before)
        self.assertEqual(self.primary['mid_turn_request_ids'], ['mid'])
        self.assertEqual(self.primary['mid_turn_sent_at'], self.task['updated_at'])
        self.assertEqual(self.task['last_activity_at'], self.task['updated_at'])
        self.assertEqual(self.task['turn_started_at'], 10)
        self.assertEqual(self.board.event_seq, 1)
        self.outbox.assert_called_once_with(self.sid, 'mid', status='running')

    def test_direct_rejection_leaves_original_and_queued_request_untouched(self):
        before = dict(self.primary)
        self._patch(agy_app, 'direct_bridge_available', return_value=True)
        self._patch(agy_app, 'run_direct_agentapi_job', return_value={'ok': False, 'stderr': 'send failed'})
        with self.assertRaisesRegex(RuntimeError, 'send failed'):
            agy_app.send_antigravity_mid_turn_followup(self.board, self.sid, self.spec)
        self.assertEqual(self.primary, before)
        self.assertEqual(self.task['turn_started_at'], 10)
        self.outbox.assert_not_called()
        self.assertEqual(self.board.event_seq, 0)

    def test_sidecar_enqueue_and_real_queue_completion_preserve_original_slot(self):
        sidecar = agy_app.antigravity_sidecar(self.board)
        self.assertIsNone(sidecar.poll(wait_seconds=0, supports_send_model=True))
        available = self._patch(agy_app, 'direct_bridge_available', return_value=True)
        before = dict(self.primary)
        result = agy_app.send_antigravity_mid_turn_followup(
            self.board, self.sid, {**self.spec, 'team_step_model': 'gemini-4-neon-high'},
        )
        available.assert_not_called()
        self.assertEqual(result['transport'], 'sidecar')
        polled = sidecar.poll(wait_seconds=0)
        self.assertEqual(polled['job_id'], result['job_id'])
        self.assertEqual(polled['model'], 'gemini-4-neon-high')
        self.assertEqual(polled['prompt'], self.spec['prompt'])
        self.assertEqual(self.primary, before)
        response = {'ok': True}
        job = sidecar.complete(result['job_id'], response)
        agy_app.apply_antigravity_job_result(self.board, job, response)
        self.assertEqual({k: self.primary[k] for k in before}, before)
        self.assertEqual(self.primary['mid_turn_request_ids'], ['mid'])
        self.assertEqual(self.task['turn_started_at'], 10)
        self.outbox.assert_called_once_with(self.sid, 'mid', status='running')

    def test_unsupported_model_falls_back_to_direct_without_model(self):
        sidecar = agy_app.antigravity_sidecar(self.board)
        sidecar.poll(wait_seconds=0)
        self._patch(agy_app, 'direct_bridge_available', return_value=True)
        send = self._patch(agy_app, 'run_direct_agentapi_job', return_value={'ok': True})
        result = agy_app.send_antigravity_mid_turn_followup(
            self.board, self.sid, {**self.spec, 'team_step_model': 'gemini-4-neon-high'})
        self.assertEqual(result['transport'], 'direct')
        self.assertNotIn('model', send.call_args.args[0])

    def test_unsupported_model_falls_back_to_plain_sidecar(self):
        sidecar = agy_app.antigravity_sidecar(self.board)
        sidecar.poll(wait_seconds=0)
        self._patch(agy_app, 'direct_bridge_available', return_value=False)
        result = agy_app.send_antigravity_mid_turn_followup(
            self.board, self.sid, {**self.spec, 'team_step_model': 'gemini-4-neon-high'})
        self.assertEqual(result['transport'], 'sidecar')
        self.assertNotIn('model', sidecar.poll(wait_seconds=0))

    def test_disconnected_sidecar_is_rejected(self):
        self._patch(agy_app, 'direct_bridge_available', return_value=False)
        with self.assertRaisesRegex(RuntimeError, '桌面桥接未连接'):
            agy_app.send_antigravity_mid_turn_followup(self.board, self.sid, self.spec)
        self.outbox.assert_not_called()

    def test_expired_sidecar_send_updates_only_its_outbox_row(self):
        sidecar = agy_app.antigravity_sidecar(self.board)
        self.assertIsNone(sidecar.poll(wait_seconds=0))
        self._patch(agy_app, 'direct_bridge_available', return_value=False)
        before = dict(self.primary)
        with patch.object(agy_app.time, 'time', return_value=100):
            agy_app.send_antigravity_mid_turn_followup(self.board, self.sid, self.spec)
        self.assertEqual(agy_app.expire_stale_sidecar_jobs(self.board, now=120), 1)
        self.assertEqual(self.primary, before)
        self.assertEqual(self.task['turn_started_at'], 10)
        self.outbox.assert_called_once_with(
            self.sid, 'mid', status='failed', error='Antigravity 投递失败：Antigravity 桌面桥接未接收任务',
        )

    def test_capability_uses_preflight_and_rejects_non_desktop_or_blocked_turns(self):
        probe = self._patch(agy_app, 'direct_bridge_available', side_effect=AssertionError('unexpected probe'))

        def supports(task=None, **kwargs):
            return mid_turn.antigravity_supports_mid_turn_followup(
                self.board, self.sid, task=task, **{'antigravity_mode': 'app', 'bridge_ready': True, **kwargs},
            )

        with self.board.lock:
            self.assertTrue(supports())
            self.assertFalse(supports(antigravity_mode='cli'))
            self.assertFalse(supports(bridge_ready=False))
            self.assertFalse(supports(bridge_ready=None))
            self.assertFalse(supports(transcript_path=Path('antigravity-ide') / 'turn.jsonl'))
            for change in (
                {'endpoint': 'antigravity_cli'}, {'sub_origin': 'ide'},
                {'desktop_awaiting_question': True}, {'stop_requested': True},
                {'last_event': 'board_stopped'}, {'status': 'completed'},
            ):
                with self.subTest(change=change):
                    self.assertFalse(supports({**self.task, **change}))
            for fstate in (
                {'status': 'starting', 'transport': 'app_sidecar'},
                {'status': 'waiting_relay', 'transport': 'app_sidecar'},
                {'status': 'running', 'bridge': object()},
            ):
                with self.subTest(fstate=fstate):
                    self.board.followups[self.sid] = fstate
                    self.assertFalse(supports())
        probe.assert_not_called()

    def test_watcher_waits_for_desktop_refresh_after_mid_turn_receipt(self):
        item = {'native_session_id': 'native', 'title': '任务', 'updated_at': 10, 'idle': True}
        self._patch(agy_watch.antigravity_sessions, 'discover_sessions', return_value=([item], set()))
        self._patch(agy_watch.session_hosts, 'register', return_value=self.sid)
        self._patch(agy_watch, 'persist_observed')
        self._patch(team_orchestrator, 'is_team_run_active', return_value=False)
        self.board.pending_cli_followups[self.sid] = [{'request_id': 'waiting'}]
        self.board.update_followup = Mock()
        self.primary['mid_turn_sent_at'] = 100

        with patch.object(agy_watch.time, 'time', return_value=107):
            self.assertEqual(agy_watch.sync_antigravity_sessions(self.board)[1], [])
        self.assertEqual(self.task['status'], 'running')
        self.assertEqual(self.task['turn_started_at'], 10)
        self.board.update_followup.assert_not_called()

        with patch.object(agy_watch.time, 'time', return_value=109):
            self.assertEqual(agy_watch.sync_antigravity_sessions(self.board)[1], [self.sid])
        self.assertEqual(self.task['status'], 'completed')
        self.board.update_followup.assert_called_once_with(self.sid, status='completed')

    def test_capability_rejects_pending_antigravity_questions_and_permissions(self):
        waits = agy_state.antigravity_waits(self.board)
        for kind in ('question', 'permission'):
            with self.subTest(kind=kind):
                ticket = waits.open(self.sid, kind, 30)
                self.assertFalse(mid_turn.antigravity_supports_mid_turn_followup(
                    self.board, self.sid, antigravity_mode='app', bridge_ready=True,
                ))
                waits.close(ticket['id'])
        self.assertTrue(mid_turn.antigravity_supports_mid_turn_followup(
            self.board, self.sid, antigravity_mode='app', bridge_ready=True,
        ))

    def test_native_desktop_grace_and_explicit_stop(self):
        self.board.followups.clear()
        with patch.object(agy_app.time, 'time', return_value=100):
            agy_app.apply_antigravity_job_result(
                self.board, {'kind': 'send_message', 'session_id': self.sid,
                             'mid_turn': True, 'request_id': 'mid'},
                {'ok': True},
            )
        self.assertEqual(self.task['mid_turn_sent_at'], 100)
        self.assertEqual(self.task['_mid_turn_request_id'], 'mid')
        self.assertEqual(self.board.followups, {})
        item = {'native_session_id': 'native', 'title': '任务', 'updated_at': 10, 'idle': True}
        self._patch(agy_watch.antigravity_sessions, 'discover_sessions', return_value=([item], set()))
        self._patch(agy_watch.session_hosts, 'register', return_value=self.sid)
        self._patch(agy_watch, 'persist_observed')
        self._patch(team_orchestrator, 'is_team_run_active', return_value=False)
        with patch.object(agy_watch.time, 'time', return_value=107):
            agy_watch.sync_antigravity_sessions(self.board)
            self.assertEqual(self.task['status'], 'running')
            self.board.antigravity_stop_requests = {self.sid: 107}
            agy_watch.sync_antigravity_sessions(self.board)
        self.assertEqual(self.task['status'], 'completed')


class SessionMidTurnCapabilityTests(unittest.TestCase):
    def test_disabled_team_without_task_uses_the_target_session(self):
        bridge = Mock(spec=app_server_bridge.AppServerBridge)
        bridge.can_steer.return_value = True
        board = SimpleNamespace(
            sessions={'root': {'provider': 'claude', 'needs_input': True}, 'worker': {'provider': 'codex'}},
            followups={'worker': {'status': 'running', 'bridge': bridge}},
        )
        with patch.object(teams, 'resolve_single_model_target', return_value='worker'):
            self.assertTrue(mid_turn.session_supports_mid_turn_followup(board, 'root'))
            for field in ('needs_input', 'desktop_awaiting_question'):
                with self.subTest(field=field), patch.dict(board.sessions['worker'], {field: True}):
                    self.assertFalse(mid_turn.session_supports_mid_turn_followup(board, 'root'))

    def test_claude_and_trae_are_unsupported(self):
        board = SimpleNamespace(sessions={}, followups={})
        for provider in ('claude', 'trae'):
            with self.subTest(provider=provider):
                task = {'provider': provider, 'status': 'running'}
                self.assertFalse(mid_turn.session_supports_mid_turn_followup(board, provider, task=task))

    def test_team_capability_takes_precedence_and_handles_missing_export(self):
        board = SimpleNamespace(sessions={'team': {'provider': 'claude', 'status': 'running'}})
        info = {'state': {'status': 'running'}}
        with patch.object(team_orchestrator, 'team_mid_turn_capability', return_value=True, create=True) as capability:
            self.assertTrue(mid_turn.session_supports_mid_turn_followup(
                board, 'team', team_info=info, antigravity_mode='app', antigravity_bridge_ready=True,
            ))
        capability.assert_called_once_with(
            board, 'team', team_info=info, antigravity_mode='app', antigravity_bridge_ready=True,
        )
        with patch.object(team_orchestrator, 'team_mid_turn_capability', None, create=True):
            self.assertFalse(mid_turn.session_supports_mid_turn_followup(board, 'team', team_info=info))
