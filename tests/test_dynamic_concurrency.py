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


if __name__ == '__main__':
    unittest.main()
