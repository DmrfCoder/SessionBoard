"""Real SQLite coverage for isolated continuation domains and bounded writes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cli_continuations as cont
import session_hosts as hosts


class ContinuationHotColdTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'hosts.sqlite3'
        for attr, val in (('DB', self.path), ('DATA_DIR', self.path.parent)):
            p = patch.object(hosts, attr, val)
            p.start()
            self.addCleanup(p.stop)
        cont._invalidate_cache()
        with hosts.write_database(ensure_schema=cont._ensure_schema) as db:
            db.execute('CREATE TABLE board_outbox(id INTEGER PRIMARY KEY, value TEXT)')
            db.executemany('INSERT INTO cli_continuations VALUES(?,?,NULL,?,0,?,0)',
                           [(f'cold-{i}', 'codex', '[]', '[]') for i in range(2090)])
            db.executemany('INSERT INTO cli_continuations VALUES(?,?,?,?,0,?,0)',
                           [(f'root-{i}', 'codex', f'native-{i}', '[]', '[]') for i in range(8)])
            db.executemany('INSERT INTO cli_child_map VALUES(?,?,?,?,0)',
                           [(f'child-{i}', 'codex', f'native-child-{i}', f'root-{i % 8}') for i in range(11)])
        cont._invalidate_cache()

    def external(self, sql, params=()):
        with closing(sqlite3.connect(self.path, timeout=0)) as db:
            db.execute(sql, params)
            db.commit()

    def test_partial_index_only_eight_active_rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            plan = str(db.execute('EXPLAIN QUERY PLAN SELECT * FROM cli_continuations WHERE ' + cont._ACTIVE_WHERE).fetchall())
            self.assertIn('idx_cli_continuations_active', plan)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM cli_continuations').fetchone()[0], 2098)
        self.assertEqual(len(cont.all_continuations()), 8)
        self.assertIsNone(cont.get('cold-0'))
        self.assertEqual(len(cont.all_child_ids()), 11)

    def test_child_and_continuation_queries_are_disjoint(self):
        with patch.object(cont, '_readonly_rows', wraps=cont._readonly_rows) as read:
            self.assertEqual(len(cont.all_child_ids()), 11)
            self.assertEqual(cont.root_for_child('child-0'), 'root-0')
            self.assertEqual(cont.root_for_child('native-child-0', 'codex'), 'root-0')
            self.assertEqual(read.call_count, 1)
            self.assertNotIn('FROM cli_continuations', str(read.call_args_list))
            read.reset_mock()
            self.assertEqual(len(cont.all_continuations()), 8)
            self.assertEqual(cont.get('root-0')['active_cli_id'], 'native-0')
            cont.active_native_id('root-0')
            cont.peek_unsynced_for_app('root-0')
            self.assertEqual(read.call_count, 1)
            self.assertNotIn('FROM cli_child_map', str(read.call_args_list))

    def test_external_unrelated_wal_writes_never_rescan_either_domain(self):
        cont.all_continuations()
        cont.all_child_ids()
        rev = cont.continuations_revision()
        with patch.object(cont, '_readonly_rows', side_effect=AssertionError('unexpected rescan')):
            for i in range(25):
                self.external('INSERT INTO board_outbox(value) VALUES(?)', (str(i),))
                self.external('INSERT INTO session_hosts VALUES(?,?,?,?,?)',
                              (f'host-{i}', 'codex', f'host-{i}', None, i))
                self.assertEqual(len(cont.all_continuations()), 8)
                self.assertEqual(len(cont.all_child_ids()), 11)
                self.assertEqual(cont.continuations_revision(), rev)

    def test_unrelated_write_during_load_does_not_discard_snapshot(self):
        original = cont._readonly_rows
        def racing(sql, params=()):
            rows = original(sql, params)
            self.external('INSERT INTO board_outbox(value) VALUES(?)', (sql,))
            return rows
        with patch.object(cont, '_readonly_rows', side_effect=racing) as read:
            cont.all_continuations()
            cont.all_child_ids()
            cont.all_continuations()
            cont.all_child_ids()
            self.assertEqual(read.call_count, 2)

    def test_sixteen_threads_single_flight_each_domain(self):
        for fn, lock_name in ((cont.all_continuations, '_cont_load_lock'),
                              (cont.all_child_ids, '_child_load_lock')):
            barrier = threading.Barrier(16)
            def worker(_):
                barrier.wait(timeout=5)
                return fn()
            with patch.object(cont, '_readonly_rows', wraps=cont._readonly_rows) as read:
                with ThreadPoolExecutor(max_workers=16) as pool:
                    results = list(pool.map(worker, range(16)))
                self.assertTrue(all(r == results[0] for r in results))
                self.assertEqual(read.call_count, 1, lock_name)

    def test_hot_reads_never_wait_on_load_locks(self):
        cont.all_continuations()
        cont.all_child_ids()
        with cont._cont_load_lock, cont._child_load_lock:
            with ThreadPoolExecutor(max_workers=2) as pool:
                a = pool.submit(cont.get, 'root-0')
                b = pool.submit(cont.root_for_child, 'child-0')
                self.assertIsNotNone(a.result(timeout=1))
                self.assertEqual(b.result(timeout=1), 'root-0')

    def test_advance_never_writes_missing_or_nonincreasing_counts(self):
        cont.all_continuations()
        with patch.object(hosts, 'write_database', side_effect=AssertionError('unexpected write')):
            cont.advance_synced_app_count('absent', 'codex', 100)
            cont.advance_synced_app_count('cold-0', 'codex', 100)
            cont.advance_synced_app_count('root-0', 'codex', 0)
        before = cont.continuations_revision()
        cont.advance_synced_app_count('root-0', 'codex', 4)
        self.assertEqual(cont.get('root-0')['synced_app_count'], 4)
        self.assertNotEqual(before, cont.continuations_revision())
        with patch.object(hosts, 'write_database', side_effect=AssertionError('unexpected write')):
            cont.advance_synced_app_count('root-0', 'codex', 4)
            cont.advance_synced_app_count('root-0', 'codex', 3)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM cli_continuations').fetchone()[0], 2098)

    def test_external_domain_changes_are_immediately_visible_and_independent(self):
        cont.all_continuations()
        cont.all_child_ids()
        before = cont.continuations_revision()
        self.external("UPDATE cli_continuations SET active_cli_id='new-id' WHERE root_session_id='root-0'")
        with patch.object(cont, '_readonly_rows', wraps=cont._readonly_rows) as read:
            self.assertEqual(cont.get('root-0')['active_cli_id'], 'new-id')
            self.assertEqual(len(cont.all_child_ids()), 11)
            self.assertEqual(read.call_count, 1)
        middle = cont.continuations_revision()
        self.assertNotEqual(before[0], middle[0])
        self.assertEqual(before[1], middle[1])
        self.external("UPDATE cli_child_map SET root_session_id='root-7' WHERE child_session_id='child-0'")
        with patch.object(cont, '_readonly_rows', wraps=cont._readonly_rows) as read:
            self.assertEqual(cont.root_for_child('child-0'), 'root-7')
            self.assertEqual(len(cont.all_continuations()), 8)
            self.assertEqual(read.call_count, 1)
        after = cont.continuations_revision()
        self.assertEqual(after[0], middle[0])
        self.assertNotEqual(after[1], middle[1])
        self.external("DELETE FROM cli_continuations WHERE root_session_id='root-0'")
        self.assertIsNone(cont.get('root-0'))
        self.external("DELETE FROM cli_child_map WHERE child_session_id='child-0'")
        self.assertIsNone(cont.root_for_child('child-0'))

    def test_revision_only_probes_versions_and_missing_database_stays_missing(self):
        with patch.object(cont, '_readonly_rows', side_effect=AssertionError('row scan')):
            first = cont.continuations_revision()
            self.assertEqual(first, cont.continuations_revision())
            self.assertIsInstance(first, tuple)
            with patch.object(hosts, 'DB', self.path.parent / 'absent.sqlite3'):
                self.assertEqual(cont.continuations_revision(), ('cli-continuations-missing',))
                self.assertEqual(cont._load_snapshot(), ({}, {}, {}))
                self.assertFalse(hosts.DB.exists())

    def test_legacy_readonly_database_without_triggers_falls_back_without_writes(self):
        legacy = self.path.parent / 'legacy.sqlite3'
        with closing(sqlite3.connect(legacy)) as db:
            db.executescript(cont._SCHEMA)
            db.execute("INSERT INTO cli_continuations VALUES('old','codex','one','[]',0,'[]',0)")
            db.commit()
        legacy.chmod(0o444)
        with patch.object(hosts, 'DB', legacy), \
             patch.object(hosts, 'database', side_effect=AssertionError('write')), \
             patch.object(hosts, 'write_database', side_effect=AssertionError('write')):
            self.assertEqual(cont.get('old')['active_cli_id'], 'one')
            first = cont.continuations_revision()
            # Simulate an old external process committing a new database image.
            legacy.chmod(0o644)
            with closing(sqlite3.connect(legacy)) as db:
                db.execute("UPDATE cli_continuations SET active_cli_id='two'")
                db.commit()
            legacy.chmod(0o444)
            self.assertEqual(cont.get('old')['active_cli_id'], 'two')
            self.assertNotEqual(first, cont.continuations_revision())
            with closing(sqlite3.connect(legacy.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE name='host_domain_revs'").fetchall())
                self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall())

    def test_immutable_io_fallback(self):
        # Immutable can only see checkpointed data.
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        with patch.object(cont, '_pooled_readonly', side_effect=sqlite3.OperationalError('disk I/O error')):
            self.assertEqual(len(cont.all_continuations()), 8)
            self.assertEqual(len(cont.all_child_ids()), 11)

    def test_load_snapshot_force_refresh_and_defensive_copies(self):
        self.assertEqual(tuple(map(len, cont._load_snapshot())), (8, 11, 22))
        with patch.object(cont, '_readonly_rows', wraps=cont._readonly_rows) as read:
            cont._load_snapshot()
            self.assertEqual(read.call_count, 0)
            cont._cache['fp'] = None
            cont._load_snapshot()
            self.assertEqual(read.call_count, 2)
        snapshot = cont.all_continuations()
        snapshot['root-0']['cli_chain'].append({'cli_id': 'tamper'})
        self.assertEqual(cont.get('root-0')['cli_chain'], [])

    def test_domain_changes_during_load_return_once_without_stale_cache(self):
        original = cont._readonly_rows
        for loader, expected_reads in ((lambda: cont._load_domain('cont'), 1),
                                       (cont._load_snapshot, 2)):
            with self.subTest(expected_reads=expected_reads):
                cont._invalidate_cache()
                reads = []
                def racing(sql, params=()):
                    reads.append(sql)
                    self.assertLessEqual(len(reads), expected_reads, 'unbounded reload')
                    rows = original(sql, params)
                    if 'FROM cli_continuations' in sql:
                        self.external("UPDATE cli_continuations SET updated_at=updated_at+1 WHERE root_session_id='root-0'")
                    else:
                        self.external("UPDATE cli_child_map SET created_at=created_at+1 WHERE child_session_id='child-0'")
                    return rows
                with patch.object(cont, '_readonly_rows', side_effect=racing):
                    result = loader()
                self.assertEqual(len(result[0]), 8)
                self.assertEqual(result[0]['root-0']['active_cli_id'], 'native-0')
                self.assertEqual(len(reads), expected_reads)
                self.assertIsNone(cont._cache['cont_key'])
                self.assertEqual(cont._cache['by_root'], {})
                if expected_reads == 2:
                    self.assertEqual(tuple(map(len, result)), (8, 11, 22))
                    self.assertIsNone(cont._cache['child_key'])
                    self.assertEqual(cont._cache['child_to_root'], {})
                    self.assertIsNone(cont._cache['fp'])

    def test_snapshot_after_continuation_write_never_reloads_child_map(self):
        cont._load_snapshot()
        with patch.object(cont, '_readonly_rows', wraps=cont._readonly_rows) as read:
            cont.record_completed_cli_turn('root-0', 'codex', prompt='work')
            by_root, by_sid, by_native = cont._load_snapshot()
            self.assertTrue(by_root['root-0']['unsynced_cli_turns'])
            self.assertEqual(len(by_sid), 11)
            self.assertEqual(len(by_native), 22)
            self.assertEqual(read.call_count, 1)
            self.assertNotIn('FROM cli_child_map', str(read.call_args_list))

    def test_schema_upgrade_idempotent_preserves_cold_history(self):
        with hosts.write_database(ensure_schema=cont._ensure_schema) as db:
            cont._ensure_schema(db)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM cli_continuations').fetchone()[0], 2098)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name IN ('cli_continuations','cli_child_map')").fetchone()[0], 6)

    def test_write_invalidates_only_touched_domain(self):
        cont.all_child_ids()
        cont.all_continuations()
        with patch.object(cont, '_readonly_rows', wraps=cont._readonly_rows) as read:
            cont.record_completed_cli_turn('root-0', 'codex', prompt='work')
            self.assertEqual(len(cont.all_child_ids()), 11)
            self.assertIsNotNone(cont.peek_unsynced_for_app('root-0'))
            self.assertEqual(read.call_count, 1)
            self.assertIsNotNone(cont.consume_unsynced_for_app('root-0'))
            self.assertIsNone(cont.peek_unsynced_for_app('root-0'))
            self.assertEqual(len(cont.all_child_ids()), 11)
            self.assertEqual(read.call_count, 2)

    def test_busy_write_raises_within_budget_and_does_not_mutate(self):
        cont.all_continuations()
        with closing(sqlite3.connect(self.path, timeout=0)) as locker:
            locker.execute('BEGIN IMMEDIATE')
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                cont.advance_synced_app_count('root-0', 'codex', 9)
            self.assertLess(time.monotonic() - started, 1.7)
            locker.rollback()
        self.assertEqual(cont.get('root-0')['synced_app_count'], 0)


if __name__ == '__main__':
    unittest.main()
