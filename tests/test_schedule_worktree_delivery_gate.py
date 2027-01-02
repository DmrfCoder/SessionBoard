"""Worktree delivery admission with real isolated schedule storage."""

from contextlib import contextmanager, nullcontext
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(1, str(ROOT / 'scripts'))

from tatai import paths
from tatai.core import schedule_engine as engine_mod, schedule_store as store
from tatai.web.handlers import worktree


class WorktreeDeliveryGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.patch(paths, 'DATA_DIR', Path(temp.name))
        self.now = 1800000000.
        self.board = SimpleNamespace(lock=threading.RLock(),
            sessions={'s-1': {'session_id': 's-1', 'provider': 'claude', 'status': 'completed'}},
            followups={}, archived_sessions={}, bump_event_seq=Mock())
        self.engine = engine_mod.ScheduleEngine(self.board, clock=lambda: self.now, monotonic=lambda: 1000.)
        self.addCleanup(self.engine.stop)
        self.patch(engine_mod.teams, 'is_team_session', Mock(return_value=False))
        self.patch(engine_mod.teams, 'root_for_worker_session', Mock(return_value=None))
        self.patch(engine_mod.teams, 'resolve_single_model_target', Mock(return_value=None))
        self.patch(engine_mod, 'session_busy', Mock(return_value=False))
        self.patch(engine_mod, 'worktree_gc_admission', Mock(side_effect=lambda *a: nullcontext()))
        self.patch(self.engine, '_callback_resource_guards', Mock(return_value=(True, False, None)))
        self.patch(self.engine, '_restore_worktree', Mock())
        self.start = self.patch(self.engine, '_start_host', Mock(return_value=True))
        self.gate = self.patch(worktree, 'worktree_delivery_busy', Mock(return_value='merge_active'), create=True)

    def patch(self, obj, name, value, **kwargs):
        p = patch.object(obj, name, value, **kwargs)
        p.start()
        self.addCleanup(p.stop)
        return value

    def job(self, *, watch=True, policy='queue'):
        return store.create_job({
            'name': '交付门禁测试', 'schedule_kind': 'once', 'delay_seconds': 30,
            'job_kind': 'async_watch' if watch else 'schedule', 'overlap_policy': policy,
            'created_by_session_id': 's-1', 'target_kind': 'session_followup',
            'target_config': {'session_id': 's-1', 'prompt': '继续闭环'},
        }, now=self.now)

    def callback(self):
        job = self.job()
        run = store.create_manual_run(job['job_id'], now=self.now)
        job, event = store.enqueue_watch_callback(job['job_id'], run_id=run['run_id'], trigger='ready',
            target_session_id='s-1', payload={'prompt': '继续闭环', 'display_prompt': '继续闭环',
                'target_config': job['target_config'], 'system_trigger': {}}, now=self.now)
        return engine_mod._Execution(job, run), event

    def deliver(self, entry, event):
        claimed = store.claim_due_callback_events(self.now, session_id='s-1')
        if not claimed:
            claimed = store.claim_due_callback_events(self.now)
        self.assertEqual(len(claimed), 1)
        self.engine._deliver_callback_event(entry, claimed[0])
        return store.get_callback_event(event['event_id'])

    def test_callback_waits_without_attempts_ack_or_dead_letter_and_wakes_on_idle(self):
        entry, event = self.callback()
        for _ in range(12):
            current = self.deliver(entry, event)
            self.assertEqual((current['status'], current['wait_reason'], current['attempt_count']),
                             ('pending', 'worktree_delivery_busy', 0))
            self.assertIsNone(current['delivered_request_id'])
            self.assertIsNone(store.get_run(entry.run['run_id'])['request_id'])
            self.assertEqual(store.get_job(entry.job['job_id'])['status'], 'callback_pending')
        self.start.assert_not_called()
        self.gate.assert_called_with(self.board, 's-1', candidate_watch_job=entry.job)
        self.assertEqual(current['next_attempt_at'], self.now + 15)
        self.assertEqual(store.claim_due_callback_events(self.now), [])
        self.gate.return_value = None
        # Run the real tick/claim/submit path synchronously, with only the worker pool replaced.
        self.patch(self.engine, '_enqueue', Mock(side_effect=lambda item, runner, fn, ev: fn(item, ev)))
        self.engine.notify_session_idle('s-1')
        self.engine.tick_once()
        self.start.assert_called_once()
        current = store.get_callback_event(event['event_id'])
        self.assertEqual((current['status'], current['attempt_count']), ('delivered', 0))
        self.assertEqual(self.now, 1800000000.)

    def test_store_idle_deferral_does_not_consume_attempts_even_by_default(self):
        entry, event = self.callback()
        for reason in store._IDLE_DEFER_REASONS:
            for _ in range(12):
                store.claim_due_callback_events(self.now, session_id='s-1') or store.claim_due_callback_events(self.now)
                current = store.defer_watch_callback(event['event_id'], wait_reason=reason,
                    next_attempt_at=self.now + 15, now=self.now)
                self.assertEqual((current['status'], current['attempt_count']), ('pending', 0))

    def test_callback_rechecks_after_gc_admission(self):
        entry, event = self.callback()
        self.gate.return_value = None
        @contextmanager
        def admission(*args):
            self.gate.return_value = 'deploy_active'
            yield
        self.patch(engine_mod, 'worktree_gc_admission', admission)
        current = self.deliver(entry, event)
        self.start.assert_not_called()
        self.assertEqual(self.gate.call_count, 2)
        self.assertEqual((current['status'], current['wait_reason'], current['attempt_count']),
                         ('pending', 'worktree_delivery_busy', 0))

    def followup(self, *, watch=False, policy='queue'):
        job = self.job(watch=watch, policy=policy)
        run = store.create_manual_run(job['job_id'], now=self.now)
        entry = engine_mod._Execution(job, run)
        result = self.engine._followup(entry, job['target_config'], '继续闭环', 2000., {}, '继续闭环')
        return entry, result

    def test_queued_followup_waits_and_dispatches_after_release(self):
        def release(entry):
            self.start.assert_not_called()
            self.gate.return_value = None
        pause = self.patch(self.engine, '_pause', Mock(side_effect=release))
        entry, result = self.followup()
        self.assertIsNone(result)
        pause.assert_called_once_with(entry)
        self.start.assert_called_once()
        self.gate.assert_called_with(self.board, 's-1', candidate_watch_job=None)

    def test_skip_followup_has_delivery_summary_and_can_dispatch_after_release(self):
        pause = self.patch(self.engine, '_pause', Mock())
        _, result = self.followup(policy='skip')
        self.assertEqual(result['status'], 'skipped')
        self.assertEqual(result['summary'], '目标会话正在执行或等待 Worktree 合回部署，按重叠策略跳过')
        pause.assert_not_called()
        self.start.assert_not_called()
        self.gate.return_value = None
        _, result = self.followup(policy='skip')
        self.assertIsNone(result)
        self.start.assert_called_once()

    def test_async_watch_waits_even_with_skip_policy(self):
        pause = self.patch(self.engine, '_pause', Mock(side_effect=lambda entry: setattr(self.gate, 'return_value', None)))
        entry, result = self.followup(watch=True, policy='skip')
        self.assertIsNone(result)
        pause.assert_called_once()
        self.gate.assert_called_with(self.board, 's-1', candidate_watch_job=entry.job)
        self.start.assert_called_once()

    def test_followup_rechecks_after_gc_admission(self):
        for policy in ('queue', 'skip'):
            with self.subTest(policy=policy):
                self.gate.return_value = None
                self.start.reset_mock()
                calls = []
                @contextmanager
                def admission(*args):
                    if not calls:
                        self.gate.return_value = 'handoff_pending'
                    calls.append(True)
                    yield
                with patch.object(engine_mod, 'worktree_gc_admission', admission), patch.object(
                    self.engine, '_pause', side_effect=lambda entry: setattr(self.gate, 'return_value', None)) as pause:
                    _, result = self.followup(policy=policy)
                if policy == 'skip':
                    self.assertEqual(result['status'], 'skipped')
                    self.start.assert_not_called()
                    pause.assert_not_called()
                else:
                    self.assertIsNone(result)
                    pause.assert_called_once()
                    self.start.assert_called_once()

    def test_pending_watch_query_states_and_armed_boundary(self):
        job = self.job()
        self.assertFalse(store.has_pending_watch_callback('s-1'))
        store.mark_watch_handoff(job['job_id'], at=self.now + 10)
        run = store.create_manual_run(job['job_id'], now=self.now)
        _, event = store.enqueue_watch_callback(job['job_id'], run_id=run['run_id'], trigger='ready',
            target_session_id='s-1', payload={}, now=self.now)
        for claimed in (False, True):
            if claimed:
                store.claim_callback_event(event['event_id'], now=self.now)
            self.assertTrue(store.has_pending_watch_callback('s-1'))
            for boundary in (self.now - 1, self.now, self.now + 10):
                self.assertTrue(store.has_pending_watch_callback('s-1', armed_after=boundary))
            self.assertFalse(store.has_pending_watch_callback('s-1', armed_after=self.now + 10.001))
            self.assertFalse(store.has_pending_watch_callback('s-2'))
        store.ack_watch_callback(event['event_id'], target_session_id='s-1', request_id='receipt', now=self.now)
        self.assertFalse(store.has_pending_watch_callback('s-1'))

    def test_pending_watch_query_uses_created_time_without_handoff(self):
        entry, _ = self.callback()
        self.assertTrue(store.has_pending_watch_callback('s-1', armed_after=self.now))
        self.assertFalse(store.has_pending_watch_callback('s-1', armed_after=self.now + .001))
        with store._connection(write=True) as conn:
            conn.execute("UPDATE schedule_jobs SET status='active' WHERE job_id=?", (entry.job['job_id'],))
        self.assertFalse(store.has_pending_watch_callback('s-1'))

    def test_cancel_during_delivery_wait_is_not_resurrected_by_idle(self):
        entry, event = self.callback()
        self.deliver(entry, event)
        store.pause_job(entry.job['job_id'], reason='用户停止')
        self.gate.return_value = None
        self.engine.notify_session_idle('s-1')
        self.engine.tick_once()
        self.start.assert_not_called()
        self.assertEqual(store.get_callback_event(event['event_id'])['status'], 'canceled')
        self.assertFalse(store.has_pending_watch_callback('s-1'))

    def test_pending_watch_query_invalid_session(self):
        for sid in (None, '', 12, 'bad/id', 'x' * 129):
            with self.subTest(sid=sid):
                self.assertFalse(store.has_pending_watch_callback(sid))

    def test_delivery_helper_missing_implementation_is_compatible(self):
        with patch.object(worktree, 'worktree_delivery_busy', None):
            self.assertIsNone(self.engine._worktree_delivery_busy('s-1'))


if __name__ == '__main__':
    unittest.main()
