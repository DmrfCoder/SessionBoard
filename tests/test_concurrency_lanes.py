"""Unit tests for lane-aware concurrency slot limiters and pool integrations."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_server_bridge
from tatai.core import concurrency, final_gate
from tatai.hosts.antigravity import acp as agy_acp


class ConcurrencyLaneLimiterTests(unittest.TestCase):
    def test_wait_callback_once_outside_lock_and_exception_safe(self):
        lim = concurrency.ConcurrencyLaneLimiter('callback', limit_total=2, priority_reserve=1)
        first = lim.acquire('worker')
        ready = threading.Event()
        release_callback = threading.Event()
        stats_seen, acquired = [], []

        def callback(stats):
            stats_seen.append(stats)
            ready.set()
            release_callback.wait(2)
            raise RuntimeError('UI callback failure')

        def waiter():
            acquired.append(lim.acquire('worker', timeout=2, on_wait=callback))

        thread = threading.Thread(target=waiter)
        thread.start()
        try:
            self.assertTrue(ready.wait(1))
            # Another thread must be able to acquire the lock while the UI callback is blocked.
            released = threading.Event()
            releaser = threading.Thread(target=lambda: (first.release(), released.set()))
            releaser.start()
            self.assertTrue(released.wait(1))
            releaser.join(1)
        finally:
            release_callback.set()
            thread.join(3)
            first.release()
            for lease in acquired:
                lease.release()
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(acquired), 1)
        self.assertEqual(len(stats_seen), 1)
        self.assertEqual(stats_seen[0]['queued'], 1)
        self.assertEqual(lim.stats()['queued'], 0)

    def test_wait_bottleneck_attribution(self):
        def capture(limiter, lane='worker', extras=()):
            seen = []
            with self.assertRaises(concurrency.SlotTimeoutError):
                limiter.acquire(lane, timeout=0.001, on_wait=seen.append, extra_limiters=extras)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0]['wait_lane'], lane)
            return seen[0]

        worker = concurrency.ConcurrencyLaneLimiter('worker', limit_total=4, limit_worker=3)
        leases = [worker.acquire() for _ in range(3)]
        try:
            stats = capture(worker)
            self.assertEqual(stats['wait_bottleneck'], 'pool_worker')
            self.assertEqual(stats['priority_reserve'], 1)
            foreground = worker.acquire('priority')
            try:
                self.assertEqual(capture(worker, 'priority')['wait_bottleneck'], 'pool_total')
            finally:
                foreground.release()
        finally:
            for lease in leases:
                lease.release()
        parent = concurrency.ConcurrencyLaneLimiter('global', limit_total=1, limit_worker=1)
        pool = concurrency.ConcurrencyLaneLimiter('pool', limit_total=4, global_worker_limiter=parent)
        held = parent.acquire()
        try:
            stats = capture(pool)
            self.assertEqual(stats['wait_bottleneck'], 'global_worker')
            self.assertEqual(stats['global_pool']['active_worker'], 1)
            with pool.acquire('priority'):
                pass
        finally:
            held.release()
        upstream = concurrency.ConcurrencyLaneLimiter('upstream', limit_total=2, condition=pool.condition)
        held = upstream.acquire()
        try:
            stats = capture(pool, extras=(upstream,))
            self.assertEqual(stats['wait_bottleneck'], 'extra_pool')
            self.assertEqual(stats['extra_pool']['name'], 'upstream')
        finally:
            held.release()
        with worker.condition:
            worker._queued_priority = 4
        try:
            self.assertEqual(capture(worker)['wait_bottleneck'], 'pool_priority_pending')
        finally:
            with worker.condition:
                worker._queued_priority = 0

    def test_bridge_queue_bottleneck_notices_and_dynamic_reason(self):
        from unittest.mock import Mock
        cases = [({'wait_bottleneck': 'pool_worker', 'active_worker': 3, 'limit_worker': 3,
                   'priority_reserve': 1}, '后台槽位已满 3/3，前台预留 1 个'),
                 ({'wait_bottleneck': 'pool_total'}, '总槽位已满'),
                 ({'wait_bottleneck': 'pool_priority_pending'}, '优先保障前台排队'),
                 ({'wait_bottleneck': 'global_worker', 'global_pool': {'active_worker': 10, 'limit_worker': 10}},
                  '全局后台槽位已满 10/10'),
                 ({'wait_bottleneck': 'extra_pool', 'extra_pool': {'name': 'codex_aiden',
                    'active_worker': 1, 'limit_worker': 1, 'active_total': 1, 'limit_total': 2}},
                  '上游通道 codex_aiden 槽位已满 1/1')]
        for stats, expected in cases:
            with self.subTest(expected=expected):
                bridge = Mock(lane='worker', team_root_session_id=None)
                bridge.interrupt_requested = threading.Event()
                bridge.slot_acquired = threading.Event()
                lease = Mock()
                def acquire(**kwargs):
                    kwargs['on_wait']({'active_total': 3, 'limit_total': 4, 'queued': 2,
                                       'wait_lane': 'worker', **stats})
                    return lease
                with patch.object(app_server_bridge, '_resolve_bridge_provider_lightweight', return_value=None), \
                        patch.object(concurrency, 'acquire_codex_bridge_slot', side_effect=acquire), \
                        patch.object(concurrency, 'codex_throttle_summary', return_value={
                            'configured_limit': 12, 'effective_limit': 4, 'throttle_reason': '内存严重紧张'}):
                    try:
                        app_server_bridge._acquire_bridge_slot(bridge)
                        notice = bridge.changed.call_args_list[0].kwargs['notice']
                        self.assertIn(expected, notice)
                        self.assertIn('动态缩容：内存严重紧张，当前/配置上限 4/12', notice)
                    finally:
                        app_server_bridge._active_bridges.pop(bridge, None)
                        lease.release()

    def test_throttle_summary_has_no_resource_sampling_side_effect(self):
        with patch.object(concurrency._RESOURCE_CONTROLLER, '_sampler', side_effect=AssertionError('must not sample')):
            concurrency.codex_throttle_summary()

    def test_immediate_acquire_does_not_notify_wait(self):
        lim = concurrency.ConcurrencyLaneLimiter('callback', limit_total=2)
        seen = []
        with lim.acquire(on_wait=seen.append):
            self.assertEqual(seen, [])

    def test_codex_bridge_slot_forwards_wait_callback(self):
        from unittest.mock import Mock
        limiter = Mock()
        callback = Mock()
        with patch.object(concurrency, '_CODEX_BRIDGE_LIMITER', limiter):
            concurrency.acquire_codex_bridge_slot(lane='priority', on_wait=callback)
        self.assertIs(limiter.acquire.call_args.kwargs['on_wait'], callback)
        self.assertEqual(limiter.acquire.call_args.kwargs['lane'], 'priority')

    def test_bridge_queue_update_visible_and_cleared_after_admission(self):
        from unittest.mock import Mock
        bridge = Mock(lane='priority', team_root_session_id=None)
        bridge.interrupt_requested = threading.Event()
        bridge.slot_acquired = threading.Event()
        lease = Mock()
        def acquire(**kwargs):
            self.assertEqual(kwargs['lane'], 'priority')
            kwargs['on_wait']({'active_total': 12, 'limit_total': 12, 'queued': 3})
            return lease
        with patch.object(app_server_bridge, '_resolve_bridge_provider_lightweight', return_value=None), \
                patch.object(concurrency, 'acquire_codex_bridge_slot', side_effect=acquire):
            app_server_bridge._acquire_bridge_slot(bridge)
        self.addCleanup(lambda: app_server_bridge._active_bridges.pop(bridge, None))
        first, last = bridge.changed.call_args_list
        self.assertEqual(first.kwargs['status'], 'waiting_session')
        self.assertIn('当前在途 12/12，排队 3', first.kwargs['notice'])
        self.assertEqual(last.kwargs, {'status': 'running', 'notice': None})
        self.assertTrue(bridge.slot_acquired.is_set())

    def test_wait_callback_supports_nonrecursive_condition(self):
        lim = concurrency.ConcurrencyLaneLimiter('plain_lock', limit_total=2, priority_reserve=1,
                                                condition=threading.Condition(threading.Lock()))
        first = lim.acquire('worker')
        self.addCleanup(first.release)
        ready, acquired = threading.Event(), []
        thread = threading.Thread(target=lambda: acquired.append(lim.acquire('worker', timeout=2, on_wait=lambda _: ready.set())),
                                  daemon=True)
        thread.start()
        self.assertTrue(ready.wait(1))
        first.release()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(acquired), 1)
        acquired[0].release()

    def test_worker_saturation_never_blocks_priority_reserved_slots(self):
        lim = concurrency.ConcurrencyLaneLimiter(
            'test_pool', limit_total=6, limit_worker=4, priority_reserve=2,
        )
        worker_leases = [lim.acquire(lane='worker', timeout=0.1) for _ in range(4)]
        self.addCleanup(lambda: [lease.release() for lease in worker_leases])

        # 5th worker cannot enter while 4 workers are active
        with self.assertRaises(concurrency.SlotTimeoutError):
            lim.acquire(lane='worker', timeout=0.02)

        # Priority lane immediately acquires both reserved slots (0 wait)
        p1 = lim.acquire(lane='priority', timeout=0.05)
        p2 = lim.acquire(lane='priority', timeout=0.05)
        self.addCleanup(p1.release)
        self.addCleanup(p2.release)
        self.assertEqual(p1.wait_ms, 0.0)
        self.assertEqual(p2.wait_ms, 0.0)

        st = lim.stats()
        self.assertEqual(st['active_worker'], 4)
        self.assertEqual(st['active_priority'], 2)
        self.assertEqual(st['active_total'], 6)
        self.assertEqual(st['limit_worker'], 4)
        self.assertEqual(st['limit_total'], 6)

        # Once all 6 slots are taken, a 3rd priority times out cleanly
        with self.assertRaises(concurrency.SlotTimeoutError):
            lim.acquire(lane='priority', timeout=0.02)

        # Releasing one priority slot lets another priority acquire immediately
        p1.release()
        p1.release()  # idempotent release
        with lim.slot(lane='priority', timeout=0.1) as p3:
            self.assertEqual(p3.lane, 'priority')
            self.assertEqual(lim.stats()['active_priority'], 2)
        self.assertEqual(lim.stats()['active_priority'], 1)

    def test_queued_cancel_event_wakes_and_records_wait_metrics(self):
        lim = concurrency.ConcurrencyLaneLimiter('cancel_pool', limit_total=2, limit_worker=1)
        held = lim.acquire(lane='worker', timeout=0.1)
        self.addCleanup(held.release)

        cancel_ev = threading.Event()
        errors = []
        started = threading.Event()

        def waiter():
            started.set()
            try:
                lim.acquire(lane='worker', cancel_event=cancel_ev, timeout=5.0)
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        self.assertTrue(started.wait(timeout=1.0))

        # Wait until waiter is queued
        deadline = time.monotonic() + 1.0
        while lim.stats()['queued'] != 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(lim.stats()['queued'], 1)

        cancel_ev.set()
        lim.notify_all()
        t.join(timeout=1.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], concurrency.SlotCancelledError)
        self.assertIsInstance(errors[0], InterruptedError)

        st = lim.stats()
        self.assertEqual(st['queued'], 0)
        self.assertEqual(st['total_cancelled'], 1)
        self.assertGreater(st['total_wait_ms'], 0.0)

        # Pre-cancelled event fails immediately even when slot is free
        held.release()
        pre_cancelled = threading.Event()
        pre_cancelled.set()
        with self.assertRaises(concurrency.SlotCancelledError):
            lim.acquire(lane='priority', stop_event=pre_cancelled, timeout=1.0)

    def test_priority_waiter_is_preferred_over_worker_waiter(self):
        lim = concurrency.ConcurrencyLaneLimiter('pref_pool', limit_total=2, limit_worker=1)
        w1 = lim.acquire(lane='worker', timeout=0.1)
        p1 = lim.acquire(lane='priority', timeout=0.1)
        self.addCleanup(w1.release)
        self.addCleanup(p1.release)

        order = []
        w2_ready = threading.Event()
        p2_ready = threading.Event()

        def worker_waiter():
            w2_ready.set()
            with lim.slot(lane='worker', timeout=2.0):
                order.append('worker')

        def priority_waiter():
            p2_ready.set()
            with lim.slot(lane='priority', timeout=2.0):
                order.append('priority')

        tw = threading.Thread(target=worker_waiter, daemon=True)
        tp = threading.Thread(target=priority_waiter, daemon=True)
        tw.start()
        tp.start()
        w2_ready.wait(1.0)
        p2_ready.wait(1.0)
        deadline = time.monotonic() + 1.0
        while lim.stats()['queued'] != 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(lim.stats()['queued'], 2)

        # Release the worker slot: priority must win over the waiting worker
        w1.release()
        tp.join(timeout=1.0)
        self.assertFalse(tp.is_alive())
        self.assertEqual(order[0], 'priority')

        p1.release()
        tw.join(timeout=1.0)
        self.assertFalse(tw.is_alive())
        self.assertEqual(order, ['priority', 'worker'])

    def test_global_worker_cap_and_no_head_of_line_blocking(self):
        with patch.dict(os.environ, {
            'TOWER_MAX_CONCURRENT_WORKERS': '3',
            'TOWER_MAX_CODEX_BRIDGES': '4',
            'TOWER_MAX_CODEX_BRIDGE_WORKERS': '2',
            'TOWER_MAX_ANTIGRAVITY_TURNS': '3',
            'TOWER_MAX_ANTIGRAVITY_WORKERS': '2',
        }):
            # 2 codex_bridge workers fill codex_bridge worker cap (2/2) and use 2/3 global workers
            c1 = concurrency.acquire_slot('codex_bridge', lane='worker', timeout=0.1)
            c2 = concurrency.acquire_slot('codex_bridge', lane='worker', timeout=0.1)
            self.addCleanup(c1.release)
            self.addCleanup(c2.release)

            # Queue a 3rd codex_bridge worker; it MUST NOT consume the 3rd global worker slot while waiting!
            c3_cancel = threading.Event()
            c3_thread = threading.Thread(
                target=lambda: _swallow_cancel(
                    lambda: concurrency.acquire_slot('codex_bridge', lane='worker', cancel_event=c3_cancel, timeout=5.0)
                ),
                daemon=True,
            )
            c3_thread.start()
            deadline = time.monotonic() + 1.0
            while concurrency.codex_bridge_limiter().stats()['queued_worker'] != 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(concurrency.codex_bridge_limiter().stats()['queued_worker'], 1)
            self.assertEqual(concurrency.global_worker_limiter().stats()['active_worker'], 2)

            # Antigravity worker CAN still acquire the 3rd global worker slot (no head-of-line blocking!)
            a1 = concurrency.acquire_slot('antigravity', lane='worker', timeout=0.1)
            self.addCleanup(a1.release)
            self.assertEqual(concurrency.global_worker_limiter().stats()['active_worker'], 3)

            # Now global worker cap (3/3) is full, so a 2nd antigravity worker is blocked
            with self.assertRaises(concurrency.SlotTimeoutError):
                concurrency.acquire_slot('antigravity', lane='worker', timeout=0.03)

            # Yet priority lane on EVERY pool still acquires immediately!
            with concurrency.slot('codex_bridge', lane='priority', timeout=0.05), \
                 concurrency.slot('antigravity', lane='priority', timeout=0.05), \
                 concurrency.slot('codex_exec', lane='priority', timeout=0.05):
                runtime = concurrency.concurrency_runtime_stats()
                self.assertEqual(runtime['codex_bridge']['active_priority'], 1)
                self.assertEqual(runtime['antigravity']['active_priority'], 1)
                self.assertEqual(runtime['codex_exec']['active_priority'], 1)
                self.assertEqual(runtime['global_worker']['active_worker'], 3)

            c3_cancel.set()
            concurrency.notify_all()
            c3_thread.join(timeout=1.0)
            self.assertFalse(c3_thread.is_alive())

    def test_runtime_stats_shape_and_env_defaults(self):
        env_clean = {
            k: v for k, v in os.environ.items()
            if k not in {
                'TOWER_MAX_CODEX_BRIDGES', 'TOWER_MAX_CODEX_BRIDGE_WORKERS',
                'TOWER_MAX_CODEX_EXEC', 'TOWER_MAX_CODEX_EXEC_WORKERS',
                'TOWER_MAX_ANTIGRAVITY_TURNS', 'TOWER_MAX_ANTIGRAVITY_WORKERS',
                'TOWER_MAX_CONCURRENT_WORKERS',
            }
        }
        idle_sample = {
            'cpu_count': 14, 'load_1m': 1.5, 'load_ratio': 0.11,
            'mem_pressure': 'normal', 'mem_available_gb': 20.0, 'mem_total_gb': 48.0,
        }
        with patch.dict(os.environ, env_clean, clear=True), \
             patch.object(concurrency._RESOURCE_CONTROLLER, '_sampler', return_value=idle_sample), \
             patch.object(concurrency._AGY_RESOURCE_CONTROLLER, '_sampler', return_value=idle_sample):
            concurrency._RESOURCE_CONTROLLER.on_settings_changed(12)
            concurrency._AGY_RESOURCE_CONTROLLER.on_settings_changed(12)
            stats = concurrency.concurrency_runtime_stats()
            self.assertEqual(set(stats), {'codex_bridge', 'codex_exec', 'antigravity', 'global_worker'})
            self.assertEqual((stats['codex_bridge']['limit_worker'], stats['codex_bridge']['limit_total']), (10, 12))
            self.assertEqual((stats['codex_exec']['limit_worker'], stats['codex_exec']['limit_total']), (3, 4))
            self.assertEqual((stats['antigravity']['limit_worker'], stats['antigravity']['limit_total']), (10, 12))
            self.assertEqual((stats['global_worker']['limit_worker'], stats['global_worker']['limit_total']), (12, 12))
            for pool_stats in stats.values():
                for key in ('total_wait_ms', 'queued', 'active_worker', 'active_priority', 'limit_worker', 'limit_total'):
                    self.assertIn(key, pool_stats)

    def test_final_gate_priority_bypasses_saturated_codex_exec_worker_lane(self):
        with patch.dict(os.environ, {'TOWER_MAX_CODEX_EXEC': '2'}):
            entered = threading.Event()
            release = threading.Event()
            worker_done = threading.Event()
            results = {}

            def fake_run(cmd, *, cwd, env, prompt, timeout, stop_event):
                out_path = Path(cmd[cmd.index('-o') + 1])
                if prompt == 'worker-review':
                    entered.set()
                    release.wait(timeout=3.0)
                out_path.write_text(
                    json.dumps({'verdict': 'PASS', 'summary': prompt, 'hard_issues': [], 'item_updates': []}),
                    encoding='utf-8',
                )
                return ''

            target = {'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol', 'effort': 'low'}
            with patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
                 patch.object(final_gate, '_supported_codex_features', return_value=frozenset()), \
                 patch.object(final_gate, '_run_process', side_effect=fake_run):
                def run_worker():
                    results['worker'] = final_gate.run_readonly_structured_call(
                        target, '', 'worker-review', output_schema=final_gate.OUTPUT_SCHEMA,
                        timeout=5, lane='worker',
                    )
                    worker_done.set()

                tw = threading.Thread(target=run_worker, daemon=True)
                tw.start()
                self.assertTrue(entered.wait(timeout=1.0))

                # Second worker call is blocked while 1/1 codex_exec worker slot is held
                with self.assertRaises(final_gate.GateTimeoutError):
                    final_gate.run_readonly_structured_call(
                        target, '', 'second-worker', output_schema=final_gate.OUTPUT_SCHEMA,
                        timeout=0.05, lane='worker',
                    )

                # Priority final_gate call proceeds immediately in the reserved 2nd slot
                prio = final_gate.run_readonly_structured_call(
                    target, '', 'priority-gate', output_schema=final_gate.OUTPUT_SCHEMA,
                    timeout=5, lane='priority',
                )
                self.assertEqual(prio['summary'], 'priority-gate')

                release.set()
                tw.join(timeout=2.0)
                self.assertTrue(worker_done.is_set())
                self.assertEqual(results['worker']['summary'], 'worker-review')

    def test_acp_runner_worker_lane_respects_antigravity_limit_and_interrupt_wakes(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {'TOWER_MAX_ANTIGRAVITY_TURNS': '2'}):
            # Hold the single antigravity worker slot (limit_worker=1, limit_total=2)
            held = concurrency.acquire_slot('antigravity', lane='worker', timeout=0.1)
            self.addCleanup(held.release)

            events = []
            runner = agy_acp.AcpTurnRunner(
                root_session_id='agy-worker-test',
                cwd=tmp,
                prompt='background check',
                command=['/bin/true'],
                on_change=lambda sid, **kw: events.append(kw),
                lane='worker',
                slot_wait_timeout=5.0,
            )
            t = threading.Thread(target=runner.run, daemon=True)
            t.start()

            deadline = time.monotonic() + 1.0
            while concurrency.antigravity_limiter().stats()['queued_worker'] != 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(concurrency.antigravity_limiter().stats()['queued_worker'], 1)

            # Priority slot is still immediately available
            with concurrency.slot('antigravity', lane='priority', timeout=0.05):
                self.assertEqual(concurrency.antigravity_limiter().stats()['active_priority'], 1)

            # Interrupt wakes the queued AcpTurnRunner immediately without spawning subprocess
            runner.interrupt()
            t.join(timeout=1.0)
            self.assertFalse(t.is_alive())
            self.assertIsNone(runner.process)
            self.assertEqual(events[-1]['error'], agy_acp.STOPPED_ERROR)
            self.assertEqual(concurrency.antigravity_limiter().stats()['queued'], 0)


def _swallow_cancel(fn):
    try:
        lease = fn()
        lease.release()
    except concurrency.SlotCancelledError:
        pass


if __name__ == '__main__':
    unittest.main()
