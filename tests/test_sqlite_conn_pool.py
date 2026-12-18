"""Connection pool integration, cleanup, and SQLite lease isolation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts
from tatai.storage import UnsafeStoragePathError, UnsupportedSchemaVersionError, db, wal_keeper
from tatai.storage.conn_pool import acquire_connection, close_pooled_connections, pool_stats


class SQLiteConnectionPoolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hosts = self.root / 'session-hosts.sqlite3'
        self.enterContext(patch.object(session_hosts, 'DB', self.hosts))
        self.addCleanup(wal_keeper.close_wal_keeper, self.root)

    def borrow(self, path):
        return acquire_connection(path, open_fn=lambda: sqlite3.connect(
            path, isolation_level=None, check_same_thread=False,
        ))

    def test_same_thread_reuses_one_physical_open_for_each_normal_entry_point(self):
        with db.open_db(self.root), closing(session_hosts.database()):
            pass
        close_pooled_connections(self.root)

        for case, borrow in (
            ('board read', lambda: db.open_db(self.root, readonly=True, require_current_schema=True)),
            ('board write', lambda: db.open_db(self.root)),
            ('session hosts', lambda: closing(session_hosts.database())),
        ):
            with self.subTest(case=case), patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opened, \
                    patch.object(db, 'read_schema_version', wraps=db.read_schema_version) as checked:
                for _ in range(100):
                    with borrow() as conn:
                        self.assertEqual(conn.execute('SELECT 42').fetchone()[0], 42)
                self.assertEqual(opened.call_count, 1)
                self.assertEqual(checked.call_count, 0 if case == 'session hosts' else 1)

    def test_return_rolls_back_writes_and_closes_unfinished_read_cursors(self):
        with db.open_db(self.root) as writer:
            writer.execute("INSERT INTO runtime_kv VALUES('committed', '1', 1)")
            writer.execute("INSERT INTO runtime_kv VALUES('second', '1', 1)")
        with db.open_db(self.root, readonly=True) as reader:
            cursor = reader.execute('SELECT key FROM runtime_kv')
            self.assertIsNotNone(cursor.fetchone())
        with self.assertRaises(sqlite3.ProgrammingError):
            cursor.fetchone()

        with db.open_db(self.root) as writer:
            writer.execute('BEGIN IMMEDIATE')
            writer.execute("INSERT INTO runtime_kv VALUES('abandoned', '1', 1)")
        with db.open_db(self.root) as writer:
            self.assertFalse(writer.in_transaction)
            self.assertIsNone(writer.execute("SELECT 1 FROM runtime_kv WHERE key='abandoned'").fetchone())
            self.assertEqual(tuple(writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()), (0, 0, 0))

    def test_replaced_or_deleted_inode_does_not_reuse_the_old_handle(self):
        target = self.root / 'original.sqlite3'
        replacement = self.root / 'replacement.sqlite3'
        for path, number in ((target, 1), (replacement, 2)):
            with closing(sqlite3.connect(path, isolation_level=None)) as raw:
                raw.execute('CREATE TABLE items(value)')
                raw.execute('INSERT INTO items VALUES(?)', (number,))
        with closing(self.borrow(target)) as conn:
            cursor = conn.execute('SELECT value FROM items')
            raw = cursor.connection
            self.assertEqual(cursor.fetchone()[0], 1)
        replacement.replace(target)
        with closing(self.borrow(target)) as conn:
            self.assertEqual(conn.execute('SELECT value FROM items').fetchone()[0], 2)
        with self.assertRaises(sqlite3.ProgrammingError):
            raw.execute('SELECT 1')
        target.unlink()
        with closing(self.borrow(target)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='items'").fetchone())

    def test_board_inode_replacement_discards_old_wal_and_all_idle_modes(self):
        replacement = self.root / 'replacement'
        for directory, label in ((self.root, 'old'), (replacement, 'new')):
            with db.open_db(directory) as conn:
                conn.execute('INSERT INTO runtime_kv VALUES(?, ?, 1)', (label, '1'))
        wal_keeper.close_wal_keeper(replacement)
        with db.open_db(self.root, readonly=True) as reader:
            old_reader = reader.cursor().connection
        db.db_path(replacement).replace(db.db_path(self.root))

        with db.open_db(self.root) as writer:
            self.assertEqual([r[0] for r in writer.execute('SELECT key FROM runtime_kv')], ['new'])
        with self.assertRaises(sqlite3.ProgrammingError):
            old_reader.execute('SELECT 1')

    def test_wal_cleanup_closes_foreign_thread_idle_handles_and_retires_live_leases(self):
        ready, resume = threading.Event(), threading.Event()

        def worker():
            with db.open_db(self.root) as idle:
                idle_raw = idle.cursor().connection
            with db.open_db(self.root, readonly=True) as live:
                live_raw = live.cursor().connection
                ready.set()
                self.assertTrue(resume.wait(5))
                self.assertEqual(live.execute('SELECT 1').fetchone()[0], 1)
            for raw in (idle_raw, live_raw):
                with self.assertRaises(sqlite3.ProgrammingError):
                    raw.execute('SELECT 1')

        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(worker)
            try:
                self.assertTrue(ready.wait(5))
                wal_keeper.close_wal_keeper(self.root)
            finally:
                resume.set()
            task.result(timeout=5)

    def test_concurrent_threads_write_and_read_independent_leases(self):
        with db.open_db(self.root):
            pass
        start = threading.Barrier(4, timeout=5)

        def worker(worker_id):
            start.wait()
            for i in range(20):
                key = f'{worker_id}/{i}'
                with db.open_db(self.root) as writer, db.write_transaction(writer):
                    writer.execute('INSERT INTO runtime_kv VALUES(?, ?, 1)', (key, str(i)))
                with db.open_db(self.root, readonly=True) as reader:
                    self.assertEqual(reader.execute(
                        'SELECT value_json FROM runtime_kv WHERE key=?', (key,),
                    ).fetchone()[0], str(i))

        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(worker, range(4)))
        with db.open_db(self.root, readonly=True) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM runtime_kv').fetchone()[0], 80)

    def test_cleanup_retires_a_connection_still_being_opened(self):
        target = self.root / 'slow.sqlite3'
        opened, resume = threading.Event(), threading.Event()

        def opener():
            raw = sqlite3.connect(target, isolation_level=None, check_same_thread=False)
            opened.set()
            self.assertTrue(resume.wait(5))
            return raw

        def worker():
            with closing(acquire_connection(target, open_fn=opener)) as lease:
                raw = lease.cursor().connection
            with self.assertRaises(sqlite3.ProgrammingError):
                raw.execute('SELECT 1')

        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(worker)
            try:
                self.assertTrue(opened.wait(5))
                close_pooled_connections(target)
            finally:
                resume.set()
            task.result(timeout=5)

    def test_idle_lru_evicts_oldest_and_keeps_newest(self):
        current_idle = pool_stats()['idle']
        handles = []
        for i in range(7):
            with closing(self.borrow(self.root / f'db-{i}.sqlite3')) as conn:
                handles.append(conn.cursor().connection)
        self.assertLessEqual(pool_stats()['idle'] - current_idle, 6)
        with self.assertRaises(sqlite3.ProgrammingError):
            handles[0].execute('SELECT 1')
        with closing(self.borrow(self.root / 'db-6.sqlite3')) as conn:
            self.assertIs(conn.cursor().connection, handles[-1])

    def test_pool_preserves_file_and_schema_checks_after_a_successful_read(self):
        with db.open_db(self.root):
            pass
        with db.open_db(self.root, readonly=True):
            pass
        journal = self.root / (db.DB_FILENAME + '-journal')
        journal.symlink_to(db.db_path(self.root))
        with self.assertRaises(UnsafeStoragePathError):
            db.connect(self.root, readonly=True)
        journal.unlink()
        with closing(sqlite3.connect(db.db_path(self.root), isolation_level=None)) as external:
            external.execute("INSERT INTO schema_migrations VALUES(99, 'future', 1)")
        for readonly in (True, False):
            with self.assertRaises(UnsupportedSchemaVersionError):
                db.connect(self.root, readonly=readonly)

    def test_lease_cannot_leave_a_connection_read_write_for_the_next_reader(self):
        with db.open_db(self.root):
            pass
        with db.open_db(self.root, readonly=True) as conn:
            conn.execute('PRAGMA query_only=OFF')
        with db.open_db(self.root, readonly=True) as conn:
            self.assertEqual(conn.execute('PRAGMA query_only').fetchone()[0], 1)

    def test_thread_pool_del_is_safe_under_concurrent_eviction(self):
        import time
        from tatai.storage import conn_pool

        errors = []
        stop = threading.Event()
        db_file = self.root / 'concurrent-del.sqlite3'
        with closing(self.borrow(db_file)):
            pass

        def evictor():
            while not stop.is_set():
                try:
                    with conn_pool._LOCK:
                        evicted = conn_pool._evict_idle_locked(time.monotonic() + conn_pool.IDLE_TTL_SECONDS + 1.0)
                    conn_pool._close_entries(evicted)
                except Exception as exc:
                    errors.append(exc)

        evict_thread = threading.Thread(target=evictor)
        evict_thread.start()
        try:
            workers = []
            for _ in range(20):
                def run():
                    try:
                        with closing(self.borrow(db_file)) as conn:
                            conn.execute('SELECT 1').fetchone()
                    except Exception as exc:
                        errors.append(exc)
                t = threading.Thread(target=run)
                t.start()
                workers.append(t)
            for t in workers:
                t.join(timeout=5.0)
        finally:
            stop.set()
            evict_thread.join(timeout=5.0)
        self.assertEqual(errors, [])
