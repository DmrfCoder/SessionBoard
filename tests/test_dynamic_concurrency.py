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
                    'cpu_busy_pct': None, 'load_ratio': load, 'mem_pressure': 'normal', 'mem_available_gb': 20.7})
                self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 12)
                self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), expected)
                self.assertEqual(ctrl._mode, mode)

    def test_memory_protection_still_overrides_load(self):
        for sample, expected in [({'mem_pressure_raw': 'critical', 'mem_available_gb': 20}, 4),
                                 ({'mem_available_gb': 1.4}, 4), ({'mem_free_pct': 10}, 4)]:
            with self.subTest(sample=sample):
                ctrl = concurrency._SystemResourceController(sampler=lambda: sample)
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
        # Single warning sample is held pending confirmation
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 12)
        # Critical pressure -> immediate fast drop to floor = 4
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 4)
        # 1st idle sample -> hysteresis holds at 4
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 4)
        # 2nd consecutive idle sample -> steps up max(2, ceiling // 4)
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 7)

        # Fixed mode always honors configured ceiling immediately
        self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=False, force_sample=True), 12)

    def test_compressed_memory_warning_and_distorted_load_are_diagnostic_only(self):
        ctrl = concurrency._SystemResourceController(sampler=lambda: {
            'cpu_busy_pct': 30, 'load_ratio': 3.1, 'mem_pressure_raw': 'warn',
            'mem_free_pct': 47, 'mem_available_gb': 12, 'mem_total_gb': 48})
        for _ in range(3):
            snapshot = ctrl.snapshot(12, dynamic_enabled=True, force_sample=True)
            self.assertEqual(snapshot['effective_codex_total'], 12)
            self.assertEqual(snapshot['mem_pressure_raw'], 'warn')
            self.assertEqual(snapshot['mem_pressure'], 'normal')
            self.assertEqual(snapshot['cpu_idle_pct'], 70)
            self.assertEqual(snapshot['throttle_reason'], '')

    def test_pressure_grades_confirmed_once_per_fresh_sample(self):
        for cpu, mem, expected, reason in [(88, 'normal', 9, 'CPU 负载较高'),
                                          (95, 'normal', 6, 'CPU 持续满载'),
                                          (30, 'warn', 9, '内存压力偏高'),
                                          (95, 'warn', 4, 'CPU 与内存同时承压')]:
            with self.subTest(cpu=cpu, mem=mem):
                ctrl = concurrency._SystemResourceController(sampler=lambda: {
                    'cpu_busy_pct': cpu, 'mem_pressure_raw': mem, 'mem_free_pct': 25, 'mem_available_gb': 4})
                self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 12)
                for _ in range(5):
                    self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True), 12)
                snap = ctrl.snapshot(12, dynamic_enabled=True, force_sample=True)
                self.assertEqual(snap['effective_codex_total'], expected)
                self.assertEqual(snap['throttle_reason'], reason)

    def test_cpu_spike_resets_confirmation_and_recovery_scales(self):
        sample = {'cpu_busy_pct': 95, 'mem_available_gb': 12}
        ctrl = concurrency._SystemResourceController(sampler=lambda: dict(sample))
        take = lambda: ctrl.effective_codex_limit(24, dynamic_enabled=True, force_sample=True)
        self.assertEqual(take(), 24)
        sample['cpu_busy_pct'] = 30
        self.assertEqual(take(), 24)
        sample['cpu_busy_pct'] = 95
        self.assertEqual(take(), 24)
        self.assertEqual(take(), 12)
        sample['cpu_busy_pct'] = 30
        self.assertEqual(take(), 12)
        self.assertEqual(take(), 18)
        self.assertEqual(take(), 18)
        self.assertEqual(take(), 24)

    def test_small_ceiling_and_proportional_priority_reserve(self):
        for total, reserve in [(4, 1), (5, 1), (6, 2), (12, 2), (24, 6), (32, 6)]:
            self.assertEqual(concurrency._codex_bridge_priority_reserve(total), reserve)
            self.assertEqual(concurrency._antigravity_priority_reserve(total), reserve)
        ctrl = concurrency._SystemResourceController(sampler=lambda: {'mem_pressure_raw': 'critical'})
        self.assertEqual(ctrl.effective_codex_limit(2, dynamic_enabled=True, force_sample=True), 2)

    def test_uint32_cpu_tick_wrap_and_minimum_baseline_interval(self):
        previous = (0xFFFFFFFE, 10, 0xFFFFFFFE, 0)
        current = (2, 12, 6, 0)
        self.assertEqual(concurrency._cpu_tick_delta(previous, current), (4, 2, 8, 0))
        with patch.object(concurrency, '_CPU_TICKS_PREV', (10.0, previous, 'mach_ticks')), \
                patch.object(concurrency, '_CPU_BUSY_PCT', 12.3), \
                patch.object(concurrency, '_read_cpu_ticks', return_value=(current, 'mach_ticks')), \
                patch.object(concurrency.time, 'monotonic', return_value=10.1):
            self.assertEqual(concurrency._sample_cpu(), (12.3, 'mach_ticks'))
            self.assertEqual(concurrency._CPU_TICKS_PREV[0], 10.0)
            with patch.object(concurrency.time, 'monotonic', return_value=10.3):
                self.assertEqual(concurrency._sample_cpu(), (42.9, 'mach_ticks'))

    def test_default_host_sampler_shared_but_injected_samplers_independent(self):
        with patch.object(concurrency, '_HOST_SAMPLE_CACHE', {}), \
                patch.object(concurrency, '_sample_host_resources', return_value={'cpu_busy_pct': 30}) as sampler:
            first, second = concurrency._SystemResourceController(), concurrency._SystemResourceController()
            first.snapshot(12, dynamic_enabled=True)
            second.snapshot(12, dynamic_enabled=True)
            self.assertEqual(sampler.call_count, 1)
        from unittest.mock import Mock
        injected = Mock(return_value={'cpu_busy_pct': 30})
        first, second = concurrency._SystemResourceController(injected), concurrency._SystemResourceController(injected)
        first.snapshot(12, dynamic_enabled=True, force_sample=True)
        second.snapshot(12, dynamic_enabled=True, force_sample=True)
        self.assertEqual(injected.call_count, 2)

    def test_shared_cached_sample_does_not_confirm_pressure_twice(self):
        with patch.object(concurrency, '_HOST_SAMPLE_CACHE', {}), \
                patch.object(concurrency, '_HOST_SAMPLE_AT', 0), \
                patch.object(concurrency, '_sample_host_resources', return_value={'cpu_busy_pct': 95}):
            ctrl = concurrency._SystemResourceController()
            take = lambda: ctrl.effective_codex_limit(12, dynamic_enabled=True)
            self.assertEqual(take(), 12)
            self.assertEqual(take(), 12)
            self.assertEqual(ctrl._pressure_streak, 1)
            with patch.object(concurrency, '_HOST_SAMPLE_AT', 0):
                ctrl._last_sampled_at = 0
                self.assertEqual(take(), 6)

    def test_memory_normalization_without_percentage(self):
        for sample, expected in [({'mem_pressure_raw': 'warn', 'mem_available_gb': 8}, 'normal'),
                                 ({'mem_pressure_raw': 'warn', 'mem_available_gb': 4, 'mem_total_gb': 16}, 'normal'),
                                 ({'mem_pressure_raw': 'warn', 'mem_free_pct': 25, 'mem_available_gb': 12}, 'warn'),
                                 ({'mem_pressure_raw': 'critical', 'mem_free_pct': 47, 'mem_available_gb': 12}, 'critical')]:
            self.assertEqual(concurrency._effective_mem_pressure(sample), expected)

    def test_fixed_mode_still_reports_resources_without_throttling(self):
        ctrl = concurrency._SystemResourceController(sampler=lambda: {
            'cpu_busy_pct': 95, 'mem_free_pct': 8, 'mem_available_gb': 1})
        sample = ctrl.snapshot(12, dynamic_enabled=False, force_sample=True)
        self.assertEqual(sample['cpu_busy_pct'], 95)
        self.assertEqual(sample['mem_pressure'], 'critical')
        self.assertEqual(sample['effective_codex_total'], 12)
        self.assertEqual(sample['mode'], 'fixed')
        self.assertEqual(sample['throttle_reason'], '')

    def test_native_darwin_memory_layout_and_fallback(self):
        import ctypes
        from unittest.mock import Mock
        lib = Mock()
        def statistics(host, kind, words, count):
            values = ctypes.cast(words, ctypes.POINTER(ctypes.c_uint32))
            for index, value in [(0, 100), (2, 200), (3, 99999), (22, 300), (23, 400)]:
                values[index] = value
            return 0
        lib.host_statistics64.side_effect = statistics
        values = {'kern.memorystatus_vm_pressure_level': 2, 'kern.memorystatus_level': 47,
                  'hw.memsize': 48 * 1024 ** 3, 'hw.pagesize': 16384}
        with patch.object(concurrency.sys, 'platform', 'darwin'), \
                patch.object(concurrency, '_native_lib', return_value=lib), \
                patch.object(concurrency, '_sysctl_value', side_effect=lambda lib, name, ctype: values[name]), \
                patch.object(concurrency.subprocess, 'run', side_effect=AssertionError('native path must not spawn')):
            sample = concurrency._sample_memory()
            self.assertEqual(sample['mem_free_pct'], 47)
            self.assertEqual(sample['mem_pressure_raw'], 'warn')
            self.assertEqual(sample['mem_available_gb'], round(1000 * 16384 / 1024 ** 3, 2))
        with patch.object(concurrency.sys, 'platform', 'darwin'), \
                patch.object(concurrency, '_native_lib', side_effect=OSError()), \
                patch.object(concurrency.subprocess, 'run', side_effect=[
                    Mock(returncode=0, stdout='2\n51539607552\n47\n'),
                    Mock(returncode=0, stdout='Mach Virtual Memory Statistics: (page size of 16384 bytes)\n'
                         'Pages free: 100.\nPages inactive: 200.\nPages speculative: 300.\nPages purgeable: 400.\n')]):
            sample = concurrency._sample_memory()
            self.assertEqual(sample['mem_free_pct'], 47)
            self.assertEqual(sample['mem_total_gb'], 48)
            self.assertEqual(sample['mem_available_gb'], round(1000 * 16384 / 1024 ** 3, 2))

    def test_linux_cpu_and_memory_read_without_subprocess(self):
        from unittest.mock import mock_open
        with patch.object(concurrency.sys, 'platform', 'linux'), \
                patch('builtins.open', mock_open(read_data='cpu 10 2 3 40 5 6 7 8 1 0\n')), \
                patch.object(concurrency.subprocess, 'run', side_effect=AssertionError('must not spawn')):
            ticks, source = concurrency._read_cpu_ticks()
            self.assertEqual(ticks, (12, 24, 45, 0))
            self.assertEqual(source, 'proc_stat')
        with patch.object(concurrency.sys, 'platform', 'linux'), \
                patch('builtins.open', mock_open(read_data='MemTotal: 16777216 kB\nMemAvailable: 8388608 kB\n')):
            sample = concurrency._sample_memory()
            self.assertEqual(sample['mem_free_pct'], 50)
            self.assertEqual(sample['mem_available_gb'], 8)

    def test_cpu_pressure_threshold_boundaries(self):
        for busy, expected in [(0, 'normal'), (69.9, 'normal'), (70, 'warm'), (84.9, 'warm'),
                               (85, 'high'), (92.9, 'high'), (93, 'critical'), (100, 'critical')]:
            self.assertEqual(concurrency._effective_cpu_pressure({'cpu_busy_pct': busy, 'load_ratio': 99}), expected)
        for ratio, expected in [(0.99, 'normal'), (1, 'warm'), (1.49, 'warm'),
                                (1.5, 'high'), (2.49, 'high'), (2.5, 'critical')]:
            self.assertEqual(concurrency._effective_cpu_pressure({'cpu_busy_pct': None, 'load_ratio': ratio}), expected)

    def test_cpu_warm_holds_full_speed_and_resets_pending_mode(self):
        for busy, expected, mode in [(76, 12, 'steady'), (88, 9, 'throttled_load'), (95, 6, 'throttled_pressure')]:
            with self.subTest(busy=busy):
                ctrl = concurrency._SystemResourceController(lambda: {'cpu_busy_pct': busy, 'mem_available_gb': 12})
                ctrl._mode = 'recovering'
                first = ctrl.snapshot(12, dynamic_enabled=True, force_sample=True)
                self.assertEqual(first['effective_codex_total'], 12)
                self.assertEqual(first['mode'], 'steady')
                second = ctrl.snapshot(12, dynamic_enabled=True, force_sample=True)
                self.assertEqual(second['effective_codex_total'], expected)
                self.assertEqual(second['mode'], mode)

    def test_alternating_cpu_grades_and_memory_escalation_confirm_pressure(self):
        for samples, expected, mode in [([{'cpu_busy_pct': 88}, {'cpu_busy_pct': 95}], 6, 'throttled_pressure'),
                                        ([{'cpu_busy_pct': 95}, {'cpu_busy_pct': 88}], 9, 'throttled_load'),
                                        ([{'mem_pressure_raw': 'warn', 'cpu_busy_pct': 30},
                                          {'mem_pressure_raw': 'warn', 'cpu_busy_pct': 88}], 6, 'throttled_pressure'),
                                        ([{'mem_pressure_raw': 'warn', 'cpu_busy_pct': 30},
                                          {'mem_pressure_raw': 'warn', 'cpu_busy_pct': 95}], 4, 'throttled_critical')]:
            with self.subTest(samples=samples):
                iterator = iter(samples)
                ctrl = concurrency._SystemResourceController(lambda: {
                    'mem_free_pct': 25, 'mem_available_gb': 4, **next(iterator)})
                self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 12)
                result = ctrl.snapshot(12, dynamic_enabled=True, force_sample=True)
                self.assertEqual(ctrl._pressure_streak, 2)
                self.assertEqual(result['effective_codex_total'], expected)
                self.assertEqual(result['mode'], mode)

    def test_memory_warn_depth_and_normalization_boundaries(self):
        for available, free, expected in [(4, 25, 9), (2.2, 25, 9), (2.19, 25, 6),
                                          (4, 15, 6), (4, 15.1, 9)]:
            ctrl = concurrency._SystemResourceController(lambda: {
                'cpu_busy_pct': 30, 'mem_pressure_raw': 'warn',
                'mem_available_gb': available, 'mem_free_pct': free})
            self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 12)
            self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), expected)
        for sample, expected in [({'mem_free_pct': 30}, 'normal'),
                                 ({'mem_free_pct': 20}, 'warn'),
                                 ({'mem_free_pct': 10}, 'critical'),
                                 ({'mem_available_gb': 2, 'mem_total_gb': 4}, 'warn'),
                                 ({'mem_available_gb': 3, 'mem_total_gb': 15}, 'normal'),
                                 ({'mem_available_gb': 4, 'mem_total_gb': 0}, 'warn')]:
            self.assertEqual(concurrency._effective_mem_pressure({'mem_pressure_raw': 'warn', **sample}), expected)

    def test_sixteen_gb_mac_recovers_with_five_gb_available(self):
        for sample in [{'mem_free_pct': 38, 'mem_available_gb': 5, 'mem_total_gb': 16},
                       {'mem_available_gb': 5, 'mem_total_gb': 16}]:
            ctrl = concurrency._SystemResourceController(lambda: {'cpu_busy_pct': 30, **sample})
            ctrl._effective_limit = 9
            self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 9)
            self.assertEqual(ctrl.effective_codex_limit(12, dynamic_enabled=True, force_sample=True), 12)

    def test_force_sample_really_refreshes_shared_cache(self):
        with patch.object(concurrency, '_HOST_SAMPLE_CACHE', {}), \
                patch.object(concurrency, '_HOST_SAMPLE_SEQ', 0), \
                patch.object(concurrency, '_sample_host_resources', side_effect=[
                    {'cpu_busy_pct': None}, {'cpu_busy_pct': 95}, {'cpu_busy_pct': 95}]) as sampler:
            ctrl = concurrency._SystemResourceController()
            first = ctrl.snapshot(12, dynamic_enabled=True)
            self.assertIsNone(first['cpu_busy_pct'])
            second = ctrl.snapshot(12, dynamic_enabled=True, force_sample=True)
            self.assertEqual(second['cpu_busy_pct'], 95)
            self.assertEqual(second['effective_codex_total'], 12)
            third = ctrl.snapshot(12, dynamic_enabled=True, force_sample=True)
            self.assertEqual(third['effective_codex_total'], 6)
            self.assertEqual(sampler.call_count, 3)
            self.assertEqual(concurrency._HOST_SAMPLE_SEQ, 3)

    def test_other_controller_refresh_is_consumed_once_without_force(self):
        with patch.object(concurrency, '_HOST_SAMPLE_CACHE', {}), \
                patch.object(concurrency, '_HOST_SAMPLE_SEQ', 0), \
                patch.object(concurrency, '_sample_host_resources', return_value={'cpu_busy_pct': 95}) as sampler:
            first, second = concurrency._SystemResourceController(), concurrency._SystemResourceController()
            first.snapshot(12, dynamic_enabled=True)
            second.snapshot(12, dynamic_enabled=True, force_sample=True)
            self.assertEqual(first.effective_codex_limit(12, dynamic_enabled=True), 6)
            self.assertEqual(first._pressure_streak, 2)
            for _ in range(3):
                first.effective_codex_limit(12, dynamic_enabled=True)
            self.assertEqual(first._pressure_streak, 2)
            self.assertEqual(sampler.call_count, 2)

    def test_payload_force_refresh_samples_once_for_both_hosts(self):
        from unittest.mock import Mock
        shared = concurrency._SystemResourceController()
        for second in [concurrency._SystemResourceController(),
                       concurrency._SystemResourceController(Mock(return_value={'cpu_busy_pct': 30}))]:
            with self.subTest(injected=second._sampler is not concurrency._shared_host_resources), \
                    patch.object(concurrency, '_HOST_SAMPLE_CACHE', {}), \
                    patch.object(concurrency, '_HOST_SAMPLE_SEQ', 0), \
                    patch.object(concurrency, '_RESOURCE_CONTROLLER', shared), \
                    patch.object(concurrency, '_AGY_RESOURCE_CONTROLLER', second), \
                    patch.object(concurrency, 'get_concurrency_settings', return_value={
                        'max_codex_bridges': 12, 'max_antigravity_turns': 12, 'dynamic_enabled': True}), \
                    patch.object(concurrency, '_sample_host_resources', return_value={'cpu_busy_pct': 30}) as sampler:
                # Reset controllers between independently patched sequence domains.
                shared._last_host_sample_seq = -1
                first = concurrency.concurrency_settings_payload(force_sample=True)
                self.assertEqual(sampler.call_count, 1)
                self.assertEqual(first['resource']['cpu_busy_pct'], 30)
                self.assertEqual(first['resource_antigravity']['cpu_busy_pct'], 30)
                if second._sampler is not concurrency._shared_host_resources:
                    self.assertEqual(second._sampler.call_count, 1)
                else:
                    self.assertEqual(shared._last_host_sample_seq, second._last_host_sample_seq)

    def test_native_library_and_host_port_initialize_only_once(self):
        import ctypes
        from unittest.mock import Mock
        lib = Mock()
        lib.mach_host_self.return_value = 123
        lib.host_statistics.return_value = 0
        lib.host_statistics64.return_value = 0
        values = {'kern.memorystatus_vm_pressure_level': 1, 'kern.memorystatus_level': 47,
                  'hw.memsize': 48 * 1024 ** 3, 'hw.pagesize': 16384}
        with patch.object(concurrency, '_NATIVE_LIB', None), \
                patch.object(concurrency, '_MACH_HOST_PORT', None), \
                patch.object(concurrency.ctypes, 'CDLL', return_value=lib) as load, \
                patch.object(concurrency.sys, 'platform', 'darwin'), \
                patch.object(concurrency, '_sysctl_value', side_effect=lambda lib, name, ctype: values[name]):
            for _ in range(3):
                self.assertIs(concurrency._native_lib(), lib)
                concurrency._read_cpu_ticks()
                concurrency._sample_memory()
            load.assert_called_once_with('/usr/lib/libSystem.B.dylib')
            lib.mach_host_self.assert_called_once_with()
            self.assertIs(lib.mach_host_self.restype, ctypes.c_uint32)
            self.assertEqual(lib.host_statistics.call_args.args[0], 123)
            self.assertEqual(lib.host_statistics64.call_args.args[0], 123)
        injected = Mock()
        injected.mach_host_self.return_value = 456
        self.assertEqual(concurrency._mach_host_port(injected), 456)
        injected.mach_host_self.assert_called_once_with()

    def test_sampler_runs_outside_controller_lock(self):
        entered, release = threading.Event(), threading.Event()
        def sampler():
            entered.set()
            release.wait(2)
            return {'cpu_busy_pct': 30}
        ctrl = concurrency._SystemResourceController(sampler)
        thread = threading.Thread(target=lambda: ctrl.snapshot(12, dynamic_enabled=True, force_sample=True))
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertTrue(ctrl._lock.acquire(blocking=False))
            ctrl._lock.release()
            ctrl.on_settings_changed(12)
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())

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
