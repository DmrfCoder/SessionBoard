"""Durable async-watch callback delivery, isolated from real hosts and board data."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import threading
import time
import unittest
from unittest.mock import Mock, patch

from tests.test_schedule_engine import FakeBoard
from tatai import paths
from tatai.core import schedule_store as store, schedule_engine as engine_mod, team_orchestrator
from tatai.core.board import Board


class WatchCallbackOutboxTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.wall = time.time()
        self.board = FakeBoard()
        self.board.data_dir = self.data
        self.board.archived_sessions = {}
        self.board.sessions['s-1'] = {'session_id': 's-1', 'provider': 'codex', 'status': 'completed'}
        self.dispatched = []
        for obj, name, value in (
            (paths, 'DATA_DIR', self.data),
            (engine_mod, 'bound_worktree', Mock(return_value=None)),
            (engine_mod.teams, 'is_team_session', Mock(return_value=False)),
            (engine_mod.teams, 'root_for_worker_session', Mock(return_value=None)),
            (engine_mod.teams, 'resolve_single_model_target', Mock(return_value=None)),
            (engine_mod.team_orchestrator, 'is_team_run_active', Mock(return_value=False)),
            (engine_mod, 'persist_observed', Mock()),
        ):
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.engine = engine_mod.ScheduleEngine(self.board, clock=lambda: self.wall,
                                               followup_dispatcher=self.dispatch)
        self.addCleanup(self.engine.stop)

    def dispatch(self, board, sid, spec):
        self.dispatched.append((sid, spec))
        board.followups[sid] = dict(status='running', client_request_id=spec['request_id'], provider=spec['provider'])

    def watch(self, **fields):
        payload = dict(name='守望', job_kind='async_watch', schedule_kind='once', delay_seconds=30,
                       created_by_session_id='s-1', target_kind='session_followup',
                       target_config={'session_id': 's-1', 'prompt': '读取已完成审批结果'},
                       watch_meta={'external_ids': ['802412']})
        payload.update(fields)
        if payload['schedule_kind'] != 'once':
            payload.pop('delay_seconds', None)
        return store.create_job(payload, now=self.wall)

    def event(self, *, trigger='relay', **fields):
        job = self.watch(**fields)
        run = store.create_manual_run(job['job_id'], now=self.wall)
        entry = engine_mod._Execution(job, run)
        entry.run.update(watch_trigger=trigger)
        body = self.engine._build_watch_callback_payload(entry)
        pending = store.enqueue_watch_callback(job['job_id'], run_id=run['run_id'], trigger=trigger,
                                              target_session_id='s-1', payload=body, now=self.wall,
                                              final_error='探针错误' if trigger == 'probe_error' else None)
        entry.job, event = pending
        return entry, event

    def deliver(self, entry, event):
        event = store.claim_callback_event(event['event_id'], now=self.wall)
        self.assertIsNotNone(event)
        self.engine._deliver_callback_event(entry, event)
        return store.get_callback_event(event['event_id'])

    def test_intent_atomic_and_no_budget_spent_before_ack(self):
        entry, event = self.event()
        job = store.get_job(entry.job['job_id'])
        self.assertEqual((job['status'], job['enabled'], job['next_run_at'], job['wakeup_count']),
                         ('callback_pending', False, None, 0))
        self.assertEqual(store.watch_chain_state(job['root_run_id'])['wakeup_count'], 0)
        self.assertRegex(event['event_id'], r'^wevt_[0-9a-f]{16}$')
        self.assertEqual(event['idempotency_key'], f"{job['job_id']}:{entry.run['run_id']}:relay")
        self.assertEqual(store.get_run(entry.run['run_id'])['watch_trigger'], 'relay')
        self.assertEqual(set(job['pending_callback']), {'event_id', 'status', 'trigger', 'wait_reason', 'attempt_count',
                         'max_attempts', 'next_attempt_at', 'last_error', 'excerpt', 'needs_confirm_unarchive',
                         'needs_confirm_restore_worktree', 'feishu_notify_status'})
        self.assertIn('802412', event['payload']['prompt'])
        self.assertIsNone(store.enqueue_watch_callback(job['job_id'], run_id=entry.run['run_id'], trigger='relay',
                                                     target_session_id='s-1', payload={}, now=self.wall))

    def test_atomic_single_claim_and_ack_idempotence(self):
        entry, event = self.event()
        with ThreadPoolExecutor(max_workers=6) as pool:
            claims = list(pool.map(lambda _: store.claim_callback_event(event['event_id'], now=self.wall), range(6)))
        self.assertEqual(sum(c is not None for c in claims), 1)
        for _ in range(3):
            store.ack_watch_callback(event['event_id'], target_session_id='s-1', request_id='request-1', now=self.wall)
        self.assertEqual(store.get_job(entry.job['job_id'])['wakeup_count'], 1)
        self.assertEqual(store.watch_chain_state(entry.job['root_run_id'])['wakeup_count'], 1)
        self.assertEqual(store.get_run(entry.run['run_id'])['notify_status'], 'suppressed_acked')

    def test_ready_ack_only_never_awaits_or_interrupts(self):
        entry, event = self.event()
        with patch.object(self.engine, '_await_turn', side_effect=AssertionError('must not await')), \
             patch.object(self.engine, '_interrupt', side_effect=AssertionError('must not interrupt')):
            started = time.monotonic()
            delivered = self.deliver(entry, event)
            self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(delivered['status'], 'delivered')
        self.assertEqual(store.get_job(entry.job['job_id'])['status'], 'completed')
        self.assertEqual(store.get_run(entry.run['run_id'])['status'], 'succeeded')
        self.assertEqual(self.board.followups['s-1']['status'], 'running')
        self.assertEqual(self.board.notices, [])
        self.assertEqual(self.dispatched[0][1]['request_id'], 'watch_' + event['event_id'])

    def test_probe_error_ack_pauses_without_redundant_notice(self):
        entry, event = self.event(trigger='probe_error')
        self.deliver(entry, event)
        self.assertEqual(store.get_job(entry.job['job_id'])['status'], 'paused_error')
        self.assertEqual(store.get_run(entry.run['run_id'])['status'], 'failed')
        self.assertEqual(store.get_run(entry.run['run_id'])['error'], '探针错误')

    def test_last_budget_and_expired_stage(self):
        for expired_chain in (False, True):
            with self.subTest(expired_chain=expired_chain):
                self.board.followups.clear()
                entry, event = self.event(max_wakeups=1)
                if expired_chain:
                    self.wall += 30000
                self.deliver(entry, event)
                job = store.get_job(entry.job['job_id'])
                self.assertEqual(job['status'], 'paused')
                self.assertIn(job['watch_meta']['paused_by'], ('limit_expired', 'limit_wakeups'))
        entry, event = self.event()
        # Verify stage expiry trigger resolution without consuming quota yet.
        store.cancel_job_callbacks(entry.job['job_id'])
        fresh = self.watch(ttl_seconds=300, chain_ttl_seconds=600)
        run = store.create_manual_run(fresh['job_id'], now=self.wall)
        self.wall += 301
        _, event = store.enqueue_watch_callback(fresh['job_id'], run_id=run['run_id'], trigger='expired',
            target_session_id='s-1', payload={}, now=self.wall)
        self.assertEqual(event['trigger'], 'stage_expired')

    def test_busy_defers_no_attempt_and_idle_push_delivers(self):
        self.board.sessions['s-1']['status'] = 'running'
        entry, event = self.event()
        parked = self.deliver(entry, event)
        self.assertEqual((parked['status'], parked['wait_reason'], parked['attempt_count']), ('pending', 'session_busy', 0))
        self.assertEqual(store.get_job(entry.job['job_id'])['status'], 'callback_pending')
        self.board.sessions['s-1']['status'] = 'completed'
        self.engine.notify_session_idle('s-1')
        self.engine.tick_once()
        self.until(lambda: store.get_callback_event(event['event_id'])['status'] == 'delivered')
        self.assertEqual(len(self.dispatched), 1)

    def until(self, condition):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if condition():
                return
            threading.Event().wait(.01)
        self.fail('outbox did not settle')

    def test_checkpoint_and_human_input_dead_letter_unconditionally_unread(self):
        for flag in ('needs_input', 'desktop_awaiting_question', 'confirmation_pending'):
            self.board.sessions['s-1'].update(status='running', app_unread=False, **{flag: True})
            entry, event = self.event()
            result = self.deliver(entry, event)
            self.assertEqual(result['wait_reason'], 'checkpoint_blocked')
            self.assertEqual(result['status'], 'dead_letter')
            self.assertTrue(self.board.sessions['s-1']['app_unread'])
            self.board.sessions['s-1'].pop(flag)
        entry, event = self.event()
        with patch.object(engine_mod.teams, 'is_team_session', return_value=True), \
             patch.object(team_orchestrator, 'team_admission_state', return_value='paused_checkpoint'):
            result = self.deliver(entry, event)
        self.assertEqual(result['wait_reason'], 'checkpoint_blocked')
        self.assertEqual(self.dispatched, [])
        engine_mod.persist_observed.assert_called()

    def test_archive_requires_explicit_confirmation(self):
        self.board.archived_sessions['s-1'] = self.wall
        entry, event = self.event()
        result = self.deliver(entry, event)
        self.assertEqual(result['wait_reason'], 'archived_needs_confirm')
        self.assertTrue(store.get_job(entry.job['job_id'])['pending_callback']['needs_confirm_unarchive'])
        self.assertIn('s-1', self.board.archived_sessions)
        self.engine.redeliver_watch_callback(entry.job['job_id'], allow_unarchive=True)
        self.until(lambda: store.get_callback_event(event['event_id'])['status'] == 'delivered')
        self.assertNotIn('s-1', self.board.archived_sessions)

    def test_cleaned_worktree_never_restored_without_confirmation(self):
        entry, event = self.event()
        record = {'managed_by_tower': True, 'status': 'cleaned', 'worktree_path': str(self.data / 'gone')}
        with patch.object(engine_mod, 'bound_worktree', return_value=record), \
             patch.object(engine_mod, 'restore_cleaned_worktree_cwd', return_value=True) as restore:
            result = self.deliver(entry, event)
            self.assertEqual(result['wait_reason'], 'worktree_cleaned_needs_confirm')
            restore.assert_not_called()
            entry.job, event = store.rearm_watch_callback(entry.job['job_id'], allow_restore_worktree=True, now=self.wall)
            self.deliver(entry, event)
            restore.assert_called_once()

    def test_host_archived_error_is_not_auto_retried(self):
        entry, event = self.event()
        with patch.object(self.engine, '_start_host', side_effect=RuntimeError('thread is archived')):
            result = self.deliver(entry, event)
        self.assertEqual((result['status'], result['wait_reason']), ('dead_letter', 'archived_needs_confirm'))

    def test_transient_retry_exact_backoff_and_exhaustion_no_switch(self):
        entry, event = self.event()
        with patch.object(self.engine, '_start_host', side_effect=RuntimeError('token expired')), \
             patch.object(self.engine, 'verify_alternate_channel_ready', wraps=self.engine.verify_alternate_channel_ready) as gate:
            for attempt, delay in enumerate((10, 30, 120, 300), 1):
                result = self.deliver(entry, event)
                self.assertEqual((result['attempt_count'], result['status']), (attempt, 'pending'))
                self.assertEqual(result['next_attempt_at'], self.wall + delay)
                self.wall += delay
            result = self.deliver(entry, event)
        self.assertEqual((result['status'], result['attempt_count'], result['wait_reason']), ('dead_letter', 5, 'retry_exhausted'))
        self.assertEqual(gate.call_count, 5)
        self.assertTrue(self.board.sessions['s-1']['app_unread'])
        self.assertEqual(store.get_job(entry.job['job_id'])['wakeup_count'], 0)

    def test_missing_and_trae_permanent_unreachable(self):
        for provider in (None, 'trae'):
            entry, event = self.event()
            if provider is None:
                self.board.sessions.pop('s-1', None)
            else:
                self.board.sessions['s-1'] = dict(session_id='s-1', provider=provider, status='completed')
            result = self.deliver(entry, event)
            self.assertEqual(result['wait_reason'], 'permanent_unreachable')
            self.assertTrue(self.board.sessions['s-1']['app_unread'])
        self.assertEqual(self.dispatched, [])

    def test_team_worker_rehome_and_read_only_hydration(self):
        entry, event = self.event()
        self.board.sessions.clear()
        record = {'state': {'status': 'completed', 'cwd': str(self.data)}, 'config': {'name': '编队'}, 'updated_at': self.wall}
        with patch.object(engine_mod.teams, 'is_team_session', side_effect=lambda sid: sid == 'root-1'), \
             patch.object(engine_mod.teams, 'root_for_worker_session', return_value='root-1'), \
             patch.object(engine_mod.teams, 'get_team_session', return_value=record) as read, \
             patch.object(team_orchestrator, 'team_admission_state', return_value='idle'), \
             patch.object(self.engine, '_start_team', return_value=True) as start:
            result = self.deliver(entry, event)
            self.assertEqual(start.call_args.args[1], 'root-1')
            read.assert_called_once_with('root-1', data_dir=self.data, allow_migration=False)
        self.assertEqual(result['delivered_session_id'], 'root-1')
        self.assertIn('root-1', self.board.sessions)

    def test_stale_running_uses_transient_backoff(self):
        entry, event = self.event()
        with patch.object(engine_mod.teams, 'is_team_session', return_value=True), \
             patch.object(team_orchestrator, 'team_admission_state', return_value='stale_running'):
            result = self.deliver(entry, event)
        self.assertEqual((result['status'], result['attempt_count'], result['next_attempt_at']), ('pending', 1, self.wall + 10))

    def test_pause_delete_cancel_outbox_without_spending_budget(self):
        for action in ('pause', 'delete', 'session'):
            entry, event = self.event()
            if action == 'pause':
                store.pause_job(entry.job['job_id'])
            elif action == 'delete':
                store.delete_job(entry.job['job_id'])
            else:
                store.pause_session_watches('s-1', reason='用户停止', now=self.wall)
            self.assertEqual(store.get_callback_event(event['event_id'])['status'], 'canceled')
            self.assertEqual(store.watch_chain_state(entry.job['root_run_id'])['wakeup_count'], 0)
            self.assertIsNone(store.claim_callback_event(event['event_id'], now=self.wall))

    def test_restart_recovery_inflight_and_unknown_receipt(self):
        entry, event = self.event()
        store.claim_callback_event(event['event_id'], now=self.wall)
        self.engine._recover_callback_outbox()
        self.assertEqual(store.get_callback_event(event['event_id'])['status'], 'pending')
        store.claim_callback_event(event['event_id'], now=self.wall)
        store.update_run(entry.run['run_id'], request_id='reserved-request')
        with patch.object(self.engine, '_transcript_result', return_value=(False, '', False)):
            self.engine._recover_callback_outbox()
        self.assertEqual(store.get_callback_event(event['event_id'])['wait_reason'], 'delivery_unknown')
        self.assertEqual(self.dispatched, [])

    def test_restart_real_transcript_receipt_acks_without_redelivery(self):
        entry, event = self.event()
        store.claim_callback_event(event['event_id'], now=self.wall)
        store.update_run(entry.run['run_id'], request_id='accepted-request')
        with patch.object(self.engine, '_transcript_result', return_value=(True, 'answer', False)):
            self.engine._recover_callback_outbox()
        self.assertEqual(store.get_callback_event(event['event_id'])['status'], 'delivered')
        self.assertEqual(store.get_job(entry.job['job_id'])['wakeup_count'], 1)
        self.assertEqual(self.dispatched, [])

    def test_transfer_retains_event_idempotency_and_does_not_reprobe(self):
        entry, event = self.event()
        self.board.sessions['s-2'] = dict(session_id='s-2', provider='claude', status='completed')
        result = self.deliver(entry, event)  # delivered events cannot transfer
        with self.assertRaises(store.ScheduleValidationError):
            self.engine.transfer_watch_callback(entry.job['job_id'], target_session_id='s-2')
        self.board.followups.clear()
        entry, event = self.event()
        store.dead_letter_watch_callback(event['event_id'], wait_reason='checkpoint_blocked', error='blocked', now=self.wall)
        with patch.object(self.engine, '_run_script', side_effect=AssertionError('must not reprobe')):
            self.engine.transfer_watch_callback(entry.job['job_id'], target_session_id='s-2')
            self.until(lambda: store.get_callback_event(event['event_id'])['status'] == 'delivered')
        result = store.get_callback_event(event['event_id'])
        self.assertEqual(result['idempotency_key'], event['idempotency_key'])
        self.assertEqual(result['delivered_session_id'], 's-2')

    def test_summary_list_and_retired_worker_guard_include_pending(self):
        entry, event = self.event()
        self.assertEqual(store.summary_counts()['callback_pending'], 1)
        self.assertEqual(len(store.list_active_watches('s-1', include_paused=True)), 1)
        self.assertEqual(store.list_active_watches('s-1'), [])
        self.assertTrue(store.has_active_job_for_session(['s-1']))
        self.assertIn('pending_callback', store.list_jobs(status='callback_pending')[0])
        self.assertEqual(store.list_watches_by_session()['s-1'][0]['pending_callback']['event_id'], event['event_id'])

    def test_board_idle_hook_does_not_initialize_scheduler(self):
        board = Mock()
        board._scheduler = None
        Board.notify_scheduler_session_idle(board, 's-1')
        board.scheduler_engine.assert_not_called()
        board._scheduler = Mock()
        Board.notify_scheduler_session_idle(board, 's-1')
        board._scheduler.notify_session_idle.assert_called_once_with('s-1')

    def test_optional_feishu_failure_never_prevents_dead_letter(self):
        entry, event = self.event()
        self.board.sessions['s-1']['needs_input'] = True
        self.board.feishu_service = Mock(return_value=Mock(send_schedule_notice=Mock(side_effect=RuntimeError('offline'))))
        result = self.deliver(entry, event)
        self.assertEqual(result['status'], 'dead_letter')
        self.assertEqual(result['payload']['feishu_notify_status'], 'failed')
        self.assertTrue(self.board.sessions['s-1']['app_unread'])

    def test_rearm_confirmation_flags_reset_and_reject_invalid(self):
        entry, event = self.event()
        store.dead_letter_watch_callback(event['event_id'], wait_reason='archived_needs_confirm', error='archived', now=self.wall)
        _, result = store.rearm_watch_callback(entry.job['job_id'], allow_unarchive=True, now=self.wall)
        self.assertTrue(result['payload']['allow_unarchive'])
        _, result = store.rearm_watch_callback(entry.job['job_id'], now=self.wall)
        self.assertTrue(result['payload']['allow_unarchive'])
        self.assertEqual((result['attempt_count'], result['wait_reason'], result['last_error']), (0, '', None))
        with self.assertRaises(store.ScheduleValidationError):
            store.rearm_watch_callback(entry.job['job_id'], allow_unarchive='true')

    def test_stage_change_resets_stagnant_but_preserves_verified_hashes(self):
        job = self.watch()
        store.record_watch_check(job['job_id'], checked_at=self.wall, excerpt='审批中')
        store.update_watch_stagnant_meta(job['job_id'], {'stagnant_judge_calls': 3, 'stagnant_unavailable_calls': 3,
                                                      'stagnant_verified_hashes': ['verified']})
        changed = store.record_watch_check(job['job_id'], checked_at=self.wall + 1, excerpt='审批通过 待执行')
        meta = changed['watch_meta']
        self.assertEqual((meta['stagnant_judge_calls'], meta['stagnant_unavailable_calls']), (0, 0))
        self.assertEqual(meta['stagnant_verified_hashes'], ['verified'])
        self.assertNotEqual(meta['baseline_output_hash'], meta['last_output_hash'])

    def test_v4_database_auto_migrates_without_cascade_deleting_runs(self):
        job = self.watch()
        run = store.create_manual_run(job['job_id'], now=self.wall)
        # Manufacture the previous schema with an old CHECK and keep its run FK.
        with store._connection() as conn:
            conn.execute('PRAGMA foreign_keys=OFF')
            with conn:
                cols = [r['name'] for r in conn.execute('PRAGMA table_info(schedule_jobs)')]
                col_list = ','.join(cols)
                old_columns = store._SCHEDULE_JOBS_COLUMNS.replace(", 'callback_pending'", '')
                conn.execute('CREATE TABLE old_jobs (' + old_columns + ')')
                conn.execute(f'INSERT INTO old_jobs ({col_list}) SELECT {col_list} FROM schedule_jobs')
                conn.execute('DROP TABLE schedule_jobs')
                conn.execute('ALTER TABLE old_jobs RENAME TO schedule_jobs')
                conn.execute('DROP TABLE schedule_callback_outbox')
                conn.execute('PRAGMA user_version=4')
            conn.execute('PRAGMA foreign_keys=ON')
            store._migrate(conn)
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 5)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual(store.get_run(run['run_id'])['job_id'], job['job_id'])
        self.assertIsNotNone(store.enqueue_watch_callback(job['job_id'], run_id=run['run_id'], trigger='relay',
                                                        target_session_id='s-1', payload={}, now=self.wall))

    def test_transfer_new_session_pending_launch_is_not_recreated(self):
        entry, event = self.event()
        store.dead_letter_watch_callback(event['event_id'], wait_reason='checkpoint_blocked', error='blocked', now=self.wall)
        def launch(item, *args):
            store.update_callback_payload(item.callback_event_id, {'new_session_launch_id': 'launch-1',
                                          'new_session_launch_started_at': self.wall})
            return False
        with patch.object(self.engine, '_launch_session', side_effect=launch) as start, \
             patch.object(self.engine, '_await_turn', side_effect=AssertionError('must not await')):
            self.engine.transfer_watch_callback(entry.job['job_id'], new_session=True, host='claude', cwd=str(self.data))
            self.until(lambda: store.get_callback_event(event['event_id'])['wait_reason'] == 'new_session_starting')
            self.wall += 15
            self.board.sessions['new-1'] = dict(session_id='new-1', provider='claude', status='running', launch_id='launch-1')
            self.engine.tick_once()
            self.until(lambda: store.get_callback_event(event['event_id'])['status'] == 'delivered')
            start.assert_called_once()
        self.assertEqual(store.get_callback_event(event['event_id'])['delivered_session_id'], 'new-1')
        self.assertEqual(self.dispatched, [])

    def test_ack_after_concurrent_pause_preserves_business_turn(self):
        entry, event = self.event()
        def pause_after_accept(*args):
            accepted = self.dispatch(*args)
            store.pause_job(entry.job['job_id'])
            return accepted
        with patch.object(self.engine, 'followup_dispatcher', side_effect=pause_after_accept), \
             patch.object(self.engine, '_interrupt', side_effect=AssertionError('must not interrupt')):
            result = self.deliver(entry, event)
        self.assertEqual(result['status'], 'delivered')
        self.assertEqual(store.get_job(entry.job['job_id'])['status'], 'paused')
        self.assertEqual(store.get_job(entry.job['job_id'])['wakeup_count'], 1)
        self.assertEqual(store.get_run(entry.run['run_id'])['status'], 'succeeded')

    def test_native_archive_guard_prevents_bridge_auto_unarchive(self):
        entry, event = self.event()
        with patch('tatai.hosts.codex.app._is_archived_rollout', return_value=True), \
             patch.object(self.engine, '_start_host') as start:
            result = self.deliver(entry, event)
        self.assertEqual(result['wait_reason'], 'archived_needs_confirm')
        start.assert_not_called()

    def test_transient_probe_higher_breaker_is_effective_not_permanent_config(self):
        job = self.watch(target_kind='script_check', target_config={
            'script_type': 'py', 'condition': 'exit_zero', 'escalate_target': {
                'target_kind': 'session_followup', 'target_config': {'session_id': 's-1', 'prompt': '核验审批'}}},
            script_content='print("未完成")', schedule_kind='interval', interval_seconds=30,
            max_consecutive_failures=2)
        with patch.object(engine_mod.watch_observer, 'is_transient_probe_error', return_value=True, create=True), \
             patch.object(self.engine, '_run_script', side_effect=lambda *a: {'status': 'failed', 'exit_code': 255,
                'stdout_tail': '', 'stderr_tail': 'Connection timed out', 'error': '连接超时', 'triggered_condition': False}):
            for attempt in range(1, 6):
                run = store.create_manual_run(job['job_id'], now=self.wall)
                self.engine._script(engine_mod._Execution(store.get_job(job['job_id']), run))
                current = store.get_job(job['job_id'])
                self.assertEqual(current['status'], 'active')
                self.assertEqual(current['consecutive_failures'], attempt)
                self.assertEqual(current['max_consecutive_failures'], 2)
                self.assertEqual(current['next_run_at'], self.wall + min(30 * 2 ** min(attempt, 4), 600))

    def test_team_admission_state_all_classes_read_only(self):
        cases = [(None, False, 'not_team'), ({'enabled': False}, True, 'disabled'),
                 ({'status': 'paused_checkpoint'}, True, 'paused_checkpoint'),
                 ({'status': 'running'}, False, 'stale_running'),
                 ({'status': 'running'}, True, 'running'), ({'status': 'completed'}, False, 'idle')]
        for state, active, expected in cases:
            with self.subTest(expected=expected), \
                 patch.object(engine_mod.teams, 'get_team_session', return_value=None if state is None else {'state': state}) as read, \
                 patch.object(team_orchestrator, 'is_team_run_active', return_value=active):
                self.assertEqual(team_orchestrator.team_admission_state('root-1'), expected)
                read.assert_called_once_with('root-1', allow_migration=False)

    def test_explicit_receipt_survives_restart_and_acks_once(self):
        entry, event = self.event()
        store.claim_callback_event(event['event_id'], now=self.wall)
        with store._connection(write=True) as conn:
            store._update(conn, 'schedule_callback_outbox', 'event_id', event['event_id'],
                          {'delivered_request_id': 'real-request', 'delivered_session_id': 's-1'})
        with patch.object(engine_mod.turn_triggers, 'load_session_triggers', return_value={'real-request': {'kind': 'async_watch'}}):
            self.engine._recover_callback_outbox()
            self.engine._recover_callback_outbox()
        self.assertEqual(store.get_callback_event(event['event_id'])['status'], 'delivered')
        self.assertEqual(store.watch_chain_state(entry.job['root_run_id'])['wakeup_count'], 1)

    def test_dedupe_blocks_new_watch_until_callback_settles(self):
        entry, event = self.event(dedupe_key='same-external-job')
        same = self.watch(dedupe_key='same-external-job')
        self.assertEqual(same['job_id'], entry.job['job_id'])
        self.assertEqual(same['status'], 'callback_pending')

    def test_stage_signature_baseline_and_last_are_tracked(self):
        job = self.watch()
        with patch.object(engine_mod.watch_observer, 'extract_stage_signature', side_effect=['approval', 'execution'], create=True):
            store.record_watch_check(job['job_id'], checked_at=self.wall, excerpt='审批中')
            changed = store.record_watch_check(job['job_id'], checked_at=self.wall + 1, excerpt='待执行')
        self.assertEqual(changed['watch_meta']['baseline_stage_key'], 'approval')
        self.assertEqual(changed['watch_meta']['last_stage_key'], 'execution')

    def test_pending_callback_mutation_requires_recovery_actions(self):
        entry, event = self.event()
        for action in (lambda: store.resume_job(entry.job['job_id']),
                       lambda: store.extend_watch(entry.job['job_id']),
                       lambda: store.update_job(entry.job['job_id'], {'enabled': True})):
            with self.assertRaises(store.ScheduleValidationError):
                action()
        self.assertEqual(store.get_callback_event(event['event_id'])['status'], 'pending')

    def test_default_host_watch_does_not_use_unconditional_worktree_restore_wrapper(self):
        entry, event = self.event()
        self.engine.followup_dispatcher = None
        with patch.object(engine_mod.dispatch, 'launch_cli_followup_spec', side_effect=AssertionError('unsafe restore wrapper')), \
             patch.object(engine_mod.dispatch, '_launch_cli_followup_spec') as launch:
            result = self.deliver(entry, event)
            launch.assert_called_once()
        self.assertEqual(result['status'], 'delivered')

    def test_empty_store_archive_guard_is_safe(self):
        self.assertFalse(store.has_active_job_for_session(['s-1']))

    def test_no_budget_probe_parks_without_external_callback(self):
        first = self.watch(max_wakeups=1)
        sibling = self.watch(root_run_id=first['root_run_id'])
        store.consume_watch_wakeup(first['job_id'], now=self.wall)
        run = store.create_manual_run(sibling['job_id'], now=self.wall)
        result = store.enqueue_watch_callback(sibling['job_id'], run_id=run['run_id'], trigger='relay',
                                              target_session_id='s-1', payload={}, now=self.wall)
        self.assertIsNone(result)
        current = store.get_job(sibling['job_id'])
        self.assertEqual((current['status'], current['wakeup_count']), ('paused', 0))
        self.assertEqual(current['watch_meta']['paused_by'], 'limit_wakeups')

    def test_checkpoint_second_admission_check_does_not_loop(self):
        entry, event = self.event()
        with patch.object(engine_mod.teams, 'is_team_session', return_value=True), \
             patch.object(team_orchestrator, 'team_admission_state', side_effect=['idle', 'paused_checkpoint']), \
             patch.object(self.engine, '_start_team', return_value=False):
            result = self.deliver(entry, event)
        self.assertEqual(result['wait_reason'], 'checkpoint_blocked')
        self.assertEqual(result['attempt_count'], 0)

    def test_same_chain_pending_callbacks_reserve_without_consuming_budget(self):
        entry, event = self.event(max_wakeups=1)
        sibling = self.watch(root_run_id=entry.job['root_run_id'])
        run = store.create_manual_run(sibling['job_id'], now=self.wall)
        self.assertIsNone(store.enqueue_watch_callback(sibling['job_id'], run_id=run['run_id'], trigger='relay',
                                                     target_session_id='s-1', payload={}, now=self.wall))
        self.assertEqual(store.watch_chain_state(entry.job['root_run_id'])['wakeup_count'], 0)
        self.deliver(entry, event)
        self.assertEqual(store.watch_chain_state(entry.job['root_run_id'])['wakeup_count'], 1)

    def test_retry_exhaustion_is_atomic_not_an_immediately_due_pending_event(self):
        entry, event = self.event()
        with store._connection(write=True) as conn:
            store._update(conn, 'schedule_callback_outbox', 'event_id', event['event_id'], {'attempt_count': 4})
        store.claim_callback_event(event['event_id'], now=self.wall)
        result = store.defer_watch_callback(event['event_id'], wait_reason='channel_unavailable',
                                          next_attempt_at=None, error='offline', now=self.wall)
        self.assertEqual((result['status'], result['wait_reason']), ('dead_letter', 'retry_exhausted'))
        self.assertEqual(store.claim_due_callback_events(self.wall), [])

    def test_transfer_new_session_infers_valid_host_and_existing_workspace(self):
        for scenario in ('team', 'cleaned', 'missing', 'unknown'):
            with self.subTest(scenario=scenario):
                self.board.followups.clear()
                self.board.sessions['s-1'] = {'session_id': 's-1', 'provider': 'team' if scenario == 'team' else 'unknown',
                                              'status': 'completed', 'cwd': str(self.data / 'gone')}
                if scenario == 'missing':
                    self.board.sessions.pop('s-1')
                entry, event = self.event()
                store.dead_letter_watch_callback(event['event_id'], wait_reason='delivery_unknown', error='unknown')
                record = {'managed_by_tower': True, 'status': 'cleaned', 'worktree_path': str(self.data / 'gone'),
                          'repo_root': str(self.data)} if scenario == 'cleaned' else None
                team_record = {'state': {'cwd': str(self.data / 'gone'), 'project_dir': str(self.data)}}
                with patch.object(engine_mod, 'bound_worktree', return_value=record), \
                     patch.object(engine_mod.teams, 'get_team_session', return_value=team_record), \
                     patch.object(self.engine, '_submit_callback_event'):
                    result = self.engine.transfer_watch_callback(entry.job['job_id'], new_session=True)
                config = store.get_callback_event(event['event_id'])['payload']['new_session_config']
                self.assertEqual((config['host'], config['cwd']), ('codex', str(self.data)))
                self.assertEqual(result['status'], 'callback_pending')

    def test_archived_and_cleaned_combined_and_sequential_confirmation(self):
        for sequential in (False, True):
            with self.subTest(sequential=sequential):
                self.board.followups.clear()
                self.board.archived_sessions['s-1'] = self.wall
                entry, event = self.event()
                record = {'managed_by_tower': True, 'status': 'cleaned', 'worktree_path': str(self.data / 'gone')}
                with patch.object(engine_mod, 'bound_worktree', return_value=record), \
                     patch.object(engine_mod, 'restore_cleaned_worktree_cwd', return_value=True) as restore:
                    result = self.deliver(entry, event)
                    flags = store.get_job(entry.job['job_id'])['pending_callback']
                    self.assertTrue(flags['needs_confirm_unarchive'])
                    self.assertTrue(flags['needs_confirm_restore_worktree'])
                    restore.assert_not_called()
                    if sequential:
                        entry.job, event = store.rearm_watch_callback(entry.job['job_id'], allow_unarchive=True, now=self.wall)
                        result = self.deliver(entry, event)
                        self.assertEqual(result['wait_reason'], 'worktree_cleaned_needs_confirm')
                        self.assertIn('s-1', self.board.archived_sessions)
                        entry.job, event = store.rearm_watch_callback(entry.job['job_id'], allow_restore_worktree=True, now=self.wall)
                    else:
                        entry.job, event = store.rearm_watch_callback(entry.job['job_id'], allow_unarchive=True,
                                                                    allow_restore_worktree=True, now=self.wall)
                    flags = store.get_job(entry.job['job_id'])['pending_callback']
                    self.assertFalse(flags['needs_confirm_unarchive'])
                    self.assertFalse(flags['needs_confirm_restore_worktree'])
                    result = self.deliver(entry, event)
                    self.assertEqual(result['status'], 'delivered')
                    self.assertNotIn('s-1', self.board.archived_sessions)
                    restore.assert_called_once()

    def test_codex_archive_race_is_rechecked_inside_gc_admission(self):
        from contextlib import contextmanager
        from tatai.hosts.codex import app
        inside = [False]
        @contextmanager
        def admission(*args):
            inside[0] = True
            yield
            inside[0] = False
        entry, event = self.event()
        with patch.object(engine_mod, 'worktree_gc_admission', admission), \
             patch.object(app, '_is_archived_rollout', side_effect=lambda sid: inside[0]), \
             patch.object(self.engine, '_start_host') as start:
            result = self.deliver(entry, event)
        start.assert_not_called()
        self.assertEqual((result['status'], result['wait_reason']), ('dead_letter', 'archived_needs_confirm'))
        self.assertTrue(store.get_job(entry.job['job_id'])['pending_callback']['needs_confirm_unarchive'])

    def test_rearm_and_transfer_clear_stale_request_and_receipts_before_restart(self):
        for transfer in (False, True):
            entry, event = self.event()
            store.update_run(entry.run['run_id'], request_id='stale-request')
            with store._connection(write=True) as conn:
                store._update(conn, 'schedule_callback_outbox', 'event_id', event['event_id'],
                              dict(delivered_request_id='stale-request', delivered_session_id='old-sid'))
            store.dead_letter_watch_callback(event['event_id'], wait_reason='delivery_unknown', error='unknown')
            store.update_callback_payload(event['event_id'], {'allow_unarchive': True, 'allow_restore_worktree': True,
                'needs_confirm_unarchive': True, 'needs_confirm_restore_worktree': True})
            if transfer:
                _, event = store.transfer_watch_callback_target(entry.job['job_id'], target_session_id='s-2')
                self.assertFalse(event['payload']['allow_unarchive'])
                self.assertFalse(event['payload']['allow_restore_worktree'])
            else:
                _, event = store.rearm_watch_callback(entry.job['job_id'])
                self.assertTrue(event['payload']['allow_unarchive'])
            self.assertIsNone(store.get_run(entry.run['run_id'])['request_id'])
            self.assertIsNone(event['delivered_request_id'])
            self.assertIsNone(event['delivered_session_id'])
            store.claim_callback_event(event['event_id'])
            with patch.object(self.engine, '_transcript_result', side_effect=AssertionError('stale transcript')):
                self.engine._recover_callback_outbox()
            self.assertEqual(store.get_callback_event(event['event_id'])['status'], 'pending')

    def test_restart_new_session_launch_recovery_never_reads_original_transcript(self):
        for scenario in ('bound', 'pending', 'active', 'error', 'expired', 'disappeared'):
            with self.subTest(scenario=scenario):
                entry, event = self.event()
                store.update_callback_payload(event['event_id'], {'new_session_launch_id': 'launch-1',
                    'new_session_launch_started_at': self.wall - (301 if scenario == 'expired' else 10)})
                store.update_run(entry.run['run_id'], request_id='launch_launch-1')
                store.claim_callback_event(event['event_id'])
                sid = 's-new' if scenario == 'bound' else None
                state = {} if scenario == 'disappeared' else {'pending': True}
                if scenario == 'active':
                    state = {'status': 'running'}
                if scenario == 'error':
                    state['error'] = 'launch failed'
                with patch.object(self.engine, '_find_launch', return_value=(sid, state)) as find, \
                     patch.object(self.engine, '_transcript_result', side_effect=AssertionError('old transcript')):
                    self.engine._recover_callback_outbox()
                find.assert_called_once_with('launch-1')
                result = store.get_callback_event(event['event_id'])
                if scenario == 'bound':
                    self.assertEqual((result['status'], result['delivered_session_id'], result['delivered_request_id']),
                                     ('delivered', 's-new', 'launch_launch-1'))
                elif scenario in ('pending', 'active'):
                    self.assertEqual((result['status'], result['wait_reason'], result['attempt_count']),
                                     ('pending', 'new_session_starting', 0))
                    self.assertEqual(result['next_attempt_at'], self.wall + 15)
                else:
                    self.assertEqual((result['status'], result['wait_reason']), ('dead_letter', 'delivery_unknown'))

    def test_stopped_new_launch_defers_known_pending_instead_of_unknown(self):
        entry, event = self.event()
        store.update_callback_payload(event['event_id'], {'new_session_config': {'host': 'codex', 'cwd': str(self.data)}})
        def launching(*args):
            store.update_callback_payload(event['event_id'], {'new_session_launch_id': 'launch-1',
                'new_session_launch_started_at': self.wall})
            entry.run['request_id'] = 'launch_launch-1'
            raise engine_mod._Stopped()
        with patch.object(self.engine, '_launch_session', side_effect=launching), \
             patch.object(self.engine, '_find_launch', return_value=(None, {'pending': True})):
            with self.assertRaises(engine_mod._Stopped):
                self.deliver(entry, event)
        result = store.get_callback_event(event['event_id'])
        self.assertEqual((result['status'], result['wait_reason']), ('pending', 'new_session_starting'))

    def test_stopped_new_launch_disappeared_is_unknown_not_safely_retryable(self):
        entry, event = self.event()
        store.update_callback_payload(event['event_id'], {'new_session_config': {'host': 'codex', 'cwd': str(self.data)}})
        def launching(*args):
            store.update_callback_payload(event['event_id'], {'new_session_launch_id': 'launch-1',
                'new_session_launch_started_at': self.wall})
            entry.run['request_id'] = 'launch_launch-1'
            raise engine_mod._Stopped()
        with patch.object(self.engine, '_launch_session', side_effect=launching), \
             patch.object(self.engine, '_find_launch', return_value=(None, {})):
            with self.assertRaises(engine_mod._Stopped):
                self.deliver(entry, event)
        result = store.get_callback_event(event['event_id'])
        self.assertEqual((result['status'], result['wait_reason']), ('dead_letter', 'delivery_unknown'))
