"""Exercise session capabilities and queued send-now through the real loopback HTTP handlers."""
from concurrent.futures import Future
from contextlib import ExitStack, closing
import http.client
import json
from pathlib import Path
from queue import Queue
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from app_server_bridge import AppServerBridge, BridgeError
import cli_continuations
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import dispatch, team_orchestrator, teams
from tatai.core.board import Board
from tatai.core.followup_state import enqueue_cli_followup
from tatai.hosts.antigravity import app as agy_app, state as agy_state
from tatai.hosts.codex import turns
from tatai.web import handler, routes
from tatai.web.handlers import codex as codex_handler, followups


class MidTurnHttpApiTests(unittest.TestCase):
    def setUp(self):
        self.contexts = ExitStack()
        self.addCleanup(self.contexts.close)
        data = Path(self.contexts.enter_context(tempfile.TemporaryDirectory()))
        self.contexts.enter_context(patch.multiple(
            paths, DATA_DIR=data, CREATED_THREADS_FILE=data / 'created-threads.json',
            ARCHIVED_FILE=data / 'archived.json', READ_MARKERS_FILE=data / 'read-markers.json',
            FOLLOWUP_REQUESTS_FILE=data / 'followup-requests.json', UPLOADS_DIR=data / 'uploads',
        ))
        self.contexts.enter_context(patch.multiple(session_hosts, DATA_DIR=data, DB=data / 'session-hosts.sqlite3'))
        self.board = Board(('127.0.0.1', 0), handler.Handler)
        self.addCleanup(self.board.server_close)
        self.port = self.board.server_address[1]
        self.contexts.enter_context(patch.object(paths, 'PORT', self.port))
        agy_state.set_antigravity_transport_mode('app', data)
        thread = threading.Thread(
            target=self.board.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True,
        )
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.board.shutdown)

    def call(self, path, payload=None):
        headers = {'Origin': f'http://127.0.0.1:{self.port}'}
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)) as conn:
            if payload is not None:
                headers['Content-Type'] = 'application/json'
            conn.request('GET' if payload is None else 'POST', path,
                         body=None if payload is None else json.dumps(payload), headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def session(self, provider, **fields):
        uid = uuid.uuid4()
        native = uid.hex[:24] if provider == 'trae' else str(uid)
        sid = session_hosts.register(provider, native)
        self.board.sessions[sid] = {
            'session_id': sid, 'native_session_id': native, 'provider': provider,
            'observed_by_board': True, 'status': 'running', 'title': provider,
            'updated_at': 10, 'turn_started_at': 10, **fields,
        }
        return sid

    def codex_bridge(self, sid, *, status='running'):
        bridge = AppServerBridge(sid, '原始任务', self.board.update_followup, paths.DATA_DIR / 'test.log')
        bridge.process = Mock()
        bridge.process.poll.return_value = None
        bridge.active_turn_id = 'turn_live' if status == 'running' else None
        self.board.followups[sid] = {'bridge': bridge, 'status': status, 'client_request_id': 'original_request'}
        return bridge

    def team(self, sid, *, status='running', mode='dynamic', phase='workers'):
        config = teams.daily_dev_preset()
        teams.enable_team_session(sid, config)
        teams.update_team_state(sid, status=status)
        stop = threading.Event()
        ctx = team_orchestrator._TeamRunContext(stop, mode, phase=phase)
        ctx.subtasks.append(team_orchestrator._SubtaskHandle('worker', {}, '现有工单', future=Future()))
        self.contexts.enter_context(patch.dict(team_orchestrator._active_runs, {sid: ctx}))
        if status == 'running':
            self.contexts.enter_context(patch.dict(team_orchestrator._active_stop_events, {sid: stop}))
        return ctx

    def queue_followup(self, sid, req_id, *, provider=None):
        provider = provider or self.board.sessions[sid]['provider']
        with self.board.lock:
            enqueue_cli_followup(self.board, sid, {
                'request_id': req_id, 'provider': provider, 'prompt': req_id,
                'clean_prompt': req_id, 'image_paths': [],
            })
            followup_outbox.upsert(req_id, sid, provider, req_id, state='queued')

    def send_now(self, sid, req_id):
        return self.call(f'/api/sessions/{sid}/followup', {'send_now': req_id})

    def assert_queue(self, sid, *request_ids):
        status, result = self.call(f'/api/sessions/{sid}/followup')
        self.assertEqual(status, 200, result)
        self.assertEqual([row['request_id'] for row in result['queued_messages']], list(request_ids))

    def capabilities(self):
        status, data = self.call('/api/sessions')
        self.assertEqual(status, 200, data)
        return {row['session_id']: row['supports_mid_turn_followup'] for row in data['sessions']}

    def assert_sent(self, response, req_id, *, mid_turn):
        status, body = response
        self.assertEqual(status, 200, body)
        self.assertEqual({k: body[k] for k in ('ok', 'promoted', 'dispatched', 'mid_turn', 'need_interrupt')},
                         dict(ok=True, promoted=req_id, dispatched=True, mid_turn=mid_turn, need_interrupt=False))
        self.assertNotIn(req_id, [item['request_id'] for item in body['queued_messages']])

    def test_session_capability_matrix(self):
        hosted = self.session('codex')
        self.codex_bridge(hosted)
        native_cli = self.session('codex', origin='cli', endpoint='codex_cli')
        starting = self.session('codex')
        self.codex_bridge(starting, status='starting')
        confirmation = self.session('codex')
        self.codex_bridge(confirmation)
        self.board.followups[confirmation]['confirmation_pending'] = True
        desktop = self.session('antigravity', origin='app', endpoint='antigravity_app')
        cli = self.session('antigravity', origin='cli', endpoint='antigravity_cli')
        cli_bridge = self.session('antigravity', origin='app', endpoint='antigravity_app')
        self.board.followups[cli_bridge] = {'status': 'running', 'transport': 'cli'}
        ide = self.session('antigravity', origin='app', endpoint='antigravity_app', sub_origin='ide')
        desktop_question = self.session('antigravity', desktop_awaiting_question=True)
        desktop_confirm = self.session('antigravity')
        self.board.followups[desktop_confirm] = {'status': 'running', 'transport': 'app_sidecar',
                                                  'confirmation_pending': True}
        expected = {
            hosted: True, native_cli: False, starting: False, confirmation: False,
            desktop: True, cli: False, cli_bridge: False, ide: False,
            desktop_question: False, desktop_confirm: False,
            self.session('claude'): False, self.session('trae'): False,
        }

        def ready(board, *, probe_direct):
            self.assertIs(board, self.board)
            self.assertTrue(probe_direct)
            self.assertFalse(board.lock._is_owned())
            return True

        with patch.object(routes, 'antigravity_mid_turn_bridge_ready', side_effect=ready) as preflight:
            self.assertEqual(self.capabilities(), expected)
            preflight.assert_called_once()
            self.assertTrue(routes.serialize_session_by_id(self.board, desktop)['supports_mid_turn_followup'])
        with patch.object(routes, 'antigravity_mid_turn_bridge_ready', return_value=False):
            self.assertFalse(self.capabilities()[desktop])
        agy_state.set_antigravity_transport_mode('cli')
        with patch.object(routes, 'antigravity_mid_turn_bridge_ready', return_value=True):
            self.assertFalse(self.capabilities()[desktop])

    def test_team_capability_matrix_and_disabled_team_projects_real_host(self):
        workers = self.session('codex')
        self.team(workers)
        coordinator = self.session('codex')
        ctx = self.team(coordinator, phase='coordinator')
        ctx.coordinator_busy = True
        ctx.coordinator_worker_sid = self.session('codex')
        ctx.mid_turn_inject_guard = team_orchestrator._MidTurnInjectionGuard()
        bridge = self.codex_bridge(ctx.coordinator_worker_sid)
        pipeline = self.session('codex')
        self.team(pipeline, mode='pipeline')
        paused = self.session('codex')
        self.team(paused, status='paused_checkpoint')
        disabled = self.session('claude', status='completed')
        cfg = teams.daily_dev_preset()
        teams.enable_team_session(disabled, cfg)
        disabled_target = self.session('codex')
        self.codex_bridge(disabled_target)
        teams.bind_worker_session(disabled, teams.coordinator_role_id(cfg), disabled_target, 'codex')
        self.assertTrue(teams.disable_team_session(disabled))

        capabilities = self.capabilities()
        self.assertEqual({sid: capabilities[sid] for sid in (workers, coordinator, pipeline, paused, disabled)},
                         {workers: True, coordinator: True, pipeline: False, paused: False, disabled: True})
        self.assertNotIn(disabled_target, capabilities)
        bridge.active_turn_id = None
        self.assertFalse(self.capabilities()[coordinator])
        self.board.sessions[ctx.coordinator_worker_sid]['provider'] = 'claude'
        self.assertFalse(self.capabilities()[coordinator])

    def test_codex_direct_send_preserves_original_turn_and_records_handoff(self):
        sid = self.session('codex', status='completed')
        child = str(uuid.uuid4())
        cli_continuations.bind_child(sid, 'codex', child)
        with patch.object(AppServerBridge, 'start'):
            bridge = turns.launch_codex_followup(
                self.board, sid, clean_prompt='原始任务', cwd=None, effort=None, image_paths=[],
                model=None, prompt='原始任务', read_only=False, request_id='original_request', stage=None,
            )
        bridge.process = Mock()
        bridge.process.poll.return_value = None
        bridge.active_turn_id = 'turn_live'
        self.board.followups[sid]['status'] = 'running'
        started_at = self.board.sessions[sid]['turn_started_at']
        self.queue_followup(sid, 'still_waiting')
        self.queue_followup(sid, 'direct_codex')

        def ack(message):
            self.assertFalse(self.board.lock._is_owned())
            self.assertEqual(message['method'], 'turn/steer')
            self.assertEqual(message['params']['expectedTurnId'], 'turn_live')
            bridge.handle_message({'id': message['id'], 'result': {'turnId': 'turn_live'}})

        with patch.object(bridge, 'send', side_effect=ack) as send:
            self.assert_sent(self.send_now(sid, 'direct_codex'), 'direct_codex', mid_turn=True)
            self.assertEqual(self.send_now(sid, 'direct_codex')[0], 409)
            send.assert_called_once()
        self.assert_queue(sid, 'still_waiting')
        state = self.board.followups[sid]
        self.assertEqual(state['client_request_id'], 'original_request')
        self.assertEqual(self.board.sessions[sid]['turn_started_at'], started_at)
        self.assertFalse(bridge.interrupt_requested.is_set())
        self.assertEqual(state['steered_request_ids'], ['direct_codex'])
        self.assertEqual(state['steered_prompts'], ['direct_codex'])
        self.assertEqual(followup_outbox.request_status(sid, 'direct_codex')['status'], 'delivered')
        with patch.object(followup_outbox, 'sync_from_followup') as settle, \
                patch.object(cli_continuations, 'record_completed_cli_turn') as handoff:
            bridge.on_complete(bridge)
        settle.assert_called_once_with(sid, 'direct_codex', status='completed')
        handoff.assert_called_once_with(sid, 'codex', prompt='原始任务\n\ndirect_codex', summary='', cli_id=child)

    def test_antigravity_and_team_direct_send_preserve_active_rounds(self):
        agy = self.session('antigravity')
        self.board.followups[agy] = {'status': 'running', 'transport': 'app_sidecar',
                                     'client_request_id': 'agy_original', 'sidecar_job_id': 'sc_original'}
        self.queue_followup(agy, 'agy_direct')

        def direct(job):
            self.assertFalse(self.board.lock._is_owned())
            self.assertTrue(job['mid_turn'])
            self.assertIn('<session-board-request>agy_direct</session-board-request>', job['prompt'])
            return {'ok': True}

        with patch.object(agy_app, 'direct_bridge_available', return_value=True), \
                patch.object(agy_app, 'run_direct_agentapi_job', side_effect=direct):
            self.assert_sent(self.send_now(agy, 'agy_direct'), 'agy_direct', mid_turn=True)
        state = self.board.followups[agy]
        self.assertEqual((state['client_request_id'], state['sidecar_job_id']), ('agy_original', 'sc_original'))
        self.assertEqual(state['mid_turn_request_ids'], ['agy_direct'])
        self.assertEqual(self.board.sessions[agy]['turn_started_at'], 10)

        team = self.session('codex')
        ctx = self.team(team)
        self.queue_followup(team, 'team_direct', provider='team')
        self.assert_sent(self.send_now(team, 'team_direct'), 'team_direct', mid_turn=True)
        self.assertEqual(ctx.mid_turn_inbox[0]['request_id'], 'team_direct')
        self.assertTrue(ctx.wakeup_event.is_set())
        self.assertFalse(ctx.stop_event.is_set())
        self.assertFalse(ctx.subtasks[0].cancel_event.is_set())

    def test_unsupported_or_blocked_returns_conflict_without_reordering(self):
        native = self.session('codex', origin='cli', endpoint='codex_cli')
        approved = self.session('codex', status='completed')
        self.board.followups[approved] = {'status': 'needs_approval'}
        confirmation = self.session('codex', status='completed')
        self.board.followups[confirmation] = {'status': 'completed', 'confirmation_pending': True}
        paused = self.session('codex', status='completed')
        self.team(paused, status='paused_checkpoint')
        cases = [(native, 'codex', '不支持运行中直接追问'), (approved, 'codex', '批准或确认'),
                 (confirmation, 'codex', '批准或确认'), (paused, 'team', '检查点')]
        for sid, provider, message in cases:
            with self.subTest(provider=provider, message=message):
                head_id = f'first_{sid}'
                request_id = f'next_{sid}'
                self.queue_followup(sid, head_id, provider=provider)
                self.queue_followup(sid, request_id, provider=provider)
                status, body = self.send_now(sid, request_id)
                self.assertEqual(status, 409, body)
                self.assertIn(message, body['error'])
                self.assertNotIn('need_interrupt', body)
                self.assert_queue(sid, head_id, request_id)
                self.assertEqual(followup_outbox.request_status(sid, request_id)['status'], 'queued')

    def test_worktree_conflict_turn_keeps_business_followups_queued(self):
        agy = self.session('antigravity', origin='app', endpoint='antigravity_app')
        self.board.followups[agy] = {
            'status': 'running', 'transport': 'app_sidecar', 'client_request_id': 'worktree_conflict_repair',
        }
        team = self.session('codex')
        ctx = self.team(team)
        teams.update_team_state(team, active_internal_worktree_task='resolve_conflict')

        with patch.object(agy_app, 'direct_bridge_available', return_value=True):
            capabilities = self.capabilities()
            for sid, provider in ((agy, 'antigravity'), (team, 'team')):
                with self.subTest(provider=provider):
                    self.assertFalse(capabilities[sid])
                    request_id = f'{provider}_user_followup'
                    self.queue_followup(sid, request_id, provider=provider)
                    status, body = self.send_now(sid, request_id)
                    self.assertEqual(status, 409, body)
                    self.assert_queue(sid, request_id)
        self.assertFalse(ctx.mid_turn_inbox)
        self.assertFalse(ctx.stop_event.is_set())

    def test_finished_worktree_conflict_allows_send_now_in_new_desktop_turn(self):
        sid = self.session('antigravity', origin='app', endpoint='antigravity_app')
        receipt = {'status': 'completed', 'transport': 'app_sidecar', 'client_request_id': 'worktree_conflict_old'}
        self.board.followups[sid] = dict(receipt)
        self.queue_followup(sid, 'new_desktop_followup')

        with patch.object(agy_app, 'direct_bridge_available', return_value=True), \
                patch.object(agy_app, 'run_direct_agentapi_job', return_value={'ok': True}) as send:
            with self.subTest(endpoint='sessions'):
                self.assertTrue(self.capabilities()[sid])
            with self.subTest(endpoint='send_now'):
                self.assert_sent(self.send_now(sid, 'new_desktop_followup'), 'new_desktop_followup', mid_turn=True)
                send.assert_called_once()
        self.assertEqual(self.board.followups[sid], receipt)
        self.assertEqual(self.board.sessions[sid]['status'], 'running')

    def test_persisted_worktree_conflict_blocks_send_now_without_in_memory_followup(self):
        repo = paths.DATA_DIR / 'repo'
        checkout = paths.DATA_DIR / 'checkout'
        checkout.mkdir()
        sid = self.session('antigravity', origin='app', endpoint='antigravity_app', cwd=str(checkout))
        self.board.worktree_store.create_worktree(
            'checkout_reservation', repo_root=str(repo), worktree_path=str(checkout),
            branch_name='tower/test-conflict', base_ref='main', base_commit='a' * 40,
            host='antigravity', managed_by_tower=True, status='active',
            meta={
                'bound_session_id': sid,
                'conflict_activity_guard': {
                    'active': True, 'request_id': 'worktree_conflict_active', 'started_at': 9,
                    'baseline': {'last_activity_at': 8},
                },
            },
        )
        self.queue_followup(sid, 'queued_after_restart')
        self.assertEqual(self.board.followups, {})

        with patch.object(agy_app, 'direct_bridge_available', return_value=True), \
                patch.object(agy_app, 'run_direct_agentapi_job', return_value={'ok': True}) as send:
            with self.subTest(endpoint='sessions'):
                self.assertFalse(self.capabilities()[sid])
            with self.subTest(endpoint='send_now'):
                status, body = self.send_now(sid, 'queued_after_restart')
                self.assertEqual(status, 409, body)
                send.assert_not_called()
                self.assert_queue(sid, 'queued_after_restart')

            with self.subTest(endpoint='send_now', routed_to_coordinator=True):
                target = self.session('antigravity', origin='app', endpoint='antigravity_app')
                config = teams.daily_dev_preset()
                teams.enable_team_session(sid, config)
                teams.bind_worker_session(sid, teams.coordinator_role_id(config), target, 'antigravity')
                self.assertTrue(teams.disable_team_session(sid))
                self.queue_followup(target, 'queued_on_coordinator')

                self.assertFalse(self.capabilities()[sid])
                status, body = self.send_now(sid, 'queued_on_coordinator')
                self.assertEqual(status, 409, body)
                send.assert_not_called()
                self.assert_queue(target, 'queued_on_coordinator')

    def test_native_antigravity_updates_waiting_head_and_accepts_next_turn(self):
        sid = self.session('antigravity', origin='app', endpoint='antigravity_app')
        path = f'/api/sessions/{sid}/followup'
        with patch.object(followups, 'direct_bridge_available', return_value=True), \
                patch.object(agy_app, 'direct_bridge_available', return_value=True), \
                patch.object(agy_app, 'run_direct_agentapi_job', return_value={'ok': True}), \
                patch.object(followups, 'start_direct_antigravity_send') as start:
            for request_id, prompt in [('first_mid', '第一条'), ('second_mid', '第二条')]:
                status, body = self.call(path, {'prompt': prompt, 'client_request_id': request_id})
                self.assertEqual(status, 202, body)
                self.assertTrue(body['queued'])
                self.assertEqual(body['followup']['status'], 'waiting_session')
                self.assertEqual(body['followup']['client_request_id'], 'first_mid')

            self.assert_sent(self.send_now(sid, 'first_mid'), 'first_mid', mid_turn=True)
            waiting = self.board.followups[sid]
            self.assertEqual(waiting['client_request_id'], 'second_mid')
            self.assertEqual(waiting['original_prompt'], '第二条')
            self.assertEqual(waiting['image_paths'], [])
            self.assertNotIn('mid_turn_request_ids', waiting)
            self.assertGreater(self.board.sessions[sid]['mid_turn_sent_at'], 10)
            self.assertEqual(self.board.sessions[sid]['turn_started_at'], 10)
            self.assert_queue(sid, 'second_mid')

            self.assert_sent(self.send_now(sid, 'second_mid'), 'second_mid', mid_turn=True)
            self.assertNotIn(sid, self.board.followups)
            self.assert_queue(sid)
            self.board.sessions[sid]['status'] = 'completed'

            status, body = self.call(path, {'prompt': '下一轮', 'client_request_id': 'next_round'})
            self.assertEqual(status, 202, body)
            self.assertFalse(body['queued'])
            self.assertEqual(body['followup']['status'], 'starting')
            self.assertEqual(start.call_args.kwargs['request_id'], 'next_round')

    def test_stopped_antigravity_send_now_accepts_disconnected_sidecar_queue(self):
        sid = self.session('antigravity', origin='app', endpoint='antigravity_app')
        request_id = 'sidecar_waiting'
        with patch.object(followups, 'direct_bridge_available', return_value=False), \
                patch.object(agy_app, 'direct_bridge_available', return_value=False), \
                patch.object(agy_app, 'wake_antigravity_app_async') as wake:
            status, body = self.call(f'/api/sessions/{sid}/followup', {
                'prompt': '恢复后继续', 'client_request_id': request_id,
            })
            self.assertEqual(status, 202, body)
            self.assertTrue(body['queued'])
            with self.board.lock:
                self.board.sessions[sid]['status'] = 'stopped'
            response = self.send_now(sid, request_id)
            self.assert_sent(response, request_id, mid_turn=False)
            wake.assert_called_once()
        public = response[1]['followup']
        self.assertEqual(public['status'], 'waiting_relay')
        self.assertEqual(public['client_request_id'], request_id)
        self.assertEqual(followup_outbox.request_status(sid, request_id)['status'], 'queued')
        self.assert_queue(sid)
        sidecar = agy_state.antigravity_sidecar(self.board)
        self.assertFalse(sidecar.is_connected())
        self.assertEqual(sidecar.jobs[public['sidecar_job_id']]['request_id'], request_id)

    def test_session_question_projection_can_hide_an_otherwise_steerable_bridge(self):
        sid = self.session('codex')
        bridge = self.codex_bridge(sid)
        bridge._pending_question = {'id': 'async_question', 'kind': 'async', 'questions': []}
        self.assertTrue(bridge.can_steer())
        self.assertFalse(self.capabilities()[sid])
        summary = routes.serialize_session_by_id(self.board, sid)
        self.assertTrue(summary['needs_input'])
        self.assertFalse(summary['supports_mid_turn_followup'])

    def test_pending_approvals_and_questions_block_send_now(self):
        agy = self.session('antigravity', origin='app', endpoint='antigravity_app')
        waits = agy_state.antigravity_waits(self.board)
        team = self.session('codex')
        ctx = self.team(team)
        worker = self.session('codex')
        bridge = self.codex_bridge(worker)
        ctx.subtasks[0].worker_sid = worker
        teams.update_team_state(team, active_roles=[{'role_id': 'researcher', 'worker_sid': worker}])
        codex = self.session('codex')
        self.codex_bridge(codex)
        self.queue_followup(agy, 'agy_first')
        self.queue_followup(agy, 'agy_next')
        self.queue_followup(team, 'team_first', provider='team')
        self.queue_followup(team, 'team_next', provider='team')
        self.queue_followup(codex, 'codex_first')
        self.queue_followup(codex, 'codex_next')

        def assert_blocked(sid, prefix, hint):
            req_id = f'{prefix}_next'
            self.assertFalse(self.capabilities()[sid])
            status, body = self.send_now(sid, req_id)
            self.assertEqual(status, 409, body)
            self.assertIn(hint, body['error'])
            self.assert_queue(sid, f'{prefix}_first', req_id)
            self.assertEqual(followup_outbox.request_status(sid, req_id)['status'], 'queued')

        with patch.object(routes, 'antigravity_mid_turn_bridge_ready', return_value=True), \
                patch.object(followups, 'antigravity_mid_turn_bridge_ready', return_value=True):
            initial = self.capabilities()
            self.assertTrue(all(initial[sid] for sid in (agy, team, codex)))
            for kind, hint in [('question', '等待回答'), ('permission', '等待批准')]:
                with self.subTest(kind=kind):
                    ticket = waits.open(agy, kind, 30)
                    assert_blocked(agy, 'agy', hint)
                    waits.close(ticket['id'])
            with patch.dict(self.board.followups[codex], {'waiting_on_approval': True}):
                assert_blocked(codex, 'codex', '等待批准')
            for flag in ('needs_input', 'desktop_awaiting_question'):
                with self.subTest(flag=flag), patch.dict(self.board.sessions[codex], {flag: True}):
                    assert_blocked(codex, 'codex', '等待回答')
            with patch.object(bridge, '_open_approvals', {1: {}}):
                assert_blocked(team, 'team', '等待批准')
            with patch.object(bridge, '_pending_question', {'id': 'blocking', 'kind': 'blocking'}):
                assert_blocked(team, 'team', '等待回答')
            self.assertEqual(list(ctx.mid_turn_inbox), [])
            self.assertFalse(ctx.stop_event.is_set())

    def test_bridge_failure_retains_queue_and_blocks_concurrent_mutations(self):
        sid = self.session('codex')
        bridge = self.codex_bridge(sid)
        self.queue_followup(sid, 'waiting_head')
        self.queue_followup(sid, 'in_flight')
        entered, release = threading.Event(), threading.Event()
        result = Queue()

        def fail(_text, *, image_paths):
            entered.set()
            if not release.wait(4):
                raise AssertionError('test did not release the bridge')
            raise BridgeError('宿主拒绝直发')

        url = f'/api/sessions/{sid}/followup'
        with patch.object(bridge, 'steer', side_effect=fail) as steer:
            thread = threading.Thread(target=lambda: result.put(self.send_now(sid, 'in_flight')))
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.send_now(sid, 'in_flight')[0], 409)
                self.assertEqual(self.call(url, {'cancel': True, 'request_id': 'in_flight'})[0], 409)
                self.assertEqual(self.call(url, {'edit_queued': 'in_flight', 'prompt': '修改'})[0], 409)
                self.assert_queue(sid, 'waiting_head', 'in_flight')
            finally:
                release.set()
                thread.join(5)
            self.assertFalse(thread.is_alive())
            steer.assert_called_once()
        self.assertEqual(result.get_nowait(), (409, {'error': '宿主拒绝直发'}))
        self.assert_queue(sid, 'waiting_head', 'in_flight')
        self.assertFalse(self.board._mid_turn_followups)

    def test_completion_race_falls_back_to_one_normal_send(self):
        sid = self.session('codex')
        bridge = self.codex_bridge(sid)
        self.queue_followup(sid, 'waiting_head')
        self.queue_followup(sid, 'race_followup')

        def end_turn(_text, *, image_paths):
            with self.board.lock:
                self.board.sessions[sid]['status'] = 'completed'
                self.board.followups[sid]['status'] = 'completed'
            dispatch.dispatch_ready_cli_followups(self.board)
            raise BridgeError('当前回合已结束')

        with patch.object(bridge, 'steer', side_effect=end_turn), patch.object(AppServerBridge, 'start') as start:
            self.assert_sent(self.send_now(sid, 'race_followup'), 'race_followup', mid_turn=False)
            start.assert_called_once()
        self.assert_queue(sid, 'waiting_head')
        self.assertEqual(self.board.followups[sid]['client_request_id'], 'race_followup')

    def test_idle_and_stopped_residual_promote_and_start(self):
        for status in ('completed', 'idle', 'stopped', 'failed'):
            with self.subTest(status=status):
                sid = self.session('codex', status=status)
                req_id = f'explicit_{status}'
                self.queue_followup(sid, f'keep_{status}')
                self.queue_followup(sid, req_id)
                with patch.object(AppServerBridge, 'start') as start:
                    self.assert_sent(self.send_now(sid, req_id), req_id, mid_turn=False)
                    start.assert_called_once()
                self.assert_queue(sid, f'keep_{status}')
                self.assertEqual(self.board.followups[sid]['client_request_id'], req_id)

    def test_api_created_codex_thread_first_turn_send_now_triggers_mid_turn(self):
        workspace = paths.DATA_DIR / 'codex_workspace'
        workspace.mkdir()
        project_id = str(uuid.uuid4())
        created_sid = str(uuid.uuid4())
        created_bridges = []

        def fake_start(bridge):
            bridge.task_id = created_sid
            bridge.process = Mock()
            bridge.process.poll.return_value = None
            bridge.active_turn_id = 'turn_first'
            created_bridges.append(bridge)

        with (
            patch.object(codex_handler, 'query_app_server',
                         return_value=[{'name': 'codex_workspace', 'roots': [{'path': str(workspace)}]}]),
            patch.object(codex_handler.AppServerBridge, 'start', autospec=True, side_effect=fake_start),
            patch.object(codex_handler, 'wait_for_bridge_thread_ready', return_value=True),
        ):
            status, body = self.call('/api/threads', {
                'host': 'codex', 'projectId': project_id, 'prompt': '首轮任务',
            })
        self.assertEqual(status, 201, body)
        self.assertEqual(body['threadId'], created_sid)
        self.assertEqual(len(created_bridges), 1)
        bridge = created_bridges[0]
        raw_session = self.board.sessions[created_sid]
        self.assertEqual(raw_session.get('provider'), 'codex')
        self.assertEqual(raw_session.get('endpoint'), 'codex_cli')

        self.board.update_followup(created_sid, status='running')
        status, queued = self.call(f'/api/sessions/{created_sid}/followup', {
            'prompt': '首轮运行中直接追问', 'client_request_id': 'first_turn_direct',
        })
        self.assertEqual(status, 202, queued)
        self.assertTrue(queued['queued'])

        def ack(message):
            self.assertEqual(message['method'], 'turn/steer')
            self.assertEqual(message['params']['threadId'], created_sid)
            self.assertEqual(message['params']['expectedTurnId'], 'turn_first')
            bridge.handle_message({'id': message['id'], 'result': {'turnId': 'turn_first'}})

        with patch.object(bridge, 'send', side_effect=ack) as send:
            self.assert_sent(self.send_now(created_sid, 'first_turn_direct'), 'first_turn_direct', mid_turn=True)
            send.assert_called_once()
        self.assert_queue(created_sid)
        self.assertEqual(followup_outbox.request_status(created_sid, 'first_turn_direct')['status'], 'delivered')

    def test_legacy_codex_cli_session_missing_provider_supports_send_now_and_keeps_blocks(self):
        for label, extra in (('absent', {}), ('none', {'provider': None}), ('empty', {'provider': ''})):
            with self.subTest(missing_provider=label):
                sid = str(uuid.uuid4())
                self.board.sessions[sid] = {
                    'session_id': sid, 'observed_by_board': True, 'created_by_board': True,
                    'status': 'running', 'title': 'legacy codex', 'origin': 'board',
                    'endpoint': 'codex_cli', 'updated_at': 10, 'turn_started_at': 10, **extra,
                }
                bridge = self.codex_bridge(sid)
                req_id = f'legacy_direct_{label}'
                self.queue_followup(sid, req_id, provider='codex')

                def ack(message, target_bridge=bridge):
                    self.assertEqual(message['method'], 'turn/steer')
                    target_bridge.handle_message({'id': message['id'], 'result': {'turnId': 'turn_live'}})

                with patch.object(bridge, 'send', side_effect=ack) as send:
                    self.assert_sent(self.send_now(sid, req_id), req_id, mid_turn=True)
                    send.assert_called_once()

        # Legacy codex_cli row missing provider must still preserve approval/question rejections.
        blocked_sid = str(uuid.uuid4())
        self.board.sessions[blocked_sid] = {
            'session_id': blocked_sid, 'observed_by_board': True, 'created_by_board': True,
            'status': 'running', 'title': 'legacy blocked', 'origin': 'board',
            'endpoint': 'codex_cli', 'updated_at': 10, 'turn_started_at': 10,
        }
        blocked_bridge = self.codex_bridge(blocked_sid)
        self.queue_followup(blocked_sid, 'legacy_block_req', provider='codex')
        with patch.object(blocked_bridge, 'steer') as steer:
            for desc, target, patch_fields, hint in (
                ('waiting_on_approval', self.board.followups[blocked_sid], {'waiting_on_approval': True}, '等待批准'),
                ('confirmation_pending', self.board.followups[blocked_sid], {'confirmation_pending': True}, '批准或确认'),
                ('needs_approval', self.board.sessions[blocked_sid], {'needs_approval': True}, '等待批准'),
                ('needs_input', self.board.sessions[blocked_sid], {'needs_input': True}, '等待回答'),
                ('desktop_awaiting_question', self.board.sessions[blocked_sid], {'desktop_awaiting_question': True}, '等待回答'),
            ):
                with self.subTest(block=desc), patch.dict(target, patch_fields):
                    status, body = self.send_now(blocked_sid, 'legacy_block_req')
                    self.assertEqual(status, 409, body)
                    self.assertIn(hint, body['error'])
            with self.subTest(block='bridge_blocking_question'), \
                    patch.object(blocked_bridge, '_pending_question', {'id': 'q1', 'kind': 'blocking'}):
                status, body = self.send_now(blocked_sid, 'legacy_block_req')
                self.assertEqual(status, 409, body)
                self.assertIn('等待回答', body['error'])
            steer.assert_not_called()
        self.assert_queue(blocked_sid, 'legacy_block_req')

        # Missing provider without endpoint='codex_cli' must NOT fall back to codex.
        for endpoint in (None, 'codex_app'):
            with self.subTest(non_cli_endpoint=endpoint):
                other_sid = str(uuid.uuid4())
                row = {
                    'session_id': other_sid, 'observed_by_board': True,
                    'status': 'running', 'title': 'missing provider', 'updated_at': 10,
                }
                if endpoint is not None:
                    row['endpoint'] = endpoint
                self.board.sessions[other_sid] = row
                other_bridge = self.codex_bridge(other_sid)
                self.queue_followup(other_sid, 'non_cli_req', provider='codex')
                with patch.object(other_bridge, 'steer') as steer:
                    status, body = self.send_now(other_sid, 'non_cli_req')
                    self.assertEqual(status, 409, body)
                    self.assertIn('不支持运行中直接追问', body['error'])
                    steer.assert_not_called()
                self.assert_queue(other_sid, 'non_cli_req')


if __name__ == '__main__':
    unittest.main()
