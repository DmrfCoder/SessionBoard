"""Schedule runtime tests with real isolated storage and fake host/Feishu boundaries."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(1, str(ROOT / 'scripts'))

from tatai import paths
from tatai.core import permissions, schedule_engine as engine_mod, schedule_store as store, turn_triggers
from tatai.core.board import Board
from tatai.core.schedule_engine import ScheduleEngine
from tatai.web.handlers.worktree import business_session_unread


class FakeBoard:
    def __init__(self):
        self.lock = threading.RLock()
        self.sessions = {}
        self.followups = {}
        self.antigravity_transcripts = {}
        self.notices = []
        self.event_seq = 0
        self.permissions = permissions.PermissionSettings()
        self.permissions.update(tiers={'codex_cli': 'ask'}, configured=True)

    def feishu_service(self):
        return self

    def send_schedule_notice(self, job, run, **kwargs):
        self.notices.append((job, run, kwargs))
        return 'suppressed_quiet' if kwargs['quiet_silent'] else 'sent'

    def bump_event_seq(self):
        with self.lock:
            self.event_seq += 1

    def record_followup_request(self, sid, rid):
        pass


class ScheduleEngineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.use_patch(paths, 'DATA_DIR', self.data)
        self.use_patch(engine_mod, '_LOG', Mock())
        self.use_patch(engine_mod, 'bound_worktree', Mock(return_value=None))
        self.use_patch(engine_mod.teams, 'is_team_session', Mock(return_value=False))
        self.use_patch(engine_mod.teams, 'resolve_single_model_target', Mock(return_value=None))
        self.use_patch(engine_mod.team_orchestrator, 'is_team_run_active', Mock(return_value=False))
        self.use_patch(engine_mod.followup_outbox, 'request_status', Mock(return_value=None))
        self.board = FakeBoard()
        self.wall = datetime(2026, 1, 1, 23, tzinfo=timezone.utc).timestamp()
        self.mono = 1000.
        self.dispatched = []
        self.dispatch_event = threading.Event()
        self.engine = self.make_engine()

    def use_patch(self, obj, name, value):
        patcher = patch.object(obj, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def make_engine(self, **kwargs):
        options = {
            'tick_seconds': 0.02, 'turn_timeout_seconds': 60, 'clock': lambda: self.wall,
            'monotonic': lambda: self.mono, 'followup_dispatcher': self.dispatch_followup,
        }
        options.update(kwargs)
        engine = ScheduleEngine(self.board, **options)
        self.board.schedule_engine = engine
        self.addCleanup(engine.stop)
        return engine

    def session(self, sid='s-1', *, provider='codex', status='completed', **fields):
        with self.board.lock:
            self.board.sessions[sid] = {'session_id': sid, 'provider': provider, 'status': status, **fields}

    def dispatch_followup(self, board, sid, spec):
        with board.lock:
            board.followups[sid] = {
                'client_request_id': spec['request_id'], 'status': 'running',
                'provider': spec['provider'], 'bridge': SimpleNamespace(latest_text='本轮真实回复'),
            }
        self.dispatched.append((sid, spec))
        self.dispatch_event.set()

    def complete(self, sid='s-1', **values):
        with self.board.lock:
            self.board.followups[sid].update(status='completed', **values)
            self.board.sessions[sid].update(status='completed', completed_at=self.wall)

    def job(self, **fields):
        payload = {
            'name': '巡检', 'schedule_kind': 'once', 'delay_seconds': 30, 'timezone': 'UTC',
            'target_kind': 'session_followup', 'target_config': {'session_id': 's-1', 'prompt': '分析本轮数据'},
        }
        payload.update(fields)
        if payload['schedule_kind'] != 'once':
            payload.pop('delay_seconds')
        return store.create_job(payload, now=self.wall)

    def script_job(self, content='print("hello")\n', *, script_type='py', target=None, **fields):
        config = {'script_type': script_type, 'script_content': content, **(target or {})}
        return self.job(target_kind='script_check', target_config=config, **fields)

    def until(self, check):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            result = check()
            if result:
                return result
            threading.Event().wait(0.01)
        self.fail('调度器未达到预期状态')

    def settled(self, run):
        run_id = run['run_id']

        def check():
            current = store.get_run(run_id)
            return current if current['status'] != 'running' and current['notify_status'] is not None else None

        return self.until(check)

    def test_wake_delay_from_clock_jump_and_monotonic_deadline(self):
        self.session()
        self.job()
        self.wall += 90
        self.mono += 1
        self.assertEqual(self.engine.tick_once(), [])
        self.assertEqual(store.list_runs(), [])
        self.wall += 9
        self.mono += 9
        self.assertEqual(self.engine.tick_once(), [])
        self.wall += 1
        self.mono += 1
        run, = self.engine.tick_once()
        self.assertEqual(run['trigger_source'], 'misfire')
        self.assertTrue(self.dispatch_event.wait(2))
        self.complete()
        self.assertEqual(self.settled(run)['status'], 'succeeded')

    def test_tick_bypass_does_not_delay_manual_or_repeated_due_job(self):
        self.session()
        job = self.job()
        self.wall += 100
        self.mono += 1
        self.assertEqual(self.engine.tick_once(), [])
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.engine.tick_once(bypass_wake_delay=True), range(8)))
        runs = [run for result in results for run in result]
        self.assertEqual(len(runs), 1)
        self.assertTrue(self.dispatch_event.wait(2))
        self.complete()
        self.settled(runs[0])
        self.assertEqual(len(self.dispatched), 1)
        self.assertEqual(len(store.list_runs(job['job_id'])), 1)
        self.dispatch_event.clear()
        manual = self.engine.trigger_now(job['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        self.complete()
        self.assertEqual(self.settled(manual)['trigger_source'], 'manual')

    def test_notify_changed_wakes_background_poll_before_next_interval(self):
        self.session()
        engine = self.make_engine(tick_seconds=30)
        first_tick = threading.Event()
        real_tick = engine.tick_once

        def tick(*args, **kwargs):
            result = real_tick(*args, **kwargs)
            first_tick.set()
            return result

        engine.tick_once = tick
        engine.start()
        self.assertTrue(first_tick.wait(2))
        job = self.job()
        self.wall += 30
        self.mono += 30
        engine.notify_changed()
        self.assertTrue(self.dispatch_event.wait(2))
        self.complete()
        self.settled(store.list_runs(job['job_id'])[0])

    def test_followup_finishes_only_after_true_terminal_with_scope_and_summary(self):
        self.session()
        job = self.job()
        run = self.engine.trigger_now(job['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        _, spec = self.dispatched[0]
        self.assertIn(f'<tower-schedule-run job_id="{job["job_id"]}" run_id="{run["run_id"]}" spawn_depth="0" '
                      f'root_run_id="{run["run_id"]}" job_kind="schedule"', spec['prompt'])
        self.assertEqual(store.get_run(run['run_id'])['status'], 'running')
        self.assertEqual(len(self.board.notices), 0)
        self.assertTrue(self.engine.is_session_scheduled_active('s-1'))
        self.assertTrue(permissions.is_scheduled_turn_active(self.board, 's-1'))
        self.assertEqual(permissions.effective_tier(self.board, 's-1', endpoint='codex_cli'), 'turbo')
        self.assertEqual(permissions.effective_tier(self.board, 's-1', endpoint='trae'), 'host')
        with self.board.lock:
            self.board.followups['s-1']['guest_tool_policy'] = 'owner_approval'
        self.assertEqual(permissions.effective_tier(self.board, 's-1', endpoint='codex_cli'), 'ask')
        with self.board.lock:
            self.board.followups['s-1'].pop('guest_tool_policy')
        self.complete()
        final = self.settled(run)
        self.assertEqual((final['status'], final['summary'], final['target_session_id'], final['notify_status']),
                         ('succeeded', '本轮真实回复', 's-1', 'sent'))
        self.assertFalse(permissions.is_scheduled_turn_active(self.board, 's-1'))
        self.assertEqual(permissions.effective_tier(self.board, 's-1', endpoint='codex_cli'), 'ask')
        self.assertTrue(self.board.notices[0][2]['target_url'].endswith('?task=s-1'))
        self.assertGreater(self.board.event_seq, 0)

    def test_queued_target_waits_for_idle_and_skip_target_does_not_dispatch(self):
        self.session(status='running')
        queued = self.engine.trigger_now(self.job()['job_id'])
        skipped = self.engine.trigger_now(self.job(overlap_policy='skip')['job_id'])
        self.assertEqual(self.settled(skipped)['status'], 'skipped')
        self.assertFalse(self.engine.is_session_scheduled_active('s-1'))
        self.assertFalse(self.dispatch_event.is_set())
        self.session()
        self.assertTrue(self.dispatch_event.wait(2))
        self.complete()
        self.assertEqual(self.settled(queued)['status'], 'succeeded')

    def test_next_user_turn_does_not_inherit_tier_or_its_result(self):
        self.session()
        run = self.engine.trigger_now(self.job()['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        rid = store.get_run(run['run_id'])['request_id']
        self.use_patch(engine_mod.transcripts, 'read_transcript', Mock(return_value={'messages': [
            {'role': 'user', 'request_id': rid},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '定时回合回复'},
            {'role': 'user', 'request_id': 'interactive'},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '后续回合回复'},
        ]}))
        with self.board.lock:
            self.board.followups['s-1'] = {'status': 'running', 'client_request_id': 'interactive'}
            self.board.sessions['s-1']['status'] = 'running'
        self.assertEqual(permissions.effective_tier(self.board, 's-1', endpoint='codex_cli'), 'ask')
        self.assertEqual(self.settled(run)['summary'], '定时回合回复')

    def test_cancellation_interrupts_only_owned_turn_and_queued_can_cancel(self):
        self.session(status='running')
        queued = self.engine.trigger_now(self.job()['job_id'])
        self.engine.cancel_run(queued['run_id'])
        self.assertEqual(self.settled(queued)['status'], 'canceled')
        self.assertFalse(self.dispatch_event.is_set())
        self.session()
        run = self.engine.trigger_now(self.job()['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        interrupt = Mock(return_value=True)
        with self.board.lock:
            self.board.followups['s-1']['bridge'].interrupt = interrupt
        self.engine.cancel_run(run['run_id'])
        self.assertEqual(self.settled(run)['status'], 'canceled')
        interrupt.assert_called_once()
        self.assertEqual(self.engine.cancel_run(run['run_id'])['status'], 'canceled')

    def test_worktree_restore_failure_auto_pauses_and_notifies(self):
        self.session()
        record = {'managed_by_tower': True, 'status': 'cleaned', 'worktree_path': str(self.data / 'removed')}
        engine_mod.bound_worktree.return_value = record
        restore = self.use_patch(engine_mod, 'restore_cleaned_worktree_cwd', Mock(return_value=False))
        job = self.job(max_consecutive_failures=2)
        first = self.settled(self.engine.trigger_now(job['job_id']))
        self.assertEqual(first['status'], 'failed')
        self.assertIn('Worktree', first['error'])
        final = self.settled(self.engine.trigger_now(job['job_id']))
        self.assertEqual(final['status'], 'failed')
        self.assertEqual(store.get_job(job['job_id'])['status'], 'paused_error')
        notice_job, _, opts = self.board.notices[-1]
        self.assertEqual(notice_job['status'], 'paused_error')
        self.assertTrue(opts['auto_paused'])
        self.assertTrue(opts['target_url'].endswith('?task=s-1'))
        self.assertEqual(restore.call_count, 2)
        self.assertFalse(self.dispatch_event.is_set())

    def test_worktree_restores_before_followup_and_trae_is_rejected(self):
        self.session()
        record = {'managed_by_tower': True, 'status': 'cleaned', 'worktree_path': str(self.data / 'removed')}
        engine_mod.bound_worktree.return_value = record
        restore = self.use_patch(engine_mod, 'restore_cleaned_worktree_cwd', Mock(return_value=True))
        run = self.engine.trigger_now(self.job()['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        restore.assert_called_once_with(self.board, 's-1', record=record)
        self.complete()
        self.settled(run)
        self.session(provider='trae')
        result = self.settled(self.engine.trigger_now(self.job()['job_id']))
        self.assertEqual(result['status'], 'failed')
        self.assertIn('TRAE', result['error'])
        self.assertEqual(len(self.dispatched), 1)

    def test_default_host_dispatch_selects_cli_and_antigravity_sidecar(self):
        engine = self.make_engine(followup_dispatcher=None)
        outbox = self.use_patch(engine_mod.followup_outbox, 'upsert', Mock())
        cli = self.use_patch(engine_mod.dispatch, 'launch_cli_followup_spec', Mock(side_effect=self.dispatch_followup))
        sidecar = self.use_patch(engine_mod.dispatch, 'dispatch_antigravity_sidecar_followup',
                                 Mock(side_effect=self.dispatch_followup))
        transport = self.use_patch(engine_mod, 'effective_antigravity_transport', Mock(return_value='app'))
        for provider in ('codex', 'claude', 'antigravity'):
            self.session(provider=provider)
            self.dispatch_event.clear()
            run = engine.trigger_now(self.job()['job_id'])
            self.assertTrue(self.dispatch_event.wait(2))
            self.complete()
            self.settled(run)
        self.assertEqual(cli.call_count, 2)
        sidecar.assert_called_once()
        transport.assert_called_once()
        self.assertTrue(sidecar.call_args.args[2]['raw_prompt'].endswith('</tower-schedule-run>'))
        self.assertEqual(sidecar.call_args.args[2]['transport'], 'app_sidecar')
        outbox.assert_not_called()
        for _, spec in self.dispatched:
            rid = spec['request_id']
            self.assertIn(f'<session-board-request>{rid}</session-board-request>', spec['prompt'])
            self.assertEqual(turn_triggers.load_session_triggers('s-1', [rid])[rid], spec['system_trigger'])
            self.assertEqual(spec['clean_prompt'], '分析本轮数据')
        self.assertTrue(self.board.followups['s-1']['suppress_outbox'])

    def test_team_followup_waits_while_checkpoint_or_run_is_live(self):
        self.session()
        engine_mod.teams.is_team_session.return_value = True
        team_state = {'status': 'running'}
        self.use_patch(engine_mod.teams, 'get_team_session', Mock(return_value={'state': team_state}))

        def start(board, sid, **kwargs):
            with board.lock:
                board.followups[sid] = {'client_request_id': kwargs['request_id'], 'status': 'running', 'team_turn': True}
            self.dispatch_event.set()
            return kwargs['request_id']

        starter = self.use_patch(engine_mod.team_orchestrator, 'start_team_turn', Mock(side_effect=start))
        run = self.engine.trigger_now(self.job()['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        self.assertTrue(starter.call_args.kwargs['require_idle'])
        trigger = starter.call_args.kwargs['system_trigger']
        self.assertEqual(trigger['kind'], 'schedule')
        self.assertEqual(turn_triggers.load_session_triggers('s-1')[starter.call_args.kwargs['request_id']], trigger)
        team_state['status'] = 'paused_checkpoint'
        self.complete()
        self.assertEqual(self.engine._turn_result(SimpleNamespace(run=store.get_run(run['run_id']))), (None, True))
        self.use_patch(engine_mod.transcripts, 'read_transcript', Mock(return_value={'messages': [
            turn_triggers.make_system_trigger_message(trigger, request_id='host-alias'),
            {'role': 'assistant', 'text': '阶段内容', 'team_meta': {'is_intermediate': True}},
            {'role': 'assistant', 'text': '编队最终总结'},
            turn_triggers.make_system_trigger_message(
                turn_triggers.build_schedule_trigger({'name': '另一轮'}, {'run_id': 'next-run'}, prompt='后续任务'),
            ),
            {'role': 'assistant', 'text': '另一轮总结'},
        ]}))
        team_state['status'] = 'idle'
        self.assertEqual(self.settled(run)['summary'], '编队最终总结')

    def test_new_session_uses_worktree_launch_direct_and_scoped_turbo(self):
        launches = []
        board = self.board
        owner = self

        class Handler:
            def launch_thread(self, payload, *, launch):
                launches.append(payload)
                owner.assertTrue(self.current_principal().authenticated)
                owner.assertEqual(self.current_principal().kind, 'local_tool')
                owner.assertEqual(board.permissions.effective_tier_for('codex_cli'), 'turbo')
                owner.assertEqual(board.permissions.effective_tier_for('trae'), 'host')
                owner.session()
                with board.lock:
                    board.followups['s-1'] = {'status': 'running', 'bridge': SimpleNamespace(latest_agent_text='新建结果')}
                launch.respond(201, {'threadId': 's-1'})
                owner.dispatch_event.set()

        self.use_patch(engine_mod.WorktreeLaunch, 'bind', Mock(return_value=False))
        from tatai.web import routes
        self.use_patch(routes, '_with_session_summary', Mock())
        engine = self.make_engine(session_launcher=lambda _board: Handler())
        refs = ['aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee']
        job = self.job(target_kind='new_session', target_config={
            'host': 'codex', 'cwd': str(self.data), 'prompt': '开始', 'model': 'test',
            'effort': 'high', 'referenced_sessions': refs,
        })
        run = engine.trigger_now(job['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        self.until(lambda: store.get_run(run['run_id'])['target_session_id'])
        self.assertEqual(self.board.permissions.effective_tier_for('codex_cli'), 'ask')
        self.assertEqual(launches[0]['worktree_mode'], 'direct')
        self.assertEqual(launches[0]['folderPath'], str(self.data))
        self.assertEqual(launches[0]['referenced_sessions'], refs)
        self.assertEqual((launches[0]['model'], launches[0]['effort']), ('test', 'high'))
        rid = store.get_run(run['run_id'])['request_id']
        self.assertEqual(launches[0]['client_request_id'], rid)
        self.assertIn(f'<session-board-request>{rid}</session-board-request>', launches[0]['prompt'])
        trigger = turn_triggers.load_session_triggers('s-1')[rid]
        self.assertEqual((trigger['kind'], trigger['prompt'], trigger['show_preview']), ('schedule_new', '开始', True))
        self.assertEqual(turn_triggers.load_session_triggers('', [rid]), {})
        self.complete()
        self.assertEqual(self.settled(run)['summary'], '新建结果')

    def test_new_team_template_and_pending_antigravity_launch(self):
        self.use_patch(engine_mod.teams, 'load_catalog', Mock(return_value={'presets': [{'id': 'team-1', 'roles': []}]}))
        launch = Mock()
        launch.reservation_id = 'launch-id'
        launch.run.return_value = 201, {'pending': True, 'launchId': 'launch-id'}
        factory = self.use_patch(engine_mod, 'WorktreeLaunch', Mock(return_value=launch))
        new = self.make_engine(session_launcher=lambda _board: SimpleNamespace())
        job = self.job(target_kind='new_session', target_config={
            'host': 'antigravity', 'cwd': str(self.data), 'prompt': '开始', 'team_id': 'team-1',
        })
        run = new.trigger_now(job['job_id'])
        self.until(lambda: factory.called and launch.run.called)
        self.assertEqual(factory.call_args.args[1]['host'], 'team')
        self.assertEqual(factory.call_args.args[1]['presetId'], 'team-1')
        self.session(provider='antigravity', launch_id='launch-id', status='running')
        with self.board.lock:
            self.board.followups['s-1'] = {'status': 'running', 'bridge': SimpleNamespace(latest_text='回传已绑定')}
        self.until(lambda: store.get_run(run['run_id'])['target_session_id'])
        self.complete()
        final = self.settled(run)
        self.assertEqual((final['status'], final['summary']), ('succeeded', '回传已绑定'))

    def test_new_antigravity_session_binds_both_launch_request_ids(self):
        launch_id = '11111111-2222-4333-8444-555555555555'
        request_id, sidecar_id = 'launch_' + launch_id, 'launch_' + launch_id.replace('-', '')
        launch = Mock(reservation_id=launch_id)

        def create(_handler):
            self.assertEqual(set(turn_triggers.load_session_triggers('', [request_id, sidecar_id])),
                             {request_id, sidecar_id})
            self.session(provider='antigravity', launch_id=launch_id, status='running')
            with self.board.lock:
                self.board.followups['s-1'] = {
                    'client_request_id': sidecar_id, 'status': 'running', 'bridge': SimpleNamespace(latest_text='回传'),
                }
            return 201, {'threadId': 's-1'}

        launch.run.side_effect = create
        self.use_patch(engine_mod, 'WorktreeLaunch', Mock(return_value=launch))
        new = self.make_engine(session_launcher=lambda _board: SimpleNamespace())
        job = self.job(target_kind='new_session', target_config={
            'host': 'antigravity', 'cwd': str(self.data), 'prompt': '开始',
        })
        run = new.trigger_now(job['job_id'])
        self.until(lambda: store.get_run(run['run_id'])['target_session_id'])
        self.assertEqual(set(turn_triggers.load_session_triggers('s-1')), {request_id, sidecar_id})
        self.assertEqual(store.get_run(run['run_id'])['request_id'], sidecar_id)
        self.complete()
        self.assertEqual(self.settled(run)['summary'], '回传')

    def test_new_team_launch_projects_its_independently_allocated_first_turn(self):
        launch_id = '11111111-2222-4333-8444-555555555555'
        team_request_id = 'team_req_initial'
        launch = Mock(reservation_id=launch_id)

        def create(_handler):
            self.session(launch_id, is_team_root=True, status='running')
            engine_mod.teams.enable_team_session(launch_id, {
                'id': 'schedule-team', 'mode': 'dynamic',
                'roles': [{'id': 'lead', 'mention': 'lead', 'host': 'codex'}],
            }, virtual_root=True)
            engine_mod.teams.append_ledger_entry(
                launch_id, 'user', launch.payload['prompt'], meta={'request_id': team_request_id},
            )
            with self.board.lock:
                self.board.followups[launch_id] = {
                    'client_request_id': team_request_id, 'status': 'running', 'team_turn': True,
                    'bridge': SimpleNamespace(latest_text='首轮结果'),
                }
            return 201, {'threadId': launch_id}

        launch.run.side_effect = create
        self.use_patch(engine_mod, 'WorktreeLaunch', Mock(return_value=launch))
        new = self.make_engine(session_launcher=lambda _board: SimpleNamespace())
        self.use_patch(engine_mod.teams, 'load_catalog', Mock(return_value={
            'presets': [{'id': 'schedule-team', 'roles': []}],
        }))
        job = self.job(target_kind='new_session', target_config={
            'host': 'codex', 'cwd': str(self.data), 'prompt': '检查巡检报告', 'team_id': 'schedule-team',
        })
        run = new.trigger_now(job['job_id'])
        self.until(lambda: store.get_run(run['run_id'])['target_session_id'])
        self.assertEqual(store.get_run(run['run_id'])['request_id'], team_request_id)
        event, = engine_mod.transcripts.read_transcript(self.board, launch_id)['messages']
        self.assertEqual((event['role'], event['trigger']['kind']), ('event', 'schedule_new'))
        self.assertEqual(event['trigger']['prompt'], '检查巡检报告')
        self.complete(launch_id)
        self.assertEqual(self.settled(run)['summary'], '首轮结果')

    def test_restarts_reattach_live_turn_and_settle_orphan_or_persisted_reply(self):
        live_job = self.job()
        live = store.create_manual_run(live_job['job_id'], now=self.wall)
        store.update_run(live['run_id'], target_session_id='s-1', request_id='live')
        self.session(status='running')
        with self.board.lock:
            self.board.followups['s-1'] = {'client_request_id': 'live', 'status': 'running'}
        orphan_job = self.job()
        orphan = store.create_manual_run(orphan_job['job_id'], now=self.wall)
        done_job = self.job()
        done = store.create_manual_run(done_job['job_id'], now=self.wall)
        store.update_run(done['run_id'], target_session_id='s-2', request_id='done')
        self.session('s-2', completed_at=self.wall + 1)
        self.use_patch(engine_mod.transcripts, 'read_transcript', Mock(side_effect=lambda _board, sid: {'messages': [
            {'role': 'user', 'request_id': 'done'},
            {'role': 'assistant', 'text': '重启前持久化的回复', 'phase': 'final_answer'},
        ] if sid == 's-2' else []}))
        self.engine.start()
        self.until(lambda: self.engine.is_session_scheduled_active('s-1'))
        self.assertEqual(self.settled(orphan)['status'], 'failed')
        self.assertIn('服务重启中断', store.get_run(orphan['run_id'])['error'])
        self.assertEqual(self.settled(done)['summary'], '重启前持久化的回复')
        self.complete()
        self.assertEqual(self.settled(live)['status'], 'succeeded')
        self.assertEqual(self.dispatched, [])

    def test_script_custom_cwd_and_schedule_environment_are_effective(self):
        folder = self.data/'custom-workdir'
        folder.mkdir()
        source = ('import os,json\nprint(json.dumps({"cwd":os.getcwd(),'
                  '"job":os.environ["TOWER_SCHEDULE_JOB_ID"],"run":os.environ["TOWER_SCHEDULE_RUN_ID"],'
                  '"depth":os.environ["TOWER_SCHEDULE_SPAWN_DEPTH"]}))\n')
        job = self.script_job(source,target={'cwd':str(folder)},spawn_depth=1)
        run = self.engine.trigger_now(job['job_id'])
        final = self.settled(run)
        import json
        data = json.loads(final['stdout_tail'])
        self.assertEqual(final['status'],'succeeded')
        self.assertEqual(data,{'cwd':str(folder.resolve()),'job':job['job_id'],'run':run['run_id'],'depth':'2'})
        default = self.script_job('import os\nprint(os.getcwd())\n')
        final = self.settled(self.engine.trigger_now(default['job_id']))
        self.assertEqual(Path(final['stdout_tail'].strip()),
                         (self.data/'schedules/scripts'/default['job_id']).resolve())

    def test_script_removed_or_invalid_runtime_directory_fails(self):
        folder = self.data/'gone'
        folder.mkdir()
        job = self.script_job(target={'cwd':str(folder)})
        folder.rmdir()
        final = self.settled(self.engine.trigger_now(job['job_id']))
        self.assertEqual(final['status'],'failed')
        self.assertIn('脚本工作目录不存在',final['error'])
        for value in ('relative', str(self.data)+'\0'):
            entry = SimpleNamespace(job=job,run={'run_id':'srun_0123456789abcdef'})
            with self.subTest(value=value),self.assertRaisesRegex(engine_mod._TurnFailed,'脚本工作目录不存在'):
                self.engine._run_script(entry,{'script_type':'py','cwd':value,'timeout_seconds':5})

    def test_script_executes_python_and_shell_and_checks_all_output_conditions(self):
        cases = (
            ('py', 'import sys\nprint("X" * 12000)\nsys.exit(3)\n', {'condition': 'exit_nonzero'}, 3),
            ('sh', 'echo MATCH; printf "%10000s" ""\n', {'condition': 'stdout_regex', 'pattern': 'MATCH'}, 0),
            ('py', 'import sys\nprint("告警", file=sys.stderr)\n', {'condition': 'stderr_regex', 'pattern': '告警'}, 0),
            ('py', 'import sys\nprint("OK")\nprint("WARN", file=sys.stderr)\n',
             {'condition': 'output_regex', 'pattern': 'OK\\s+WARN'}, 0),
        )
        for script_type, content, target, exit_code in cases:
            with self.subTest(target=target):
                job = self.script_job(content, script_type=script_type, target=target)
                final = self.settled(self.engine.trigger_now(job['job_id']))
                self.assertEqual((final['status'], final['exit_code']), ('triggered', exit_code))
                self.assertTrue(final['triggered_condition'])
                self.assertLessEqual(len(final['stdout_tail'].encode('utf-8')), 8192)
                self.assertEqual(store.get_job(job['job_id'])['consecutive_failures'], 0)

    def test_script_timeout_terminates_the_entire_group_and_pauses(self):
        job = self.script_job(max_consecutive_failures=1)
        clock = Mock(side_effect=[0., 100.])
        with patch.object(engine_mod, 'time', SimpleNamespace(monotonic=clock)):
            proc = Mock(pid=89765, returncode=-signal.SIGKILL)
            proc.poll.return_value = None
            proc.wait.side_effect = [subprocess.TimeoutExpired('check.py', 1), -signal.SIGKILL]
            with patch.object(engine_mod.subprocess, 'Popen', return_value=proc) as popen:
                with patch.object(engine_mod.os, 'killpg') as kill:
                    # Exercise the timeout worker directly so the process clock
                    # and group signals stay deterministic in the harness.
                    run = store.create_manual_run(job['job_id'], now=self.wall)
                    self.engine._execute(engine_mod._Execution(job, run), False, False)
                    self.assertEqual([c.args for c in kill.call_args_list],
                                     [(proc.pid, signal.SIGTERM), (proc.pid, signal.SIGKILL)])
            self.assertEqual(popen.call_args.args[0], [sys.executable, '-B', '-'])
            self.assertTrue(popen.call_args.kwargs['start_new_session'])
            self.assertEqual(popen.call_args.kwargs['env']['PYTHONDONTWRITEBYTECODE'], '1')
        final = self.settled(run)
        self.assertEqual(final['status'], 'failed')
        self.assertIn('进程组', final['error'])
        self.assertEqual(store.get_job(job['job_id'])['status'], 'paused_error')

    def test_real_isolated_script_discards_sigterm_and_is_killed(self):
        job = self.script_job(
            'import signal, time\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            'print("script ready", flush=True)\n'
            'while True:\n    time.sleep(0.1)\n'
        )
        run = store.create_manual_run(job['job_id'], now=self.wall)
        job['target_config']['timeout_seconds'] = 0.7
        with patch.object(engine_mod, '_SCRIPT_TERM_GRACE', 0.05):
            self.engine._execute(engine_mod._Execution(job, run), False, False)
        final = self.settled(run)
        self.assertEqual((final['status'], final['exit_code']), ('failed', -signal.SIGKILL))
        self.assertEqual(final['stdout_tail'], 'script ready\n')

    def test_script_timeout_preserves_result_when_group_cleanup_gets_eperm(self):
        proc = Mock(pid=89765, returncode=-signal.SIGTERM)
        proc.poll.side_effect = [None, -signal.SIGTERM]
        proc.wait.return_value = -signal.SIGTERM

        def start(_command, *, stdout, stderr, **_kwargs):
            stdout.write(b'query started\n')
            stderr.write(b'waiting for remote job\n')
            return proc

        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 60]))
        denied = PermissionError(1, 'Operation not permitted')
        with patch.object(engine_mod, 'time', clock), \
                patch.object(engine_mod.subprocess, 'Popen', side_effect=start), \
                patch.object(engine_mod.os, 'killpg', side_effect=[None, denied]) as kill_group, \
                patch.object(engine_mod.os, 'kill') as kill_pid:
            result = engine_mod._execute_script(
                'async_watch', {'script_type': 'py'}, '', cwd=None, env=None,
                timeout=60, cancel=threading.Event(),
            )
        self.assertEqual(result, {
            'status': 'failed', 'triggered_condition': False, 'exit_code': -signal.SIGTERM,
            'stdout_tail': 'query started\n', 'stderr_tail': 'waiting for remote job\n',
            'error': '托管脚本执行超时（60 秒），已终止进程组',
        })
        self.assertEqual([item.args for item in kill_group.call_args_list],
                         [(proc.pid, signal.SIGTERM), (proc.pid, signal.SIGKILL)])
        kill_pid.assert_not_called()

    def test_group_signal_falls_back_to_live_leader_on_eperm(self):
        proc = Mock(pid=89765)
        proc.poll.return_value = None
        denied = PermissionError(1, 'Operation not permitted')
        for pid_error in (None, PermissionError, ProcessLookupError):
            with self.subTest(pid_error=pid_error), \
                    patch.object(engine_mod.os, 'killpg', side_effect=denied), \
                    patch.object(engine_mod.os, 'kill', side_effect=pid_error) as kill_pid:
                engine_mod._signal_process_group(proc, signal.SIGTERM)
                kill_pid.assert_called_once_with(proc.pid, signal.SIGTERM)

    def test_stop_process_group_reaps_an_already_exited_leader(self):
        with subprocess.Popen([sys.executable, '-B', '-c', 'pass'], start_new_session=True) as proc:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status = subprocess.run(
                    ['ps', '-o', 'stat=', '-p', str(proc.pid)], capture_output=True, text=True, check=True,
                ).stdout.strip()
                if status.startswith('Z'):
                    break
                time.sleep(0.01)
            else:
                self.fail('子进程未进入待回收状态')
            self.assertIsNone(proc.returncode)
            engine_mod._stop_process_group(proc)
            self.assertEqual(proc.returncode, 0)

    def test_cancel_prev_waits_for_old_script_to_stop_before_launching_new(self):
        entered, stopped = threading.Event(), threading.Event()
        job = self.script_job(overlap_policy='cancel_prev')

        def script(entry, _config):
            if not entered.is_set():
                entered.set()
                self.assertTrue(entry.cancel.wait(2))
                stopped.set()
                return {'status': 'canceled'}
            self.assertTrue(stopped.is_set())
            return {'status': 'succeeded'}

        with patch.object(self.engine, '_run_script', side_effect=script):
            first = self.engine.trigger_now(job['job_id'])
            self.assertTrue(entered.wait(2))
            second = self.engine.trigger_now(job['job_id'])
            self.assertEqual(self.settled(first)['status'], 'canceled')
            self.assertEqual(self.settled(second)['status'], 'succeeded')

    def test_script_escalation_increments_depth_and_propagates_output(self):
        self.session()
        job = self.script_job('import sys\nprint("异常明细")\nsys.exit(2)\n', target={
            'escalate_target': {'target_kind': 'session_followup',
                                'target_config': {'session_id': 's-1', 'prompt': '定位异常'}},
        })
        run = self.engine.trigger_now(job['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        spec = self.dispatched[0][1]
        self.assertIn('spawn_depth="1"', spec['prompt'])
        self.assertIn('退出码：2', spec['prompt'])
        self.assertIn('异常明细', spec['prompt'])
        self.complete()
        result = self.settled(run)
        self.assertEqual((result['status'], result['triggered_condition'], result['target_session_id']),
                         ('triggered', True, 's-1'))
        self.assertEqual(result['summary'], '本轮真实回复')

    def predicate(self, content, **fields):
        return self.script_job(content, target={
            'condition': 'exit_zero',
            'escalate_target': {'target_kind': 'session_followup',
                                'target_config': {'session_id': 's-1', 'prompt': '拉取结果'}},
        }, job_kind='async_watch', schedule_kind='interval', watch_meta={
            'external_ids': ['TQS-42'], 'artifact_paths': ['result.csv'], 'next_action': '复用结果',
            'summary': '两路查询', 'parent_job_id': 'parent-job', 'parent_run_id': 'parent-run',
        }, **fields)

    def observe_watch(self, *, state='RUNNING', preflight_judge=None, **fields):
        feed = self.data / 'watch-state.json'
        feed.write_text(json.dumps({'state': state, 'detail': '初始状态'}), encoding='utf-8')
        script = f'from pathlib import Path\nprint(Path({str(feed)!r}).read_text())\n'
        payload = {
            'name': '观测外部查询', 'job_kind': 'async_watch', 'target_kind': 'script_check',
            'watch_meta': {'summary': '等待原查询', 'external_ids': ['TQS-42']},
            'target_config': {'script_type': 'py', 'condition': 'observe', 'escalate_target': {
                'target_kind': 'session_followup',
                'target_config': {'session_id': 's-1', 'prompt': '拉取原结果'},
            }},
            'script_content': script, **fields,
        }
        meta = None
        if preflight_judge is not None:
            fields = store.validate_job_payload(payload)
            check = engine_mod.preflight_script_check(
                fields, script, observation_judge=preflight_judge, cwd_hint=str(self.data),
            )
            self.assertEqual(check['status'], 'succeeded')
            meta = check['observe_meta']
        return store.create_job(payload, now=self.wall, preflight_meta=meta), feed

    def observe_context(self):
        self.assertTrue(self.dispatch_event.wait(2))
        prompt = self.dispatched[0][1]['prompt']
        instructions, context = prompt.split('<tower-async-watch>\n', 1)[1].split('\n', 1)
        return instructions, json.loads(context.split('\n</tower-async-watch>', 1)[0])

    def test_observe_preflight_caches_running_and_terminal_state_wakes(self):
        self.session(cwd=str(self.data))
        judge = Mock(side_effect=[{'ok': True, 'verdict': 'running', 'reason': '执行中'},
                                  {'ok': True, 'verdict': 'terminal', 'reason': '外部平台已完成'}])
        self.engine = self.make_engine(observation_judge=judge)
        job, feed = self.observe_watch(preflight_judge=judge)
        jid = job['job_id']
        self.assertEqual(job['watch_meta']['observe_running_states'], ['running'])
        for percent in ('20%', '90%'):
            feed.write_text(json.dumps({'state': 'RUNNING', 'detail': percent}), encoding='utf-8')
            self.assertEqual(self.settled(self.engine.trigger_now(jid))['status'], 'succeeded')
        judge.assert_called_once()
        self.assertEqual(self.dispatched, [])
        feed.write_text(json.dumps({'state': 'SUCCESSED', 'detail': '已出数'}), encoding='utf-8')
        run = self.engine.trigger_now(jid)
        _, context = self.observe_context()
        self.assertEqual((context['observe_state'], context['observe_verdict'], context['observe_reason']),
                         ('successed', 'terminal', '外部平台已完成'))
        self.assertEqual(context['external_ids'], ['TQS-42'])
        self.assertIn('外部平台已完成', store.get_run(run['run_id'])['summary'])
        self.assertEqual(judge.call_count, 2)
        self.assertEqual(judge.call_args.kwargs['cwd'], str(self.data))
        self.complete()
        self.assertEqual(self.settled(run)['watch_trigger'], 'ready')
        job = store.get_job(jid)
        self.assertEqual((job['status'], job['watch_meta']['check_count'], job['watch_meta']['observe_judge_calls']),
                         ('completed', 3, 2))

    def test_observe_repeated_probe_error_spends_one_judgment_and_trips_breaker(self):
        self.session()
        judge = Mock(return_value={'ok': True, 'verdict': 'probe_error', 'reason': '外部响应解析失败'})
        self.engine = self.make_engine(observation_judge=judge)
        job, _ = self.observe_watch(state='ERROR_PARSE')
        jid = job['job_id']
        for count in (1, 2):
            result = self.settled(self.engine.trigger_now(jid))
            self.assertEqual((result['status'], result['error']), ('failed', '外部响应解析失败'))
            self.assertEqual(store.get_job(jid)['consecutive_failures'], count)
        third = self.engine.trigger_now(jid)
        _, context = self.observe_context()
        self.assertEqual((context['watch_trigger'], context['observe_state'], context['observe_verdict']),
                         ('probe_error', 'error_parse', 'probe_error'))
        self.settled(third)
        job = store.get_job(jid)
        self.assertEqual((job['status'], job['consecutive_failures'], job['watch_meta']['observe_judge_calls']),
                         ('paused_error', 3, 1))
        judge.assert_called_once()
        self.complete()
        self.assertEqual(self.settled(third)['status'], 'failed')
        self.assertFalse(self.board.sessions['s-1'].get('app_unread'))

    def test_exhausted_chain_parks_other_watch_without_extra_wakeup_and_marks_unread(self):
        self.session(status='completed', app_unread=False, updated_at=self.wall - 15)
        self.board.read_markers = {'s-1': self.wall - 15}
        self.use_patch(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json')
        first = self.job(job_kind='async_watch', max_wakeups=1)
        job = self.predicate('raise SystemExit(1)', root_run_id=first['root_run_id'])
        jid = job['job_id']
        self.assertIsNotNone(store.consume_watch_wakeup(first['job_id'], now=self.wall))
        with (patch.object(engine_mod, 'persist_observed') as persist,
              patch.object(self.engine, '_run_script', return_value={
                  'status': 'succeeded', 'exit_code': 1, 'stdout_tail': '', 'stderr_tail': '',
                  'error': None, 'triggered_condition': False}) as script):
            result = self.settled(self.engine.trigger_now(jid))
            persist.assert_called_once_with(self.board)
            script.assert_called_once()
        self.assertEqual((result['status'], result['request_id']), ('skipped', None))
        self.assertEqual(store.get_job(jid)['watch_meta']['paused_by'], 'limit_wakeups')
        self.assertEqual(self.dispatched, [])
        task = self.board.sessions['s-1']
        self.assertEqual((task['updated_at'], task['last_activity_at']), (self.wall, self.wall))
        self.assertTrue(business_session_unread(task, self.board.read_markers['s-1']))
        self.assertTrue(Board.mark_read(self.board, 's-1'))
        self.assertFalse(business_session_unread(task, self.board.read_markers['s-1']))

    def test_probe_wakeup_dispatch_failure_marks_unread_even_with_another_watch(self):
        for another_watch in (False, True):
            with self.subTest(another_watch=another_watch):
                self.session(app_unread=False)
                job = self.predicate('raise RuntimeError("探针失效")', max_consecutive_failures=1)
                other = self.job(job_kind='async_watch') if another_watch else None
                with patch.object(self.engine, 'followup_dispatcher', side_effect=RuntimeError('唤醒分发失败')):
                    run = self.engine.trigger_now(job['job_id'])
                    self.until(lambda: (store.get_job(job['job_id']).get('pending_callback') or {}).get('attempt_count') == 1)
                    for delay in (10, 30, 120, 300):
                        self.until(lambda: run['run_id'] not in self.engine._executions)
                        self.wall += delay
                        self.engine.tick_once(bypass_wake_delay=True)
                        target_count = {10: 2, 30: 3, 120: 4, 300: 5}[delay]
                        self.until(lambda: store.get_job(job['job_id'])['pending_callback']['attempt_count'] == target_count)
                    self.until(lambda: store.get_job(job['job_id'])['pending_callback']['status'] == 'dead_letter')
                self.assertEqual(store.get_run(run['run_id'])['status'], 'running')
                self.assertEqual(store.get_job(job['job_id'])['status'], 'callback_pending')
                self.assertTrue(self.board.sessions['s-1']['app_unread'])
                store.delete_job(job['job_id'])
                if other:
                    store.delete_job(other['job_id'])

    def test_observe_unverified_baseline_waits_and_changed_state_falls_back_to_wakeup(self):
        self.session()
        judge = Mock(return_value={'ok': False, 'error': '裁判离线'})
        self.engine = self.make_engine(observation_judge=judge)
        job, feed = self.observe_watch(preflight_judge=judge)
        jid = job['job_id']
        for _ in range(2):
            self.assertEqual(self.settled(self.engine.trigger_now(jid))['status'], 'succeeded')
        self.assertEqual(judge.call_count, 2)
        feed.write_text('{"state":"SUCCESSED"}', encoding='utf-8')
        run = self.engine.trigger_now(jid)
        instructions, context = self.observe_context()
        self.assertEqual((context['watch_trigger'], context['observe_verdict']), ('ready', 'fallback_wake'))
        self.assertIn('裁判暂不可用', instructions)
        self.assertIn('裁判离线', context['observe_reason'])
        self.assertEqual(judge.call_count, 3)
        self.complete()
        self.settled(run)

    def test_observe_budget_wakeup_uses_existing_chain_budget(self):
        self.session()
        judge = Mock(return_value={'ok': True, 'verdict': 'running', 'reason': '执行中'})
        self.engine = self.make_engine(observation_judge=judge)
        job, feed = self.observe_watch(max_wakeups=1)
        jid = job['job_id']
        for stage in range(6):
            feed.write_text(json.dumps({'state': f'RUNNING-{stage}'}), encoding='utf-8')
            self.assertEqual(self.settled(self.engine.trigger_now(jid))['status'], 'succeeded')
        feed.write_text('{"state":"NEXT"}', encoding='utf-8')
        run = self.engine.trigger_now(jid)
        instructions, context = self.observe_context()
        self.assertEqual((context['observe_verdict'], context['watch_trigger'], context['remaining_wakeups']),
                         ('budget_wake', 'ready', 0))
        self.assertIn('离散 state 与易变 detail', instructions)
        self.assertEqual(judge.call_count, 6)
        self.complete()
        self.settled(run)

    def test_observe_cancel_interrupts_inflight_judge_without_persisting_a_verdict(self):
        started, interrupted = threading.Event(), threading.Event()

        def judge(_context, *, cwd, stop_event):
            started.set()
            if stop_event.wait(2):
                interrupted.set()
                raise InterruptedError('守望已取消')
            raise AssertionError('裁判未收到取消信号')

        self.engine = self.make_engine(observation_judge=judge)
        job, _ = self.observe_watch()
        run = self.engine.trigger_now(job['job_id'])
        self.assertTrue(started.wait(2))
        self.engine.cancel_run(run['run_id'])
        self.assertTrue(interrupted.wait(2))
        finished = self.settled(run)
        self.assertEqual((finished['status'], finished['notify_status']), ('canceled', 'suppressed_canceled'))
        meta = store.get_job(job['job_id'])['watch_meta']
        self.assertEqual((meta['check_count'], meta['observe_judge_calls'], meta['observe_last_verdict']), (0, 0, None))
        self.assertEqual(self.dispatched, [])

    def test_observe_discards_inflight_verdict_after_the_probe_is_replaced(self):
        started, release = threading.Event(), threading.Event()

        def judge(_context, *, cwd, stop_event):
            started.set()
            if not release.wait(2):
                raise AssertionError('测试未释放裁判')
            return {'ok': True, 'verdict': 'terminal', 'reason': '旧探针已完成'}

        self.engine = self.make_engine(observation_judge=judge)
        job, _ = self.observe_watch()
        jid = job['job_id']
        run = self.engine.trigger_now(jid)
        try:
            self.assertTrue(started.wait(2))
            store.update_job(jid, {'script_content': 'print("QUEUED")'}, now=self.wall + 1)
        finally:
            release.set()
        self.assertEqual(self.settled(run)['status'], 'skipped')
        current = store.get_job(jid)
        self.assertEqual((current['status'], current['wakeup_count'], current['watch_meta']['observe_last_state']),
                         ('active', 0, None))
        self.assertEqual(self.dispatched, [])

    def test_watch_predicate_records_checks_then_completes_on_ack(self):
        self.session()
        job = self.predicate('print("尚未出数")\nraise SystemExit(1)\n')
        jid = job['job_id']
        self.assertEqual(job['interval_seconds'], 120)
        first = self.engine.trigger_now(jid)
        self.assertEqual(self.settled(first)['status'], 'succeeded')
        self.assertEqual(store.get_job(jid)['watch_meta']['check_count'], 1)
        self.assertEqual(self.dispatched, [])
        store.write_managed_script(jid, 'py', 'import os\nprint("出数", os.environ["TOWER_SCHEDULE_PARENT_RUN_ID"])\n')
        second = self.engine.trigger_now(jid)
        self.assertTrue(self.dispatch_event.wait(2))
        self.settled(second)
        finished = store.get_job(jid)
        self.assertEqual((finished['status'], finished['enabled'], finished['next_run_at'], finished['wakeup_count']),
                         ('completed', False, None, 1))
        self.assertEqual(finished['watch_meta']['check_count'], 2)
        self.assertIn('出数 parent-run', finished['watch_meta']['last_check_excerpt'])
        prompt = self.dispatched[0][1]['prompt']
        for label in ('TQS-42', 'result.csv', '复用结果', '两路查询', job['root_run_id'],
                      '严禁重复提交已有外部作业', 'parent_job_id="parent-job"', 'job_kind="async_watch"'):
            self.assertIn(label, prompt)
        spec = self.dispatched[0][1]
        trigger = turn_triggers.load_session_triggers('s-1')[spec['request_id']]
        self.assertEqual((trigger['kind'], trigger['prompt']), ('async_watch', spec['clean_prompt']))
        self.assertNotIn('<tower-async-watch>', spec['clean_prompt'])
        self.assertNotIn('<tower-schedule-run', trigger['prompt'])
        self.assertEqual(self.observe_context()[1], trigger['raw_context'])
        self.complete()
        self.assertEqual(self.settled(second)['watch_trigger'], 'ready')
        with self.assertRaises(store.ScheduleValidationError):
            self.engine.trigger_now(jid)

    def test_watch_dispatches_full_model_prompt_but_writes_only_structured_team_trigger(self):
        sid = 's-1'
        self.session(sid, is_team_root=True)
        engine_mod.teams.is_team_session.return_value = True
        cfg = engine_mod.teams.tiered_dev_preset()
        cfg['roles'] = [dict(role, enabled=True) for role in cfg['roles'] if role['id'] in {'2-2', '3-1', '1-2'}]
        engine_mod.teams.enable_team_session(sid, cfg, virtual_root=True)
        engine_mod.teams.update_team_state(sid, sticky_role_id='1-2')
        prompt = '分析本轮数据，再让 @1-2 核对。'
        job = self.job(job_kind='async_watch', watch_meta={'external_ids': ['external-31']},
                       target_config={'session_id': sid, 'prompt': prompt})
        store.mark_watch_handoff(job['job_id'], team_controller_role_id='3-1', team_escalated_to_coordinator=True)
        run = store.create_manual_run(job['job_id'], now=self.wall)
        job = store.consume_watch_wakeup(job['job_id'], now=self.wall, run_id=run['run_id'], trigger='relay')
        entry = engine_mod._Execution(job, store.get_run(run['run_id']))
        orch = engine_mod.team_orchestrator
        self.addCleanup(orch._active_runs.pop, sid, None)
        self.addCleanup(orch._active_stop_events.pop, sid, None)
        with (
            patch.object(orch, 'start_team_turn', wraps=orch.start_team_turn) as start,
            patch.object(orch.threading, 'Thread') as thread,
            patch.object(self.engine, '_await_turn', return_value={'status': 'succeeded'}),
            patch.object(orch, '_run_dynamic_flow', return_value='awaiting_async') as flow,
            patch.object(orch, '_dispatch_next_team_followup'),
        ):
            self.engine._watch_callback(entry)
            initial = engine_mod.teams.get_team_session(sid)['state']['inflight_checkpoint']
            self.assertEqual(initial['dynamic_resume_role_id'], '3-1')
            thread.call_args.kwargs['target']()
        options = start.call_args.kwargs
        self.assertIn('<tower-async-watch>', options['prompt'])
        self.assertIn('"external_ids": ["external-31"]', options['prompt'])
        self.assertIn('严禁重复提交已有外部作业', options['prompt'])
        self.assertIn('<tower-schedule-run ', options['prompt'])
        self.assertEqual(options['display_text'], prompt)
        trigger = options['system_trigger']
        self.assertEqual((trigger['team_controller_role_id'], trigger['team_escalated_to_coordinator']), ('3-1', True))
        self.assertEqual(flow.call_args.args[3]['id'], '3-1')
        self.assertFalse(flow.call_args.kwargs['direct_mention'])
        frame = flow.call_args.kwargs['resume_frame']
        for snapshot in (initial, frame):
            self.assertIs(snapshot['escalated_to_coordinator'], True)
            self.assertIs(snapshot['pending_escalation_takeover'], False)
        self.assertEqual(engine_mod.teams.get_team_session(sid)['state']['sticky_role_id'], '1-2')
        ledger, = engine_mod.teams.list_ledger_entries(sid)
        self.assertEqual(ledger['entry_kind'], 'system_trigger')
        self.assertEqual(ledger['meta']['trigger'], options['system_trigger'])
        self.assertEqual(turn_triggers.load_session_triggers(sid)[options['request_id']], options['system_trigger'])

    def test_expired_watch_wakes_once_even_when_misfire_policy_would_skip(self):
        self.session()
        job = self.predicate('raise AssertionError("过期不执行脚本")\n', ttl_seconds=60, chain_ttl_seconds=60)
        self.wall += 2000
        self.mono += 2000
        with patch.object(self.engine, '_run_script') as script:
            run, = self.engine.tick_once()
            self.assertTrue(self.dispatch_event.wait(2))
            script.assert_not_called()
        instructions, context = self.observe_context()
        self.assertIn('禁止自行续挂', instructions)
        self.assertIn('兜底报告', instructions)
        self.assertEqual(context['paused_by'], 'limit_expired')
        self.settled(run)
        self.assertEqual(store.get_job(job['job_id'])['status'], 'paused')
        self.complete()
        self.assertEqual(self.settled(run)['watch_trigger'], 'expired')
        self.assertEqual(self.engine.tick_once(), [])

    def test_stage_expiry_dispatch_prompts_for_progress_without_parking(self):
        self.session()
        job = self.predicate('raise AssertionError("过期不执行脚本")', ttl_seconds=60)
        initial = self.wall
        self.wall += 60
        self.mono += 60
        run, = self.engine.tick_once()
        instructions, context = self.observe_context()
        self.assertIn('新的单段等待窗口', instructions)
        self.assertIn('空转熔断', instructions)
        self.assertEqual((context['watch_trigger'], context['stage_expired']), ('stage_expired', True))
        self.assertEqual((context['chain_expires_at'], context['stalled_wakeups'], context['remaining_wakeups']),
                         (initial + 28800, 0, 7))
        self.settled(run)
        self.assertEqual(store.get_job(job['job_id'])['status'], 'completed')
        self.complete()
        self.assertEqual(self.settled(run)['watch_trigger'], 'stage_expired')

    def test_busy_watch_wakeup_is_canceled_by_job_or_session(self):
        for action in ('pause', 'delete', 'session', 'store_only'):
            with self.subTest(action=action):
                self.session(status='running')
                content = 'raise RuntimeError("探针失效")' if action == 'session' else 'print("就绪")'
                job = self.predicate(content, max_wakeups=1, max_consecutive_failures=1)
                jid = job['job_id']
                rid = self.engine.trigger_now(jid)['run_id']
                queued = self.until(lambda: (run := store.get_run(rid))['target_session_id'] and run)
                self.assertIsNone(queued['request_id'])
                self.assertEqual(queued['watch_trigger'], 'probe_error' if action == 'session' else 'ready')
                self.until(lambda: store.get_job(jid)['pending_callback']['wait_reason'] == 'session_busy')

                if action == 'delete':
                    self.assertTrue(store.delete_job(jid))
                    self.engine.cancel_pending_job_runs(jid)
                elif action == 'session':
                    stopped = store.pause_session_watches('s-1', reason='用户停止', paused_by='user_stop', now=self.wall)
                    self.assertIn(jid, [watch['job_id'] for watch in stopped])
                    self.engine.cancel_pending_session_watch_runs('s-1')
                else:
                    store.pause_job(jid, reason='提前介入')
                    if action == 'pause':
                        self.engine.cancel_pending_job_runs(jid)

                self.session()
                self.engine.tick_once()
                self.assertEqual(store.watch_chain_state(job['root_run_id'])['remaining_wakeups'], 1)
                self.assertEqual(self.dispatched, [])
                self.assertEqual(self.board.notices, [])
                self.assertFalse(self.board.sessions['s-1'].get('app_unread'))
                if action == 'delete':
                    self.assertIsNone(store.get_run(rid))
                else:
                    run = store.get_run(rid)
                    self.assertEqual((run['status'], run['notify_status']), ('skipped', 'suppressed_canceled'))
                    paused = store.get_job(jid)
                    self.assertEqual((paused['status'], paused['wakeup_count']), ('paused', 0))
                    self.assertEqual(store.resume_job(jid, now=self.wall)['status'], 'active')

    def test_pausing_between_live_check_and_dispatch_cannot_claim_the_wakeup(self):
        self.session()
        job = self.predicate('print("就绪")')
        jid = job['job_id']
        original = self.engine._reserve_followup
        def pause_before_reservation(entry, sid, rid):
            store.pause_job(jid)
            return original(entry, sid, rid)
        with patch.object(self.engine, '_reserve_followup', side_effect=pause_before_reservation):
            result = self.settled(self.engine.trigger_now(jid))
        self.assertEqual((result['status'], result['notify_status'], result['request_id']),
                         ('skipped', 'suppressed_canceled', None))
        self.assertEqual(store.watch_chain_state(job['root_run_id'])['wakeup_count'], 0)
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.board.notices, [])

    def test_pausing_cancels_watch_future_queued_in_session_pool(self):
        self.session()
        engine = self.make_engine(max_workers=1)
        active = engine.trigger_now(self.job()['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        job = self.predicate('print("就绪")', max_wakeups=1)
        jid = job['job_id']
        rid = engine.trigger_now(jid)['run_id']

        def pending_callback():
            with engine._lock:
                entry = engine._executions[rid]
                return entry.run.get('watch_trigger') and not entry.future.running() and entry.future

        future = self.until(pending_callback)
        store.pause_job(jid)
        engine.cancel_pending_job_runs(jid)
        self.assertTrue(future.cancelled())
        self.assertEqual(store.get_run(rid)['notify_status'], 'suppressed_canceled')
        self.assertEqual(store.watch_chain_state(job['root_run_id'])['wakeup_count'], 0)
        self.complete()
        self.settled(active)
        self.assertEqual(len(self.dispatched), 1)
        self.assertEqual([run['job_id'] for _, run, _ in self.board.notices], [active['job_id']])

    def test_cancel_pending_watch_stops_an_in_progress_probe(self):
        job = self.predicate('print("就绪")')
        checking = threading.Event()

        def probe(entry, _config):
            checking.set()
            self.engine._pause(entry, seconds=2)
            self.fail('探针未收到取消信号')

        with patch.object(self.engine, '_run_script', side_effect=probe):
            run = self.engine.trigger_now(job['job_id'])
            self.assertTrue(checking.wait(2))
            store.pause_session_watches('s-1', reason='用户停止', now=self.wall)
            self.engine.cancel_pending_session_watch_runs('s-1')
            settled = self.settled(run)
        self.assertEqual((settled['status'], settled['notify_status']), ('canceled', 'suppressed_canceled'))
        self.assertEqual(self.board.notices, [])

    def test_cancel_pending_job_runs_preserves_delivered_watch_turn(self):
        self.session()
        job = self.predicate('print("就绪")', max_wakeups=1)
        jid = job['job_id']
        run = self.engine.trigger_now(jid)
        self.assertTrue(self.dispatch_event.wait(2))
        self.assertIsNotNone(store.get_run(run['run_id'])['request_id'])
        with patch.object(self.engine, '_interrupt') as interrupt:
            self.assertEqual(store.pause_job(jid)['status'], 'paused')
            self.engine.cancel_pending_job_runs(jid)
            self.engine.cancel_pending_session_watch_runs('s-1')
            self.complete()
            self.assertEqual(self.settled(run)['status'], 'succeeded')
            interrupt.assert_not_called()
        self.assertEqual(len(self.dispatched), 1)
        self.assertEqual(store.watch_chain_state(job['root_run_id'])['wakeup_count'], 1)

    def test_team_cancellation_after_reserving_request_rolls_back_before_start(self):
        self.session()
        engine_mod.teams.is_team_session.return_value = True
        job = self.job(job_kind='async_watch')

        def cancel_before_start(_board, *, request_id, **_fields):
            for entry in self.engine._executions.values():
                if entry.run.get('request_id') == request_id:
                    entry.cancel.set()

        with (patch.object(engine_mod.hook_protocol, 'register_dispatch_intent', side_effect=cancel_before_start),
              patch.object(engine_mod.team_orchestrator, 'start_team_turn') as start,
              patch.object(self.engine, '_interrupt') as interrupt):
            result = self.settled(self.engine.trigger_now(job['job_id']))
            start.assert_not_called()
            interrupt.assert_not_called()
        self.assertEqual((result['status'], result['request_id']), ('canceled', None))
        self.assertEqual(self.board.notices, [])

    def test_relay_last_budget_and_restart_of_pending_watch_callback(self):
        self.session()
        job = self.job(job_kind='async_watch', max_wakeups=1)
        run = store.create_manual_run(job['job_id'], now=self.wall)
        store.consume_watch_wakeup(job['job_id'], now=self.wall, run_id=run['run_id'], trigger='relay')
        self.engine.start()
        instructions, context = self.observe_context()
        self.assertIn('已停靠', instructions)
        self.assertIn('禁止自行续挂', instructions)
        self.assertEqual((context['paused_by'], context['remaining_wakeups']), ('limit_wakeups', 0))
        with self.assertRaisesRegex(store.ScheduleValidationError, '预算'):
            self.job(job_kind='async_watch', root_run_id=job['root_run_id'])
        self.complete()
        self.assertEqual(self.settled(run)['watch_trigger'], 'relay')
        self.assertEqual(store.watch_chain_state(job['root_run_id'])['wakeup_count'], 1)

    def test_session_pool_saturation_does_not_block_scripts_or_their_escalations(self):
        self.session()
        engine = self.make_engine(max_workers=1)
        session_run = engine.trigger_now(self.job()['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        watch = self.predicate('print("就绪")\n')
        watch_run = engine.trigger_now(watch['job_id'])
        self.until(lambda: store.get_job(watch['job_id'])['status'] == 'callback_pending')
        independent = engine.trigger_now(self.script_job()['job_id'])
        self.assertEqual(self.settled(independent)['status'], 'succeeded')
        self.assertEqual(len(self.dispatched), 1)
        self.complete()
        self.settled(session_run)
        self.until(lambda: len(self.dispatched) == 2)
        self.complete()
        self.assertEqual(self.settled(watch_run)['watch_trigger'], 'ready')

    def test_new_single_model_watch_suppresses_completion_notice(self):
        self.session()
        run = self.engine.trigger_now(self.job()['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        self.wall += 1
        self.job(job_kind='async_watch', watch_meta={'external_ids': ['42']})
        self.complete()
        final = self.settled(run)
        self.assertEqual((final['status'], final['notify_status']), ('succeeded', 'suppressed_handoff'))
        self.assertEqual(self.board.notices, [])

    def test_team_handoff_suppresses_completion_notice(self):
        self.session()
        self.use_patch(engine_mod.teams, 'get_team_session',
                       Mock(return_value={'state': {'status': 'idle', 'last_turn_outcome': 'awaiting_async'}}))
        run = self.engine.trigger_now(self.job()['job_id'])
        self.assertTrue(self.dispatch_event.wait(2))
        self.complete(team_turn=True)
        final = self.settled(run)
        self.assertEqual((final['status'], final['notify_status']), ('succeeded', 'suppressed_handoff'))
        self.assertEqual(self.board.notices, [])

    def test_script_symlink_refused_and_notification_exception_is_nonfatal(self):
        job = self.script_job()
        path = self.data / 'schedules' / 'scripts' / job['job_id'] / 'check.py'
        path.unlink()
        outside = self.data / 'outside.py'
        outside.write_text('print("must not run")', encoding='utf-8')
        path.symlink_to(outside)
        with patch.object(self.board, 'send_schedule_notice', side_effect=RuntimeError('private details')):
            with patch.object(engine_mod.subprocess, 'Popen') as popen:
                final = self.settled(self.engine.trigger_now(job['job_id']))
                popen.assert_not_called()
        self.assertEqual((final['status'], final['notify_status']), ('failed', 'failed'))
        self.assertIn('符号链接', final['error'])

    def test_silent_quiet_suppresses_notice_and_missed_runs_are_reported(self):
        job = self.script_job(quiet_hours={'start': '22:00', 'end': '08:00', 'action': 'silent'})
        result = self.settled(self.engine.trigger_now(job['job_id']))
        self.assertEqual((result['status'], result['notify_status']), ('succeeded', 'suppressed_quiet'))
        self.assertTrue(self.board.notices[-1][2]['quiet_silent'])
        missed = self.job(misfire_grace_seconds=1)
        self.wall += 121
        self.mono += 121
        self.engine.tick_once()
        result = self.settled(store.list_runs(missed['job_id'])[0])
        self.assertEqual((result['status'], result['notify_status']), ('missed', 'sent'))
        self.assertFalse(self.dispatch_event.is_set())


if __name__ == '__main__':
    unittest.main()
