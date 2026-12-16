"""Hard budgets for quota events and Antigravity metadata."""
import sys
from pathlib import Path
import tempfile
import unittest
from collections import OrderedDict
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import antigravity_sessions as agy
from tatai.core import quota_usage as quota


class QuotaBoundsTests(unittest.TestCase):
    def test_per_file_keeps_newest_timestamps(self):
        state = quota.FileUsage(events={i: quota.Event(i, (1, 0, 0, 0)) for i in reversed(range(4100))})
        quota._trim_file_events(state)
        self.assertEqual(len(state.events), 4096)
        self.assertEqual(min(event.at for event in state.events.values()), 4)
        self.assertIn(4099, state.events)

    def test_total_budget_keeps_latest_and_handles_mixed_keys(self):
        states = {i: quota.FileUsage(events={j: quota.Event(i * 4096 + j, (1, 0, 0, 0))
                                            for j in range(4096)}) for i in range(17)}
        quota.QuotaUsage._trim_total_events(states)
        self.assertEqual(sum(len(s.events) for s in states.values()), 65536)
        self.assertEqual(len(states[0].events), 0)
        self.assertEqual(len(states[16].events), 4096)
        with patch.object(quota, 'MAX_TOTAL_EVENTS', 1):
            states = {0: quota.FileUsage(events={1: quota.Event(1, (1, 0, 0, 0)),
                                                'x': quota.Event(1, (1, 0, 0, 0))})}
            quota.QuotaUsage._trim_total_events(states)
            self.assertEqual(len(states[0].events), 1)

    def test_scan_file_budget_latest_and_stats(self):
        with tempfile.TemporaryDirectory() as temp:
            usage = quota.QuotaUsage(home=Path(temp))
            candidates = [('codex', str(i), Path(temp) / str(i)) for i in reversed(range(1028))]
            def stamp(path):
                return (1, int(path.name), (100000 + int(path.name)) * 10**9, 1)
            def update(path, stamp, host, native, prior, cutoff):
                return quota.FileUsage(stamp=stamp, events={0: quota.Event(101000, (1, 0, 0, 0))}, cwd='/fixture')
            with patch.object(quota, '_candidates', return_value=candidates), patch.object(quota, '_file_stamp', side_effect=stamp), \
                 patch.object(quota, '_update_file', side_effect=update), \
                 patch.object(quota.session_hosts, 'canonical', side_effect=lambda host, native: native):
                usage._scan(101100)
            self.assertEqual(usage.memory_stats(), dict(files=1024, total_events=1024, directories=1024, windows=0))
            self.assertNotIn(('codex', '0', Path(temp) / '0'), usage.files)
            self.assertIn(('codex', '1027', Path(temp) / '1027'), usage.files)

    def test_window_cache_expiry(self):
        usage = quota.QuotaUsage()
        usage.scanned_at = 100
        usage.windows['expired'] = (0, 1, {})
        with patch.object(quota, '_session_projects', return_value={}):
            usage.report(now=100)
        self.assertEqual(usage.memory_stats()['windows'], 1)
        self.assertNotIn('expired', usage.windows)


class AntigravityBoundsTests(unittest.TestCase):
    def test_paths_lru_and_stats(self):
        with patch.object(agy, '_paths', OrderedDict()):
            for i in range(2048):
                agy._lru_set(agy._paths, str(i), Path(str(i)), agy._PATHS_CACHE_MAX)
            agy._lru_get(agy._paths, '0')
            agy._lru_set(agy._paths, 'new', Path('new'), agy._PATHS_CACHE_MAX)
            self.assertIn('0', agy._paths)
            self.assertNotIn('1', agy._paths)
            self.assertEqual(agy.cache_stats()['paths'], 2048)
            stats = agy.cache_stats()
            stats['paths'] = 0
            self.assertEqual(len(agy._paths), 2048)

    def test_background_ids_bounded_and_drained(self):
        with patch.object(agy, '_unarchived_bg_ids', OrderedDict()):
            for i in range(520):
                agy._lru_set(agy._unarchived_bg_ids, str(i), None, agy._UNARCHIVED_BG_IDS_MAX)
            self.assertEqual(agy.cache_stats()['unarchived_bg_ids'], 512)
            ids = agy.drain_unarchived_background_ids()
            self.assertEqual(ids[0], '8')
            self.assertEqual(ids[-1], '519')
            self.assertEqual(agy.cache_stats()['unarchived_bg_ids'], 0)

    def test_all_requested_metadata_budgets(self):
        for name in ('_ANNOTATION_CACHE_MAX', '_BACKGROUND_TASK_CACHE_MAX', '_FILE_META_CACHE_MAX', '_TRANSCRIPT_META_CACHE_MAX'):
            self.assertEqual(getattr(agy, name), 2048)
        for name in ('_DESKTOP_QUESTION_CACHE_MAX', '_ROOT_TURN_CTX_CACHE_MAX', '_SUBAGENT_PARENT_CACHE_MAX'):
            self.assertEqual(getattr(agy, name), 1024)
        cache = OrderedDict()
        for i in range(2050):
            agy._lru_set(cache, i, i, agy._ANNOTATION_CACHE_MAX)
        self.assertEqual(len(cache), 2048)
        self.assertEqual(next(iter(cache)), 2)
