"""Stage 1 point reads, atomic restoration and removal observability."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from tatai import paths, storage
from tatai.core import board
from tatai.storage import stores
import observed_sessions

SID = '01000000-0000-4000-8000-000000000001'
OTHER = '01000000-0000-4000-8000-000000000002'


class SessionRestoreCoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.addCleanup(storage.close_wal_keeper, self.base)
        for attr, value in [('DATA_DIR', self.base), ('CREATED_THREADS_FILE', self.base / 'created-threads.json')]:
            p = patch.object(paths, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.b = object.__new__(board.Board)
        self.b.lock = threading.RLock()
        self.b.sessions = board._TrackedSessionsMap(lock=self.b.lock)
        self.b.excluded_sessions = set()
        self.b._pending_observed_deletions = set()
        self.b.archived_sessions = {SID: 100}
        self.b.observed_sessions_path = self.base / 'observed-sessions.json'
        p = patch.object(board.cli_continuations, 'root_for_child', return_value=None)
        self.root = p.start()
        self.addCleanup(p.stop)

    def row(self, **kwargs):
        return dict(session_id=SID, provider='claude', title='历史任务', updated_at=20, status='completed', **kwargs)

    def observed(self, row):
        storage.upsert_observed_sessions(self.base, [row])

    def test_invalid_ids_never_touch_storage(self):
        with patch.object(stores, 'resolve_data_dir', side_effect=AssertionError('disk')):
            for sid in ('../x', '', None, []):
                self.assertIsNone(storage.read_observed_session(self.base, sid))
                self.assertIsNone(storage.load_created_thread(self.base, sid))
                self.assertIsNone(observed_sessions.read_one(self.base / 'x.json', sid))

    def test_custom_and_legacy_json_only_sanitize_target(self):
        for name in ('custom.json', 'observed-sessions.json'):
            p = self.base / name
            p.write_text(json.dumps({'version': 1, 'sessions': {SID: self.row(), OTHER: 'broken'}}))
            self.assertEqual(observed_sessions.read_one(p, SID)['title'], '历史任务')
            self.assertIsNone(observed_sessions.read_one(p, '01000000-0000-4000-8000-000000000003'))
        self.assertFalse(storage.db_exists(self.base))

    def test_corrupt_json_and_identity_are_errors(self):
        p = self.base / 'custom.json'
        for payload in ('{', '{}', json.dumps({'version': 1, 'sessions': {SID: {'session_id': OTHER}}})):
            p.write_text(payload)
            with self.assertRaises(ValueError):
                observed_sessions.read_one(p, SID)
        p.write_text(json.dumps({SID: []}))
        with self.assertRaises(ValueError):
            storage.load_created_thread(p, SID)

    def test_sqlite_point_reads_and_explicit_created_fallback(self):
        self.observed(self.row())
        custom = self.base / 'custom.json'
        custom.write_text(json.dumps({SID: self.row(created_by_board=True)}))
        self.assertEqual(storage.read_observed_session(self.base / 'observed-sessions.json', SID)['session_id'], SID)
        self.assertIsNone(storage.load_created_thread(self.base, SID))
        self.assertTrue(storage.load_created_thread(self.base, SID, extra_sources={'created_threads': custom})['created_by_board'])
        storage.save_created_threads(self.base, {SID: self.row()})
        self.assertEqual(storage.load_created_thread(self.base / 'created-threads.json', SID)['provider'], 'claude')

    def test_sqlite_corruption_is_not_missing(self):
        self.observed(self.row())
        with storage.open_db(self.base, readonly=False) as conn:
            conn.execute('UPDATE observed_sessions SET metadata_json=? WHERE session_id=?', ('{', SID))
        with self.assertRaises(ValueError):
            storage.read_observed_session(self.base, SID)

    def test_archived_row_restores_and_logs(self):
        self.observed(self.row())
        with self.assertLogs(board._LOG, level='WARNING') as logs:
            result = self.b.resolve_or_restore_session(SID)
        self.assertEqual(result['title'], '历史任务')
        self.assertEqual(self.b.archived_sessions, {SID: 100})
        self.assertIn('source_table=observed_sessions provider=claude', logs.output[0])
        result['title'] = 'copy'
        self.assertEqual(self.b.sessions[SID]['title'], '历史任务')

    def test_merge_newer_row_preserves_flags_and_missing_fields(self):
        for created_newer in (False, True):
            self.b.sessions.clear()
            created = self.row(created_by_board=True, is_team_root=True, cwd='/tmp/project')
            created.update(updated_at=30 if created_newer else 10, title='created')
            storage.save_created_threads(self.base, {SID: created})
            self.observed(self.row())
            result = self.b.resolve_or_restore_session(SID)
            self.assertEqual(result['title'], 'created' if created_newer else '历史任务')
            self.assertTrue(result['created_by_board'])
            self.assertTrue(result['is_team_root'])
            self.assertEqual(result['cwd'], '/tmp/project')

    def test_excluded_pending_and_missing_do_not_restore(self):
        with patch.object(storage, 'load_created_thread', side_effect=AssertionError('disk')):
            for collection in (self.b.excluded_sessions, self.b._pending_observed_deletions):
                collection.add(SID)
                self.assertIsNone(self.b.resolve_or_restore_session(SID))
                collection.clear()
        self.assertIsNone(self.b.resolve_or_restore_session(SID))

    def test_background_and_child_do_not_restore(self):
        row = self.row()
        row.update(title='tower-probe')
        self.observed(row)
        self.assertIsNone(self.b.resolve_or_restore_session(SID))
        self.observed(self.row(native_session_id='native'))
        for native in (False, True):
            self.root.side_effect = lambda sid, provider: OTHER if sid == ('native' if native else SID) else None
            self.assertIsNone(self.b.resolve_or_restore_session(SID))
        self.assertNotIn(SID, self.b.sessions)

    def test_concurrent_live_row_and_exclusion_win(self):
        self.observed(self.row())
        for action in ('live', 'excluded', 'pending'):
            self.b.sessions.clear()
            self.b.excluded_sessions.clear()
            self.b._pending_observed_deletions.clear()
            def race(*args, **kwargs):
                self.assertFalse(self.b.lock._is_owned())
                if action == 'live':
                    self.b.sessions[SID] = self.row()
                    self.b.sessions[SID]['title'] = 'live'
                elif action == 'excluded':
                    self.b.excluded_sessions.add(SID)
                else:
                    self.b._pending_observed_deletions.add(SID)
                return None
            with patch.object(storage, 'load_created_thread', side_effect=race):
                result = self.b.resolve_or_restore_session(SID)
            if action == 'live':
                self.assertEqual(result['title'], 'live')
            else:
                self.assertIsNone(result)
                self.assertNotIn(SID, self.b.sessions)

    def test_parallel_cold_restores_mount_once(self):
        self.observed(self.row())
        barrier = threading.Barrier(4)
        original = observed_sessions.read_one
        def cold_read(*args, **kwargs):
            result = original(*args, **kwargs)
            barrier.wait(timeout=5)
            return result
        with patch.object(observed_sessions, 'read_one', side_effect=cold_read):
            with self.assertLogs(board._LOG, level='WARNING') as logs, ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(self.b.resolve_or_restore_session, [SID] * 4))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(len(self.b.sessions), 1)
        self.assertTrue(all(row == results[0] for row in results))

    def test_sqlite_reads_use_primary_key_and_readonly_connection(self):
        self.observed(self.row())
        storage.save_created_threads(self.base, {SID: self.row()})
        queries = []
        original = stores.open_db
        @contextmanager
        def traced(*args, **kwargs):
            self.assertTrue(kwargs['readonly'])
            with original(*args, **kwargs) as conn:
                conn.set_trace_callback(queries.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)
        with patch.object(stores, 'open_db', traced), patch.object(stores, '_prepare_read', side_effect=AssertionError('migration')):
            self.assertIsNotNone(storage.read_observed_session(self.base, SID))
            self.assertIsNotNone(storage.load_created_thread(self.base, SID))
        domain_queries = [query for query in queries if 'FROM observed_sessions' in query or 'FROM created_threads' in query]
        self.assertEqual(len(domain_queries), 2)
        self.assertTrue(all('WHERE session_id =' in query and SID in query for query in domain_queries))

    def test_storage_errors_are_wrapped_with_cause(self):
        for error in (OSError('io'), sqlite3.DatabaseError('db'), ValueError('json'), TypeError('record'), storage.StorageError('store')):
            with patch.object(storage, 'load_created_thread', side_effect=error), self.assertLogs(board._LOG, level='WARNING'):
                with self.assertRaises(board.SessionRestoreStorageError) as caught:
                    self.b.resolve_or_restore_session(SID)
            self.assertIs(caught.exception.__cause__, error)

    def test_all_removal_methods_log_once_and_missing_is_quiet(self):
        operations = [
            ('direct_pop', lambda m: m.pop(SID)),
            ('direct_del', lambda m: m.__delitem__(SID)),
            ('direct_popitem', lambda m: m.popitem()),
            ('direct_clear', lambda m: m.clear()),
            ('normal', lambda m: board.remove_session_row(m, SID, reason='normal', source='test', excluded=True)),
        ]
        for reason, operation in operations:
            m = board._TrackedSessionsMap({SID: self.row()})
            with self.assertLogs(board._LOG, level='INFO') as logs:
                operation(m)
            self.assertEqual(len(logs.output), 1)
            self.assertIn('provider=claude reason=' + reason, logs.output[0])
            self.assertIn('source=', logs.output[0])
            with patch.object(board._LOG, 'info') as info, patch.object(board._LOG, 'warning') as warning:
                m.pop(SID, None)
                board.remove_session_row(m, SID, reason='normal')
                m.clear()
                info.assert_not_called()
                warning.assert_not_called()
        with self.assertLogs(board._LOG, level='INFO') as logs:
            board.remove_session_row({SID: self.row()}, SID, reason='normal')
        self.assertIn('test_all_removal_methods_log_once', logs.output[0])
