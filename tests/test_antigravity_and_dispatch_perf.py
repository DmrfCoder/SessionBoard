"""Annotation working-set reuse and indexed follow-up polling."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import antigravity_sessions as agy
from tatai.core import dispatch


class AntigravityDispatchPerfTests(unittest.TestCase):
    def test_2500_annotations_reuse_and_throttle(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(agy, 'APP_DIRS', ('app',)):
            base = Path(temp)
            ann = base / 'app' / 'annotations'
            ann.mkdir(parents=True)
            ids = [f'{i:08x}-0000-0000-0000-000000000000' for i in range(2500)]
            for cid in ids:
                (ann / f'{cid}.pbtxt').write_text('title: "old"\n')
            previous = agy._scan_single_app_annotations(base, 'app')
            self.assertEqual(len(previous), 2500)
            index = agy.AntigravityDiscoveryIndex(base)
            with patch.object(agy.time, 'monotonic', return_value=100):
                index._cold_scan()
            target = ann / f'{ids[-1]}.pbtxt'
            target.write_text('title: "changed"\n')
            os.utime(ann, ns=(ann.stat().st_atime_ns, ann.stat().st_mtime_ns + 1000000))
            with patch.object(agy.time, 'monotonic', return_value=101), patch.object(agy.os, 'scandir', wraps=os.scandir) as scan:
                index._delta_scan(active_native_ids=(ids[-1],))
                self.assertFalse(any(Path(c.args[0]) == ann for c in scan.call_args_list))
                self.assertEqual(index.app_anns['app'][ids[-1]][3], 'changed')
            # A retained full-scan snapshot bypasses the bounded annotation LRU.
            with patch.object(agy, '_read_annotation_cached', wraps=agy._read_annotation_cached) as read:
                agy._scan_single_app_annotations(base, 'app', prev_anns=previous)
                self.assertEqual(read.call_count, 1)
                self.assertEqual(read.call_args.args[0], str(target))
            with patch.object(agy.time, 'monotonic', return_value=111), patch.object(agy.os, 'scandir', wraps=os.scandir) as scan, patch.object(agy, '_read_annotation_cached', wraps=agy._read_annotation_cached) as read:
                index._delta_scan(active_native_ids=(ids[-1],))
                self.assertTrue(any(Path(c.args[0]) == ann for c in scan.call_args_list))
                self.assertEqual(read.call_count, 0)
            newcid = 'ffffffff-0000-0000-0000-000000000000'
            (ann / f'{newcid}.pbtxt').write_text('title: "new"\n')
            with patch.object(agy.time, 'monotonic', return_value=112):
                index._delta_scan(unread_native_ids=(newcid,))
            self.assertEqual(index.app_anns['app'][newcid][3], 'new')

    def test_changing_file_uses_one_slot(self):
        caches = (agy._desktop_question_cache, agy._subagent_step_cache,
                  agy._tail_inspect_cache, agy._root_turn_ctx_cache,
                  agy._turn_metrics_cache, agy._board_turn_cache)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'transcript.jsonl'
            for cache in caches:
                cache.clear()
            try:
                for i in range(50):
                    with path.open('a') as stream:
                        stream.write(json.dumps({'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'content': f'step {i}'}) + '\n')
                    agy.pending_desktop_question(path)
                    agy._latest_subagent_step(path)
                    agy.inspect_transcript_tail(path)
                    agy._root_turn_context(path)
                    agy.turn_metrics_summary(path)
                    agy.last_turn_is_board_followup(path)
                    for cache in caches:
                        self.assertEqual(len(cache), 1)
                self.assertEqual(agy._latest_subagent_step(path)[0], 'step 49')
            finally:
                for cache in caches:
                    cache.clear()

    def test_indexed_poll_never_iterates_cold_rows(self):
        class NoScan(dict):
            def values(self):
                raise AssertionError('cold full scan')
        rows = NoScan({str(i): {'status': 'idle'} for i in range(4000)})
        active = set()
        board = SimpleNamespace(lock=threading.RLock(), sessions=rows, followups={},
                                active_session_ids=lambda include_pending=False: active)
        self.assertFalse(dispatch._waiting_followups_active(board))
        for row in ({'status': 'running'}, {'status': 'launching'}, {'status': 'idle', 'status_pending': True}):
            rows['hot'] = row
            active.add('hot')
            self.assertTrue(dispatch._waiting_followups_active(board))
        board.active_session_ids = lambda: set()
        board.pending_session_ids = lambda: {'hot'}
        self.assertTrue(dispatch._waiting_followups_active(board))
        board.followups = {'request': {'status': 'queued'}}
        self.assertTrue(dispatch._waiting_followups_active(board))

    def test_real_board_tracked_index(self):
        from tatai.core.board import Board, _TrackedSessionsMap
        class NoScanTracked(_TrackedSessionsMap):
            def values(self):
                raise AssertionError('full tracked scan')
        board = Board.__new__(Board)
        board.lock = threading.RLock()
        board.followups = {}
        board.sessions = NoScanTracked({str(i): {'status': 'idle'} for i in range(4000)}, lock=board.lock)
        board.sessions.clear_aliases()
        self.assertFalse(dispatch._waiting_followups_active(board))
        board.sessions['0']['status'] = 'running'
        self.assertTrue(dispatch._waiting_followups_active(board))
        board.sessions['0']['status'] = 'idle'
        board.sessions['1']['status_pending'] = True
        self.assertTrue(dispatch._waiting_followups_active(board))

    def test_no_index_test_double_fallback(self):
        board = SimpleNamespace(lock=threading.RLock(), followups={}, sessions={'a': {'status': 'idle'}})
        self.assertFalse(dispatch._waiting_followups_active(board))
        board.sessions['a']['status_pending'] = True
        self.assertTrue(dispatch._waiting_followups_active(board))
