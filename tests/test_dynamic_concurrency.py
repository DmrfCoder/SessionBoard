from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import concurrency


class DynamicConcurrencyTests(unittest.TestCase):
    def test_abundant_memory_load_staircase(self):
        for load, expected, mode in [(1.15, 12, 'steady'), (1.5, 9, 'throttled_load'),
                                     (2.49, 9, 'throttled_load'), (2.5, 6, 'throttled_pressure')]:
            with self.subTest(load=load):
                ctrl = concurrency._SystemResourceController(sampler=lambda: {
                    'load_ratio': load, 'mem_pressure': 'normal', 'mem_available_gb': 20.7})
                self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), expected)
                self.assertEqual(ctrl._mode, mode)

    def test_memory_protection_still_overrides_load(self):
        for pressure, available, load, expected in [('critical', 20, 0, 4), ('normal', 1.4, 0, 4),
                ('warn', 20, 1.5, 4), ('normal', 2.5, 1.5, 4), ('warn', 20, 1.4, 6)]:
            with self.subTest(pressure=pressure, available=available, load=load):
                ctrl = concurrency._SystemResourceController(sampler=lambda: {
                    'load_ratio': load, 'mem_pressure': pressure, 'mem_available_gb': available})
                self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), expected)

    def test_abundant_memory_does_not_disable_provider_backoff(self):
        ctrl = concurrency._SystemResourceController(sampler=lambda: {
            'load_ratio': 1.15, 'mem_pressure': 'normal', 'mem_available_gb': None})
        ctrl._rate_limit_until = time.monotonic() + 30
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 10)
        self.assertEqual(ctrl._mode, 'backoff_429')

    def test_default_codex_ceiling_is_12_and_persists_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            cfg = concurrency.get_concurrency_settings(data_dir)
            self.assertEqual(cfg['max_codex_bridges'], 12)
            self.assertEqual(cfg['max_antigravity_turns'], 12)
            self.assertTrue(cfg['dynamic_enabled'])

            updated = concurrency.set_concurrency_settings(
                data_dir, max_codex_bridges=16, max_antigravity_turns=10, dynamic_enabled=False,
            )
            self.assertEqual(
                updated,
                {'max_codex_bridges': 16, 'max_antigravity_turns': 10, 'dynamic_enabled': False},
            )

            # Force cache reload from SQLite
            with concurrency._SETTINGS_LOCK:
                concurrency._SETTINGS_CACHE['loaded_dir'] = None
            reloaded = concurrency.get_concurrency_settings(data_dir)
            self.assertEqual(
                reloaded,
                {'max_codex_bridges': 16, 'max_antigravity_turns': 10, 'dynamic_enabled': False},
            )

            with self.assertRaises(ValueError):
                concurrency.set_concurrency_settings(data_dir, max_codex_bridges=1)
            with self.assertRaises(ValueError):
                concurrency.set_concurrency_settings(data_dir, max_antigravity_turns=30)

    def test_implicit_data_dir_persists_and_reloads_settings(self):
        from tatai import paths
        from tatai.storage import stores
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, 'DATA_DIR', Path(tmp)):
            concurrency.set_concurrency_settings(data_dir=None, max_codex_bridges=24)
            with concurrency._SETTINGS_LOCK:
                concurrency._SETTINGS_CACHE['loaded_dir'] = None
            self.assertEqual(concurrency.get_concurrency_settings()['max_codex_bridges'], 24)
            self.assertEqual(concurrency.concurrency_settings_payload()['max_codex_bridges'], 24)
            stored = stores.get_kv(Path(tmp), concurrency.CONCURRENCY_SETTINGS_KV_KEY, None)
            self.assertEqual(stored['max_codex_bridges'], 24)
            self.assertTrue(list(Path(tmp).glob('*.sqlite3')))

    def test_resource_controller_fast_drop_and_slow_rise(self):
        samples = [
            {'cpu_count': 14, 'load_1m': 2.0, 'load_ratio': 0.14, 'mem_pressure': 'normal', 'mem_available_gb': 20.0},
            {'cpu_count': 14, 'load_1m': 13.0, 'load_ratio': 0.93, 'mem_pressure': 'warn', 'mem_available_gb': 2.5},
            {'cpu_count': 14, 'load_1m': 18.0, 'load_ratio': 1.28, 'mem_pressure': 'critical', 'mem_available_gb': 1.0},
            {'cpu_count': 14, 'load_1m': 2.0, 'load_ratio': 0.14, 'mem_pressure': 'normal', 'mem_available_gb': 20.0},
            {'cpu_count': 14, 'load_1m': 2.0, 'load_ratio': 0.14, 'mem_pressure': 'normal', 'mem_available_gb': 20.0},
        ]
        idx = [0]

        def sampler():
            s = samples[min(idx[0], len(samples) - 1)]
            idx[0] += 1
            return s

        ctrl = concurrency._SystemResourceController(sampler=sampler)
        # Idle start -> full configured ceiling (12)
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 12)
        # Warning pressure -> immediate fast drop to ceiling // 2 = 6
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 6)
        # Critical pressure -> immediate fast drop to floor = 4
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 4)
        # 1st idle sample -> hysteresis holds at 4
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 4)
        # 2nd consecutive idle sample -> steps up +2 to 6
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 6)

        # Fixed mode always honors configured ceiling immediately
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=False, force_sample=True), 12)

    def test_progress_aware_queue_waits_while_active_tasks_progress(self):
        limiter = concurrency.ConcurrencyLaneLimiter('codex_bridge', limit_total=2, priority_reserve=1)
        # Fill the 1 worker slot
        first = limiter.acquire('worker')
        activity = [time.monotonic()]
        acquired = []
        errors = []

        def waiter():
            try:
                lease = limiter.acquire(
                    'worker',
                    timeout=0.15,
                    progress_aware=True,
                    activity_probe=lambda: activity[0],
                    max_total_wait=5.0,
                )
                acquired.append(lease)
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=waiter)
        t.start()
        # Keep advancing activity past the 0.15s stall window (total ~0.35s)
        for _ in range(5):
            time.sleep(0.07)
            activity[0] = time.monotonic()
        # Release the first slot — waiter should succeed instead of timing out!
        first.release()
        t.join(timeout=2.0)
        self.assertEqual(errors, [])
        self.assertEqual(len(acquired), 1)
        acquired[0].release()

    def test_progress_aware_queue_times_out_when_truly_stalled(self):
        limiter = concurrency.ConcurrencyLaneLimiter('codex_bridge', limit_total=2, priority_reserve=1)
        first = limiter.acquire('worker')
        try:
            with self.assertRaises(concurrency.SlotTimeoutError):
                limiter.acquire(
                    'worker',
                    timeout=0.12,
                    progress_aware=True,
                    activity_probe=lambda: 0.0,
                    max_total_wait=2.0,
                )
        finally:
            first.release()

    def test_codex_ceiling_up_to_32_and_priority_reserve_scaling(self):
        self.assertEqual(concurrency.MAX_CODEX_BRIDGES_SETTING, 32)
        self.assertEqual(concurrency.MAX_ANTIGRAVITY_TURNS_SETTING, 24)
        self.assertEqual(concurrency._codex_bridge_priority_reserve(12), 2)
        self.assertEqual(concurrency._codex_bridge_priority_reserve(16), 4)
        self.assertEqual(concurrency._codex_bridge_priority_reserve(24), 6)
        self.assertEqual(concurrency._codex_bridge_priority_reserve(32), 6)
        self.assertEqual(concurrency.derived_worker_limit(12, concurrency._codex_bridge_priority_reserve(12)), 10)
        self.assertEqual(concurrency.derived_worker_limit(24, concurrency._codex_bridge_priority_reserve(24)), 18)
        self.assertEqual(concurrency.derived_worker_limit(32, concurrency._codex_bridge_priority_reserve(32)), 26)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with concurrency._SETTINGS_LOCK:
                saved_cache = dict(concurrency._SETTINGS_CACHE)

            def _restore_cache():
                with concurrency._SETTINGS_LOCK:
                    concurrency._SETTINGS_CACHE.clear()
                    concurrency._SETTINGS_CACHE.update(saved_cache)

            self.addCleanup(_restore_cache)
            self.addCleanup(concurrency.reset_provider_rate_limits)

            with patch.object(concurrency, '_resolve_settings_data_dir', return_value=data_dir):
                updated = concurrency.set_concurrency_settings(data_dir, max_codex_bridges=32, dynamic_enabled=False)
                self.assertEqual(updated['max_codex_bridges'], 32)
                with self.assertRaises(ValueError):
                    concurrency.set_concurrency_settings(data_dir, max_codex_bridges=33)

                payload = concurrency.concurrency_settings_payload(data_dir)
                self.assertEqual(payload['max_limit'], 32)
                self.assertEqual(payload['max_limit_antigravity'], 24)
                self.assertIn('provider_pools', payload)
                self.assertEqual(set(payload['provider_pools']), {'aiden', 'ark', 'official'})
                for pool_info in payload['provider_pools'].values():
                    self.assertIn('active_total', pool_info)
                    self.assertIn('limit_total', pool_info)
                    self.assertIn('rate_limited', pool_info)

                # Verify 24 slots yields worker=18 (priority reserve=6)
                concurrency.set_concurrency_settings(data_dir, max_codex_bridges=24, dynamic_enabled=False)
                with patch.dict('os.environ', {}, clear=False):
                    import os
                    saved_b = os.environ.pop('TOWER_MAX_CODEX_BRIDGES', None)
                    saved_w = os.environ.pop('TOWER_MAX_CODEX_BRIDGE_WORKERS', None)
                    try:
                        p24 = concurrency.concurrency_settings_payload(data_dir)
                        self.assertEqual(p24['effective_codex_total'], 24)
                        self.assertEqual(p24['effective_codex_worker'], 18)
                    finally:
                        if saved_b is not None:
                            os.environ['TOWER_MAX_CODEX_BRIDGES'] = saved_b
                        if saved_w is not None:
                            os.environ['TOWER_MAX_CODEX_BRIDGE_WORKERS'] = saved_w

    def test_provider_buckets_isolate_429_backoff_and_atomic_slot_acquire_release(self):
        self.assertEqual(concurrency.codex_provider_bucket('aiden_gw'), 'aiden')
        self.assertEqual(concurrency.codex_provider_bucket(None), 'official')
        self.assertEqual(concurrency.codex_provider_bucket(''), 'official')
        self.assertEqual(concurrency.codex_provider_bucket('openai'), 'official')
        self.assertEqual(concurrency.codex_provider_bucket('ark'), 'ark')
        self.assertEqual(concurrency.codex_provider_bucket('volcengine_ark'), 'ark')

        self.addCleanup(concurrency.reset_provider_rate_limits)
        concurrency.reset_provider_rate_limits()

        with patch.dict('os.environ', {'TOWER_MAX_CODEX_BRIDGES': '6', 'TOWER_MAX_CONCURRENT_WORKERS': '10'}):
            # 1. Aiden 429 throttles only aiden, never ark or official
            concurrency.record_upstream_rate_limit('codex_bridge', cooldown_secs=60.0, provider='aiden_gw')
            pstats = concurrency.codex_provider_runtime_stats()
            self.assertTrue(pstats['codex_aiden']['rate_limited'])
            self.assertEqual(pstats['codex_aiden']['limit_total'], 4)
            self.assertFalse(pstats['codex_ark']['rate_limited'])
            self.assertEqual(pstats['codex_ark']['limit_total'], 6)
            self.assertFalse(pstats['codex_official']['rate_limited'])
            self.assertEqual(pstats['codex_official']['limit_total'], 6)

            # Throttle aiden down to floor (2 total -> 1 worker)
            concurrency.record_upstream_rate_limit('codex_bridge', cooldown_secs=60.0, provider='aiden_gw')
            self.assertEqual(concurrency.codex_provider_runtime_stats()['codex_aiden']['limit_total'], 2)

            # Acquire 1 aiden worker slot -> saturates aiden worker limit (1/1)
            a1 = concurrency.acquire_codex_bridge_slot(lane='worker', provider='aiden_gw', timeout=0.1)
            self.addCleanup(a1.release)
            with self.assertRaises(concurrency.SlotTimeoutError):
                concurrency.acquire_codex_bridge_slot(lane='worker', provider='aiden_gw', timeout=0.03)

            # Ark worker still acquires immediately without being blocked by aiden 429
            k1 = concurrency.acquire_codex_bridge_slot(lane='worker', provider='ark', timeout=0.1)
            k2 = concurrency.acquire_codex_bridge_slot(lane='worker', provider='ark', timeout=0.1)
            self.addCleanup(k1.release)
            self.addCleanup(k2.release)

            # Reverse isolation: ark 429 does not affect official
            concurrency.record_upstream_rate_limit('codex_bridge', cooldown_secs=60.0, provider='ark')
            pstats2 = concurrency.codex_provider_runtime_stats()
            self.assertTrue(pstats2['codex_ark']['rate_limited'])
            self.assertEqual(pstats2['codex_ark']['limit_total'], 4)
            self.assertFalse(pstats2['codex_official']['rate_limited'])
            self.assertEqual(pstats2['codex_official']['limit_total'], 6)

            # Release all leases and verify zero leaks across all 3 layers
            a1.release()
            a1.release()  # idempotent
            k1.release()
            k2.release()
            self.assertEqual(concurrency.codex_bridge_limiter().stats()['active_total'], 0)
            self.assertEqual(concurrency.global_worker_limiter().stats()['active_total'], 0)
            self.assertEqual(concurrency.codex_provider_limiter('aiden_gw').stats()['active_total'], 0)
            self.assertEqual(concurrency.codex_provider_limiter('ark').stats()['active_total'], 0)


if __name__ == '__main__':
    unittest.main()
