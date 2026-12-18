"""Annotation working-set reuse and indexed follow-up polling."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import antigravity_sessions as agy
from tatai.core import dispatch, watchers
from tatai.hosts.antigravity import watch as agy_watch


def _native_id(i):
    return f'{i:08x}-0000-0000-0000-000000000000'


def _summary_db(base, count):
    app = base / 'app'
    app.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(app / 'conversation_summaries.db')
    conn.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, status TEXT, not_fully_idle INT,
            killed INT, last_modified_time TEXT, parent_conversation_id TEXT, nesting_depth INT,
            agent_name TEXT, workspace_uris TEXT, last_user_input_time TEXT, raw_summary BLOB
        );
        CREATE INDEX summary_modified ON conversation_summaries(last_modified_time);
        CREATE INDEX summary_user_input ON conversation_summaries(last_user_input_time);
        CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT);
    """)
    with conn:
        conn.executemany(
            """INSERT INTO conversation_summaries
               (conversation_id, title, status, last_modified_time, last_user_input_time, raw_summary)
               VALUES (?, ?, ?, ?, ?, zeroblob(1024))""",
            [
                (_native_id(i), f'Session {i}',
                 'CASCADE_RUN_STATUS_RUNNING' if i < 5 else 'CASCADE_RUN_STATUS_IDLE', stamp, stamp)
                for i in range(count)
                for stamp in (f'2026-12-01 10:{i // 60:02d}:{i % 60:02d}+00:00',)
            ],
        )
    return conn


class AntigravityDispatchPerfTests(unittest.TestCase):
    def test_summary_changes_use_windows_and_key_only_reconciliation(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(agy, 'APP_DIRS', ('app',)))
        writer = self.enterContext(closing(_summary_db(base, 3000)))
        index = agy.AntigravityDiscoveryIndex(base)
        original_open = agy._open_readonly_sqlite
        statements = []

        def authorize(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and table == 'conversation_summaries' and column == 'raw_summary':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def audited_open(*args, **kwargs):
            conn = original_open(*args, **kwargs)
            conn.set_authorizer(authorize)
            conn.set_trace_callback(statements.append)
            return conn

        self.enterContext(patch.object(agy, '_open_readonly_sqlite', side_effect=audited_open))
        self.assertEqual(len(index.scan_delta().items), 3000)
        statements.clear()
        with writer:
            writer.execute("UPDATE conversation_summaries SET title=?, last_modified_time=? WHERE conversation_id=?",
                           ('Changed', '2026-12-01 11:00:00+00:00', _native_id(500)))
            writer.execute("UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_IDLE' WHERE conversation_id=?",
                           (_native_id(0),))
        with patch.object(agy, '_project_summary_rows', wraps=agy._project_summary_rows) as projection:
            delta = index.scan_delta()
        items = {item['native_session_id']: item for item in delta.items}
        self.assertEqual(items[_native_id(500)]['title'], 'Changed')
        self.assertTrue(items[_native_id(0)]['idle'])
        self.assertLessEqual(len(projection.call_args.args[0]), 7)
        self.assertTrue(any('WHERE last_modified_time >=' in sql for sql in statements))
        self.assertTrue(any('WHERE last_user_input_time >=' in sql for sql in statements))
        self.assertNotIn('SELECT conversation_id FROM conversation_summaries', statements)

        def assert_reconciled(deleted, added=None):
            statements.clear()
            delta = index.scan_delta()
            self.assertNotIn(deleted, delta.all_native_ids)
            self.assertNotIn(deleted, index.app_cursors['app'].all_row_ids)
            if added:
                self.assertIn(added, delta.all_native_ids)
            self.assertIn('SELECT conversation_id FROM conversation_summaries', statements)

        with writer:
            writer.execute('DELETE FROM conversation_summaries WHERE conversation_id=?', (_native_id(20),))
        assert_reconciled(_native_id(20))
        with writer:
            writer.execute('DELETE FROM conversation_summaries WHERE conversation_id=?', (_native_id(21),))
            writer.execute('INSERT INTO conversation_summaries (conversation_id, title, last_modified_time) VALUES (?, ?, ?)',
                           (_native_id(3000), 'Backdated insert', '2026-12-01 09:00:00+00:00'))
        assert_reconciled(_native_id(21), _native_id(3000))

        child, parent = _native_id(3000), _native_id(100)
        with writer:
            writer.execute('INSERT INTO conversation_parents VALUES (?,?)', (child, parent))
        delta = index.scan_delta()
        self.assertIn(child, delta.new_subagents)
        self.assertNotIn(child, delta.all_native_ids)
        self.assertIn(child, index._children_map[parent])
        with writer:
            writer.execute('DELETE FROM conversation_parents WHERE conversation_id=?', (child,))
        delta = index.scan_delta()
        self.assertIn(child, delta.promoted_subagents)
        self.assertIn(child, delta.all_native_ids)
        self.assertNotIn(parent, index._children_map)

    def test_summary_db_without_modified_column_keeps_full_projection(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(agy, 'APP_DIRS', ('app',)))
        (base / 'app').mkdir()
        writer = self.enterContext(closing(sqlite3.connect(base / 'app' / 'conversation_summaries.db')))
        with writer:
            writer.execute('CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, raw_summary BLOB)')
            writer.execute('INSERT INTO conversation_summaries VALUES (?, ?, zeroblob(1024))', (_native_id(0), 'Old'))
        index = agy.AntigravityDiscoveryIndex(base)
        self.assertEqual(index.scan_delta().items[0]['title'], 'Old')
        self.assertIsNone(index.app_cursors['app'])
        with writer:
            writer.execute('UPDATE conversation_summaries SET title=?', ('New legacy title',))
        self.assertEqual(index.scan_delta().items[0]['title'], 'New legacy title')
        self.assertEqual(agy._scan_single_app_summary_db(base, 'app')[0][_native_id(0)]['summary_title'], 'New legacy title')

    def test_cold_rotation_discovers_transcript_created_after_brain_directory(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(agy, 'APP_DIRS', ('app',)))
        cid = _native_id(0)
        brain = base / 'app' / 'brain' / cid
        brain.mkdir(parents=True)
        index = agy.AntigravityDiscoveryIndex(base)
        self.assertEqual(index.scan_delta().items, [])
        before = brain.parent.stat().st_mtime_ns
        logs = brain / '.system_generated' / 'logs'
        logs.mkdir(parents=True)
        (logs / 'transcript.jsonl').write_text(
            '{"type":"USER_INPUT","source":"USER_EXPLICIT","content":"Without a Hook"}\n', encoding='utf-8',
        )
        self.assertEqual(brain.parent.stat().st_mtime_ns, before)
        self.assertEqual(index.scan_delta().items[0]['title'], 'Without a Hook')

    def test_2800_unread_keep_fixed_transcript_and_annotation_budgets(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(agy, 'APP_DIRS', ('app',)))
        self.enterContext(closing(_summary_db(base, 3000)))
        ann_dir = base / 'app' / 'annotations'
        ann_dir.mkdir()
        ids = [_native_id(i) for i in range(3000)]
        brain_dir = base / 'app' / 'brain'
        for cid in ids:
            (ann_dir / f'{cid}.pbtxt').write_text('title: "Before"\n', encoding='utf-8')
            logs = brain_dir / cid / '.system_generated' / 'logs'
            logs.mkdir(parents=True)
            (logs / 'transcript.jsonl').write_text(
                '{"type":"USER_INPUT","source":"USER_EXPLICIT","content":"Work"}\n', encoding='utf-8',
            )
        index = agy.AntigravityDiscoveryIndex(base)
        active = set(ids[:5])
        with patch.object(agy.time, 'monotonic', return_value=100):
            self.assertEqual(len(index.scan_delta().items), 3000)
        index.scan_delta(active_native_ids=active)

        sample = []
        for unread in ((), ids[200:]):
            with patch.object(agy.os, 'stat', wraps=os.stat) as stat_calls, \
                 patch.object(agy.os, 'lstat', wraps=os.lstat) as lstat_calls, \
                 patch.object(agy, '_inspect_transcript_meta', wraps=agy._inspect_transcript_meta) as reads:
                started = time.perf_counter()
                index.scan_delta(active_native_ids=active, unread_native_ids=unread)
                elapsed_ms = (time.perf_counter() - started) * 1000
            sample.append((stat_calls.call_count, lstat_calls.call_count, reads.call_count, elapsed_ms))
            self.assertLessEqual(reads.call_count, len(active) + agy._COLD_SHARD_SIZE)
            self.assertLessEqual(lstat_calls.call_count, len(active) + agy._UNREAD_ANN_SHARD_SIZE)
        self.assertEqual(sample[0][:3], sample[1][:3])
        print(f'Antigravity, 0 and 2800 historical unread: stat/lstat/transcripts/ms {sample}')

        # Replace one file atomically, then edit it in place. Both changes reach the read marker.
        def annotation(path, timestamp, title, archived=False):
            path.write_text(
                f'title: "{title}"\nlast_user_view_time: {{ seconds: {timestamp} }}\n'
                + ('archived: true\n' if archived else ''), encoding='utf-8',
            )

        cid = ids[-1]
        target = ann_dir / f'{cid}.pbtxt'
        replacement = ann_dir / 'replacement'
        annotation(replacement, 1765000100, 'Atomic')
        os.replace(replacement, target)
        with patch.object(agy.time, 'monotonic', return_value=111):
            delta = index.scan_delta()
        item = next(item for item in delta.items if item['native_session_id'] == cid)
        self.assertEqual((item['last_view_at'], item['annotation_title']), (1765000100.0, 'Atomic'))

        original_mtime = ann_dir.stat().st_mtime_ns
        annotation(target, 1765000200, 'In place', archived=True)
        self.assertEqual(ann_dir.stat().st_mtime_ns, original_mtime)
        # Near the end of the rotation, the file must still be found without a targeted hint.
        bound = (len(ids) + agy._UNREAD_ANN_SHARD_SIZE - 1) // agy._UNREAD_ANN_SHARD_SIZE
        with patch.object(agy, '_inspect_transcript_meta', wraps=agy._inspect_transcript_meta) as inspect:
            for _ in range(bound):
                delta = index.scan_delta()
                if item := next((row for row in delta.items if row['native_session_id'] == cid), None):
                    self.assertEqual((item['last_view_at'], item['annotation_title'], item['archived']),
                                     (1765000200.0, 'In place', True))
                    self.assertFalse(any(cid in str(call.args[0]) for call in inspect.call_args_list[-21:]))
                    break
            else:
                self.fail('annotation rotation missed the in-place write')

    def test_poll_and_host_collector_use_active_index_without_reading_unread_set(self):
        from tatai.core.board import Board, _TrackedSessionsMap

        class NoColdScan(_TrackedSessionsMap):
            def values(self):
                raise AssertionError('scanned historical sessions')

            items = values

            def unread_session_ids(self, *args, **kwargs):
                raise AssertionError('materialized historical unread IDs')

        board = Board.__new__(Board)
        board.lock = threading.RLock()
        board.followups = {}
        board.sessions = NoColdScan({
            str(i): {'provider': 'antigravity', 'native_session_id': _native_id(i), 'status': 'completed',
                     'app_unread': i < 2800}
            for i in range(3000)
        }, lock=board.lock)
        board.sessions.clear_aliases()
        self.assertEqual(watchers._antigravity_poll_interval(board, False, 2), (6.0, 3))
        board.sessions['0']['status_pending'] = True
        board.followups['1'] = {'status': 'running'}
        self.assertEqual(watchers._antigravity_poll_interval(board, False, 2), (2.0, 0))
        active, unread = set(), set()
        with board.lock:
            agy_watch._collect_active_and_unread_natives_locked(board, active, unread)
        self.assertEqual(active, {_native_id(0), _native_id(1)})
        self.assertFalse(unread)
        board.sessions['0']['status_pending'] = False
        self.assertEqual(watchers._antigravity_poll_interval(board, False, 2), (2.0, 0))
        board.followups['1']['status'] = 'completed'
        self.assertEqual(watchers._antigravity_poll_interval(board, False, 2), (6.0, 3))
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
