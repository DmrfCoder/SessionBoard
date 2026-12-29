"""Isolated periodic timers, durable coalescing and fail-visible transcript projection."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import schedule_store as store, schedule_engine as engine, turn_triggers as triggers, transcripts
from tatai.storage.conn_pool import close_pooled_connections


class PeriodicWatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.addCleanup(close_pooled_connections)
        patcher = patch.object(paths, 'DATA_DIR', self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = time.time()
        self.board = SimpleNamespace(data_dir=self.data, sessions={}, bump_event_seq=Mock())

    def watch(self, **overrides):
        payload = dict(name='周期守望', job_kind='async_watch', target_kind='session_followup',
                       interval_seconds=180, target_config=dict(session_id='s-1', prompt='检查已提交的审批单'),
                       watch_meta={'backoff_intervals': [180, 300, 600]})
        payload.update(overrides)
        return store.create_job(payload, now=self.now)

    def enqueue(self, job, now=None, trigger='periodic_check', racing=False):
        now = self.now if now is None else now
        if racing:
            with store._connection(write=True) as conn:
                run = store._new_run(job['job_id'], now, 'manual', 'running', now)
                store._insert(conn, 'schedule_runs', run)
            run = store.get_run(run['run_id'])
        else:
            run = store.create_manual_run(job['job_id'], now=now)
        result = store.enqueue_watch_callback(job['job_id'], run_id=run['run_id'], trigger=trigger,
                                              target_session_id='s-1', payload={}, now=now)
        return run, result[1] if result else None

    def trigger(self, job=None, run=None, **extra):
        payload = triggers.build_async_watch_trigger(job or {}, run or {}, prompt='查审批',
                                                    context={'watch_trigger': 'periodic_check'})
        payload.update(extra)
        return payload

    def project(self, tail, trigger=None, boundary=False):
        start = triggers.make_system_trigger_message(trigger or self.trigger(), request_id='r-1', timestamp=10)
        messages = [start, *tail]
        if boundary:
            messages.append({'role': 'user', 'text': '真实追问'})
        before = deepcopy(messages)
        result = triggers.project_system_trigger_messages(self.board, 's-1', messages)
        self.assertEqual(messages, before, 'raw transcript must not be mutated')
        return result

    def test_constants_and_recognition(self):
        self.assertEqual(store.DEFAULT_PERIODIC_WATCH_BACKOFF, (180, 300, 600))
        self.assertEqual(store.DEFAULT_PERIODIC_WATCH_INTERVAL, 180)
        self.assertEqual(store.DEFAULT_PERIODIC_WATCH_MAX_WAKEUPS, 24)
        self.assertEqual(store.MAX_PERIODIC_WATCH_WAKEUPS, 48)
        self.assertFalse(store.is_periodic_watch({}))
        self.assertTrue(store.is_periodic_watch(self.watch()))

    def test_default_periodic_and_once_compatibility(self):
        job = self.watch()
        self.assertEqual((job['schedule_kind'], job['max_wakeups']), ('interval', 24))
        once = self.watch(interval_seconds=None, watch_meta={}, delay_seconds=30)
        self.assertEqual((once['schedule_kind'], once['max_wakeups']), ('once', 8))
        with self.assertRaises(store.ScheduleValidationError):
            self.watch(interval_seconds=None, watch_meta={}, delay_seconds=30, max_wakeups=21)

    def test_explicit_periodic_default_interval_and_fixed_interval(self):
        job = self.watch(schedule_kind='interval', interval_seconds=None, watch_meta={})
        self.assertEqual(job['interval_seconds'], 180)
        fixed = self.watch(interval_seconds=90, watch_meta={})
        self.assertNotIn('backoff_intervals', fixed['watch_meta'])
        run, event = self.enqueue(fixed)
        current, _ = store.ack_watch_callback(event['event_id'], target_session_id='s-1', request_id='fixed', now=self.now)
        self.assertEqual(current['next_run_at'], self.now + 90)

    def test_backoff_only_infers_interval(self):
        job = self.watch(interval_seconds=None, watch_meta={'backoff_intervals': [45, 90]})
        self.assertEqual((job['schedule_kind'], job['interval_seconds']), ('interval', 45))

    def test_periodic_validation(self):
        for count in (0, 49, True):
            with self.subTest(count=count), self.assertRaises(store.ScheduleValidationError):
                self.watch(max_wakeups=count)
        for count in (1, 21, 48):
            self.assertEqual(self.watch(max_wakeups=count)['max_wakeups'], count)
        for intervals in ([], [30] * 9, [29], [3601], [True], [30.5], '180', {'bad': 180}):
            with self.subTest(intervals=intervals), self.assertRaises(store.ScheduleValidationError):
                self.watch(watch_meta={'backoff_intervals': intervals})

    def test_backoff_progression_and_ack_idempotency(self):
        job = self.watch()
        now = self.now
        for count, delay in enumerate((180, 300, 600, 600), 1):
            run, event = self.enqueue(job, now)
            self.assertEqual(store.get_job(job['job_id'])['wakeup_count'], count - 1)
            current, delivered = store.ack_watch_callback(event['event_id'], target_session_id='s-1',
                                                         request_id=f'r-{count}', now=now)
            self.assertEqual((current['status'], current['enabled']), ('active', True))
            self.assertEqual(current['next_run_at'], now + delay)
            self.assertEqual(current['watch_meta']['check_count'], count)
            self.assertEqual(current['watch_meta']['last_check_request_id'], f'r-{count}')
            self.assertEqual(store.watch_chain_state(job['root_run_id'])['wakeup_count'], count)
            self.assertEqual(store.get_run(run['run_id'])['status'], 'succeeded')
            again, _ = store.ack_watch_callback(event['event_id'], target_session_id='s-1', request_id=f'r-{count}', now=now)
            self.assertEqual(again['wakeup_count'], count)
            now = current['next_run_at']

    def test_queue_coalescing(self):
        job = self.watch()
        first_run, first = self.enqueue(job)
        second_run, second = self.enqueue(job, self.now + 1, racing=True)
        self.assertIsNotNone(second)
        self.assertEqual(store.get_callback_event(first['event_id'])['status'], 'canceled')
        self.assertEqual(store.get_run(first_run['run_id'])['status'], 'canceled')
        self.assertEqual(store.get_job(job['job_id'])['wakeup_count'], 0)
        pending = [event for event in store.list_callback_events() if event['status'] == 'pending']
        self.assertEqual([event['event_id'] for event in pending], [second['event_id']])
        self.assertIsNone(store.ack_watch_callback(first['event_id'], target_session_id='s-1', request_id='old', now=self.now))

    def test_delivering_or_deadletter_never_superseded(self):
        for status in ('delivering', 'dead_letter'):
            with self.subTest(status=status):
                job = self.watch()
                _, event = self.enqueue(job)
                if status == 'delivering':
                    store.claim_callback_event(event['event_id'], now=self.now)
                else:
                    store.dead_letter_watch_callback(event['event_id'], wait_reason='checkpoint', error='需用户确认', now=self.now)
                _, replacement = self.enqueue(job, self.now + 1, racing=True)
                self.assertIsNone(replacement)
                self.assertEqual(store.get_callback_event(event['event_id'])['status'], status)

    def test_ack_caps_next_run_at_expiry(self):
        job = self.watch(ttl_seconds=60)
        _, event = self.enqueue(job)
        current, _ = store.ack_watch_callback(event['event_id'], target_session_id='s-1', request_id='r', now=self.now)
        self.assertEqual(current['next_run_at'], job['expires_at'])

    def test_ack_expiry_and_budget_never_rearm(self):
        for fields, ack_delay in (({'ttl_seconds': 60}, 60), ({'chain_ttl_seconds': 60}, 60), ({'max_wakeups': 1}, 0)):
            with self.subTest(fields=fields):
                job = self.watch(**fields)
                _, event = self.enqueue(job)
                current, _ = store.ack_watch_callback(event['event_id'], target_session_id='s-1', request_id='r',
                                                       now=self.now + ack_delay)
                self.assertFalse(current['enabled'])
                self.assertIsNone(current['next_run_at'])
                self.assertNotEqual(current['status'], 'active')

    def test_manual_run_active_and_busy_guard(self):
        job = self.watch()
        run = store.create_manual_run(job['job_id'], now=self.now)
        self.assertEqual(run['trigger_source'], 'manual')
        self.assertEqual(run['scheduled_for'], self.now)
        with self.assertRaises(store.ScheduleValidationError):
            store.create_manual_run(job['job_id'], now=self.now)
        executor = engine.ScheduleEngine.__new__(engine.ScheduleEngine)
        executor.clock = lambda: self.now
        executor._wake_watch = Mock()
        executor._watch_now = lambda entry: self.now
        executor._execute_phase(engine._Execution(job, run), False, False)
        self.assertEqual(executor._wake_watch.call_args.args[1], 'periodic_check')

    def test_engine_final_budget_check_visible_expired(self):
        job = self.watch(max_wakeups=1)
        run = store.create_manual_run(job['job_id'], now=self.now)
        executor = engine.ScheduleEngine.__new__(engine.ScheduleEngine)
        executor._wake_watch = Mock()
        executor._watch_now = lambda entry: self.now
        executor._execute_phase(engine._Execution(job, run), False, False)
        self.assertEqual(executor._wake_watch.call_args.args[1], 'expired')
        run, event = self.enqueue(job, racing=True, trigger='expired')
        self.assertEqual(event['trigger'], 'expired')

    def test_record_ring_summary_and_complete_cancel(self):
        job = self.watch()
        run, event = self.enqueue(job)
        for i in range(23):
            current = store.record_periodic_watch_check(job['job_id'], run_id=run['run_id'], request_id=f'r-{i}',
                                                       summary=f'审批中 {i}', checked_at=self.now + i)
        meta = current['watch_meta']
        self.assertEqual(len(meta['recent_checks']), 20)
        self.assertEqual(meta['recent_checks'][0]['request_id'], 'r-3')
        self.assertEqual(meta['handoff_at'], self.now + 22)
        self.assertEqual(store.get_run(run['run_id'])['summary'], '审批中 22')
        current = store.record_periodic_watch_check(job['job_id'], request_id='r-22', summary='已完成',
                                                   outcome='done', complete=True, checked_at=self.now + 23)
        self.assertEqual(len(current['watch_meta']['recent_checks']), 20)
        self.assertEqual((current['status'], current['enabled'], current['next_run_at']), ('completed', False, None))
        self.assertEqual(store.get_callback_event(event['event_id'])['status'], 'canceled')

    def test_record_by_request_scoped_to_job(self):
        job = self.watch()
        run, event = self.enqueue(job)
        store.ack_watch_callback(event['event_id'], target_session_id='s-1', request_id='matched', now=self.now)
        store.record_periodic_watch_check(job['job_id'], request_id='other', summary='不匹配')
        self.assertNotEqual(store.get_run(run['run_id'])['summary'], '不匹配')
        store.record_periodic_watch_check(job['job_id'], request_id='matched', summary='仍在审核')
        self.assertEqual(store.get_run(run['run_id'])['summary'], '仍在审核')

    def test_control_tags(self):
        for text in ('<tower-watch-still-waiting summary="审核中" />',
                     "<TOWER-WATCH-STILL-WAITING\n summary = '审核中'\n / >"):
            parsed = triggers.parse_watch_control_tags('开始\n' + text + '\n结束')
            self.assertTrue(parsed['still_waiting'])
            self.assertEqual(parsed['summary'], '审核中')
            self.assertEqual(parsed['clean_text'], '开始\n\n结束')
        self.assertEqual(triggers.parse_watch_control_tags(
            '<tower-watch-still-waiting summary="进度 > 基线 &amp; 正常"/>')['summary'], '进度 > 基线 & 正常')
        self.assertTrue(triggers.parse_watch_control_tags('<tower-watch-done />')['done'])
        self.assertTrue(triggers.parse_watch_control_tags('<tower-watch-still-waiting/>')['still_waiting'])
        self.assertFalse(triggers.parse_watch_control_tags('<tower-watch-still-waiting>')['still_waiting'])
        self.assertEqual(triggers.parse_watch_control_tags(None)['clean_text'], '')

    def test_trigger_periodic_flags_legacy_unchanged(self):
        payload = self.trigger()
        self.assertTrue(payload['silent_trigger'])
        self.assertEqual(payload['watch_mode'], 'periodic')
        self.assertIn('定时巡检', payload['summary'])
        legacy = triggers.build_async_watch_trigger({}, {}, prompt='', context={'watch_trigger': 'ready'})
        self.assertNotIn('silent_trigger', legacy)
        self.assertNotIn('watch_mode', legacy)

    def test_quiet_whole_turn_omitted(self):
        messages = self.project([{'role': 'assistant', 'phase': 'commentary', 'text': '检查'},
                                 {'role': 'tool', 'text': '审核中'},
                                 {'role': 'assistant', 'phase': 'final_answer',
                                  'text': '<tower-watch-still-waiting summary="审核中" />'}], boundary=True)
        self.assertEqual(messages, [{'role': 'user', 'text': '真实追问'}])

    def test_persisted_quiet_and_done_override(self):
        reply = {'role': 'assistant', 'phase': 'final_answer', 'text': '等待中'}
        self.assertEqual(self.project([reply], self.trigger(quiet_noop=True)), [])
        done = dict(reply, text='已完成 <tower-watch-done />')
        projected = self.project([done], self.trigger(quiet_noop=True))
        self.assertEqual(projected[0]['text'], '已完成')
        self.assertIn('watch_origin', projected[0])

    def test_explicit_fail_visible_overrides_tag(self):
        reply = {'role': 'assistant', 'phase': 'final_answer', 'text': '<tower-watch-still-waiting/>'}
        self.assertEqual(len(self.project([reply], self.trigger(quiet_noop=False))), 1)

    def test_in_progress_silent_marking(self):
        messages = self.project([{'role': 'assistant', 'phase': 'commentary', 'text': '检查中'},
                                 {'role': 'tool', 'text': '读取状态'}])
        self.assertEqual(len(messages), 3)
        self.assertTrue(all(msg['watch_silent_in_progress'] for msg in messages))
        self.assertTrue(all(msg['watch_silent_request_id'] == 'r-1' for msg in messages))
        self.assertEqual(self.project([])[0]['watch_silent_request_id'], 'r-1')

    def test_untagged_finished_reply_visible_origin(self):
        reply = {'role': 'assistant', 'phase': 'final_answer', 'text': '审批通过，已下发'}
        projected = self.project([reply])
        self.assertEqual(len(projected), 1)
        self.assertEqual(projected[0]['watch_origin']['label'], '守望自动检查')
        self.assertEqual(projected[0]['text'], reply['text'])

    def test_finished_turn_fallback_last_assistant(self):
        self.assertEqual(self.project([{'role': 'assistant', 'text': '<tower-watch-still-waiting/>'}], boundary=True),
                         [{'role': 'user', 'text': '真实追问'}])

    def test_fail_visible_signals(self):
        for event in ({'kind': kind, 'role': 'event', 'text': '需处理'} for kind in (
            'error', 'question_prompt', 'approval', 'checkpoint', 'design_confirm', 'user_confirmation',
            'confirmation', 'worktree_deploy_event', 'worktree_integration_event', 'stopped')):
            with self.subTest(kind=event['kind']):
                projected = self.project([event, {'role': 'assistant', 'phase': 'final_answer',
                                                 'text': '仍在等 <tower-watch-still-waiting/>'}])
                self.assertEqual(len(projected), 2)
                self.assertEqual(projected[-1]['text'], '仍在等')
                self.assertIn('watch_origin', projected[-1])
        for signal in ({'changed_files': ['result.txt']}, {'team_meta': {'checkpoint': True}}, {'error': '异常'}):
            reply = dict(role='assistant', phase='final_answer', text='<tower-watch-still-waiting/>', **signal)
            self.assertEqual(len(self.project([reply])), 1)

    def test_error_in_progress_never_silent(self):
        projected = self.project([{'role': 'event', 'kind': 'error', 'text': '失败'}])
        self.assertEqual(len(projected), 1)
        self.assertNotIn('watch_silent_in_progress', projected[0])

    def test_expired_trigger_never_hidden(self):
        trigger = triggers.build_async_watch_trigger({}, {}, prompt='查审批', context={'watch_trigger': 'expired'})
        trigger['quiet_noop'] = True
        projected = self.project([{'role': 'assistant', 'phase': 'final_answer',
                                  'text': '<tower-watch-still-waiting/>'}], trigger)
        self.assertEqual(len(projected), 2)
        self.assertEqual(projected[0]['kind'], 'system_trigger')
        # Also protect malformed periodic envelopes with an expired snapshot.
        projected = self.project([{'role': 'assistant', 'phase': 'final_answer',
                                  'text': '<tower-watch-still-waiting/>'}], self.trigger(raw_context={'watch_trigger': 'expired'}))
        self.assertEqual(len(projected), 1)

    def test_periodic_expiration_visible_report_without_trigger_banner(self):
        job = self.watch()
        payload = triggers.build_async_watch_trigger(job, {}, prompt='查审批', context={'watch_trigger': 'expired'})
        self.assertEqual(payload['watch_mode'], 'periodic')
        projected = self.project([{'role': 'assistant', 'phase': 'final_answer',
                                  'text': '守望到期，仍待人工下发 <tower-watch-still-waiting/>'}], payload)
        self.assertEqual(len(projected), 1)
        self.assertEqual(projected[0]['text'], '守望到期，仍待人工下发')
        self.assertEqual(projected[0]['watch_origin']['watch_trigger'], 'expired')

    def test_role_safety_signals_override_quiet(self):
        for role in ('error', 'question', 'approval'):
            with self.subTest(role=role):
                projected = self.project([dict(role=role, text='需要处理'),
                    dict(role='assistant', phase='final_answer', text='<tower-watch-still-waiting/>')])
                self.assertEqual(len(projected), 2)

    def test_watch_views_use_board_data_directory(self):
        from tatai.web import routes, summary
        from tatai.web.handlers import schedules
        job = self.watch()
        trigger = self.trigger(job)
        triggers.record_turn_trigger('s-1', 'r-1', trigger, data_dir=self.data)
        task = dict(session_id='s-1', status='running')
        followup = dict(client_request_id='r-1', status='running')
        self.board.sessions['s-1'] = task
        self.board.followups = {'s-1': followup}
        with patch.object(paths, 'DATA_DIR', self.data / 'unrelated'):
            views = [summary.periodic_watch_fields(job, task=task, followup=followup,
                        session_id='s-1', data_dir=self.data),
                     routes._serialize_session_watch(job, task=task, followup=followup, data_dir=self.data),
                     schedules._public_job(self.board, job)]
        self.assertTrue(all(view['checking_now'] for view in views))

    def test_cached_team_periodic_snapshot_requires_projection(self):
        from threading import RLock
        from tatai.core import teams
        self.board.lock = RLock()
        self.board.sessions['s-1'] = dict(session_id='s-1', status='completed', provider='codex')
        raw = dict(revision=1, messages=[
            triggers.make_system_trigger_message(self.trigger(), request_id='r-1'),
            dict(role='assistant', phase='final_answer', text='<tower-watch-still-waiting/>')])
        cached = dict(result=raw)
        self.assertTrue(triggers.has_potential_system_trigger(raw['messages']))
        self.assertFalse(transcripts._scan_unprojected(self.board, 's-1', raw))
        with patch.object(transcripts, '_full_snapshot_context', return_value=None), \
             patch.object(transcripts, '_transcript_worktree_inputs', return_value=(None, {}, {})), \
             patch.object(transcripts, '_snapshot_integrator_row', return_value=None), \
             patch.object(transcripts, '_cached_team_transcript', return_value=cached):
            self.assertIsNone(transcripts.cached_transcript_snapshot(self.board, 's-1', has_history=True))
            with patch.object(teams, 'has_team_history', return_value=True), \
                 patch.object(transcripts, '_read_session_transcript', return_value=raw), \
                 patch.object(transcripts, '_with_worktree_conflict_messages', side_effect=lambda b, sid, r: r):
                self.assertEqual(transcripts.read_transcript(self.board, 's-1')['messages'], [])

    def test_recorded_user_input_projected_and_revision_for_empty_result(self):
        triggers.record_turn_trigger('s-1', 'r-1', self.trigger(), data_dir=self.data)
        result = dict(revision=10, messages=[{'role': 'user', 'request_id': 'r-1', 'text': '系统检查'},
                                           {'role': 'assistant', 'phase': 'final_answer',
                                            'text': '<tower-watch-still-waiting summary="审核中"/>'}])
        projected = transcripts.with_system_trigger_messages(self.board, 's-1', result)
        self.assertEqual(projected['messages'], [])
        self.assertNotEqual(projected['revision'], 10)
        receipt = transcripts.outbox_reconcile_messages(self.board, 's-1', result['messages'])
        self.assertEqual(receipt[0]['kind'], 'system_trigger')

    def test_trigger_outcome_persisted_and_revision(self):
        self.assertFalse(triggers.mark_turn_trigger_outcome('s-1', 'missing', quiet_noop=True, data_dir=self.data))
        triggers.record_turn_trigger('s-1', 'r-1', self.trigger(), data_dir=self.data)
        before = triggers.trigger_write_rev()
        self.assertTrue(triggers.mark_turn_trigger_outcome('s-1', 'r-1', quiet_noop=True,
                                                          quiet_summary='审核中', watch_done=False, data_dir=self.data))
        self.assertGreater(triggers.trigger_write_rev(), before)
        saved = triggers.load_session_triggers('s-1', data_dir=self.data)['r-1']
        self.assertTrue(saved['quiet_noop'])
        self.assertEqual(saved['quiet_summary'], '审核中')
        self.assertFalse(triggers.mark_turn_trigger_outcome('s-1', 'r-1', quiet_noop=True,
                                                           quiet_summary='审核中', watch_done=False, data_dir=self.data))

    def test_settle_quiet_done_and_fail_visible(self):
        for outcome in ('quiet', 'done', 'error', 'needs_human', 'untagged'):
            with self.subTest(outcome=outcome):
                job = self.watch()
                run, event = self.enqueue(job)
                rid = 'request-' + outcome
                store.ack_watch_callback(event['event_id'], target_session_id='s-1', request_id=rid, now=self.now)
                triggers.record_turn_trigger('s-1', rid, self.trigger(job, run), data_dir=self.data)
                text = '结果 <tower-watch-still-waiting summary="审核中"/>'
                if outcome == 'done':
                    text = '完成 <tower-watch-done />'
                elif outcome == 'untagged':
                    text = '已推进下发'
                verdict = engine.settle_periodic_watch_turn(self.board, 's-1', rid, text,
                                                            has_error=outcome == 'error', needs_human=outcome == 'needs_human',
                                                            now=self.now + 1)
                self.assertTrue(verdict['is_periodic'])
                self.assertEqual(verdict['quiet_noop'], outcome == 'quiet')
                self.assertEqual(verdict['done'], outcome == 'done')
                self.assertNotIn('<tower-watch', verdict['clean_text'])
                current = store.get_job(job['job_id'])
                self.assertEqual(current['status'], 'completed' if outcome == 'done' else 'active')
                self.assertEqual(len(current['watch_meta']['recent_checks']), 1)
                self.assertEqual(store.get_run(run['run_id'])['summary'], verdict['summary'])
                engine.settle_periodic_watch_turn(self.board, 's-1', rid, text, now=self.now + 2)
                self.assertEqual(len(store.get_job(job['job_id'])['watch_meta']['recent_checks']), 1)
                store.record_periodic_watch_check(job['job_id'], complete=True)
        self.assertTrue(self.board.bump_event_seq.called)

    def test_existing_event_uses_persisted_fail_visible_outcome(self):
        payload = self.trigger()
        triggers.record_turn_trigger('s-1', 'r-1', payload, data_dir=self.data)
        triggers.mark_turn_trigger_outcome('s-1', 'r-1', quiet_noop=False, data_dir=self.data)
        projected = self.project([{'role': 'assistant', 'phase': 'final_answer',
                                  'text': '<tower-watch-still-waiting/>'}], payload)
        self.assertEqual(len(projected), 1)
        self.assertIn('watch_origin', projected[0])
        projected = self.project([], payload)
        self.assertEqual(len(projected), 1)
        self.assertNotIn('watch_silent_in_progress', projected[0])

    def test_admission_unknown_pending_event_never_superseded(self):
        job = self.watch()
        run, event = self.enqueue(job)
        store.update_run(run['run_id'], request_id='possibly-admitted')
        _, replacement = self.enqueue(job, self.now + 1, racing=True)
        self.assertIsNone(replacement)
        self.assertEqual(store.get_callback_event(event['event_id'])['status'], 'pending')

    def test_settle_nonperiodic_no_side_effects(self):
        verdict = engine.settle_periodic_watch_turn(self.board, 's-1', 'missing', '<tower-watch-still-waiting/>')
        self.assertFalse(verdict['is_periodic'])
        self.assertFalse(self.board.bump_event_seq.called)

    def test_callback_instructions_and_expiry_forbid_quiet(self):
        job = self.watch()
        run = store.create_manual_run(job['job_id'], now=self.now)
        executor = engine.ScheduleEngine.__new__(engine.ScheduleEngine)
        executor._watch_now = lambda entry: self.now
        for reason in ('periodic_check', 'expired', 'stage_expired', 'budget_parked'):
            run['watch_trigger'] = reason
            payload = executor._build_watch_callback_payload(engine._Execution(job, run))
            if reason == 'periodic_check':
                self.assertIn('<tower-watch-still-waiting summary="简短进度" />', payload['target_config']['prompt'])
                self.assertIn('<tower-watch-done />', payload['target_config']['prompt'])
                self.assertTrue(payload['system_trigger']['silent_trigger'])
            else:
                self.assertIn('禁止使用 <tower-watch-still-waiting>', payload['target_config']['prompt'])


if __name__ == '__main__':
    unittest.main()
