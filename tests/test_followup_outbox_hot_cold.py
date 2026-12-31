"""Real SQLite regressions for the outbox hot set and domain isolation."""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'scripts'))
import followup_outbox as outbox
import session_hosts
from tatai.storage.conn_pool import close_pooled_connections
from tatai.storage import wal_keeper

QUERY = 'SELECT * FROM board_outbox WHERE landed=0 ORDER BY session_id, created_at, request_id'


class OutboxHotColdTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.path = self.data / 'session-hosts.sqlite3'
        for attr, value in [('DB', self.path), ('DATA_DIR', self.data)]:
            p = patch.object(session_hosts, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(wal_keeper.close_wal_keeper, self.data)
        self.addCleanup(close_pooled_connections, self.path)
        session_hosts._bump_read_cache()
        outbox._bump_cache()
        outbox.upsert('live1', 's', 'codex', 'hello', state='queued', now=1)
        outbox.upsert('live2', 't', 'codex', 'world', now=2)

    def external(self, sql, args=()):
        with sqlite3.connect(self.path, timeout=0) as db:
            db.execute(sql, args)

    def test_partial_index_cold_history_and_idempotent_schema(self):
        with sqlite3.connect(self.path) as db:
            db.executemany('INSERT INTO board_outbox(request_id,session_id,provider,text,state,landed,created_at,updated_at) VALUES(?,?,?,?,?,1,0,0)',
                           [(f'old{i}', 'old', 'codex', '', 'delivered') for i in range(5500)])
            plan = ' '.join(row[3] for row in db.execute('EXPLAIN QUERY PLAN ' + QUERY)).upper()
            self.assertIn('USING INDEX IDX_BOARD_OUTBOX_UNLANDED', plan)
            self.assertNotIn('TEMP B-TREE', plan)
            # SQLite calls an ordered partial-index walk SCAN too; reject only a table scan.
            self.assertNotRegex(plan, r'SCAN BOARD_OUTBOX(?! USING INDEX IDX_BOARD_OUTBOX_UNLANDED)')
            self.assertEqual(db.execute('SELECT count(*) FROM board_outbox').fetchone()[0], 5502)
        with closing(outbox._writable_db()) as db:
            outbox._ensure_schema(db)
            outbox._ensure_schema(db, include_workflow=True)
        self.assertEqual(sum(v[0] for v in outbox.unlanded_stamps().values()), 2)

    def test_unrelated_external_wal_writes_do_not_reload(self):
        outbox.unlanded_stamps()
        with patch.object(outbox, '_readonly_rows', wraps=outbox._readonly_rows) as read:
            for i in range(30):
                self.external('INSERT INTO session_hosts VALUES(?,?,?,?,?)', (f's{i}', 'codex', f'n{i}', '', i))
                self.external('INSERT INTO trae_requests(request_id,session_id,prompt,digest,state,turn_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)', (f'r{i}', f's{i}', '', '', 'queued', None, i, i))
                self.assertTrue(outbox.has_unlanded('s'))
                self.assertEqual(len(outbox.list_unlanded('s')), 1)
                outbox.unlanded_stamps()
            self.assertEqual(read.call_count, 0)

    def test_unrelated_write_during_load_keeps_snapshot(self):
        real = outbox._readonly_rows
        def read(sql, params=()):
            rows = real(sql, params)
            if sql == QUERY:
                self.external('INSERT INTO session_hosts VALUES(?,?,?,?,?)', ('x', 'codex', 'x', '', 0))
            return rows
        with patch.object(outbox, '_readonly_rows', side_effect=read) as reader:
            outbox.unlanded_stamps()
            outbox.unlanded_stamps()
            self.assertEqual(reader.call_count, 1)
            self.assertIsNotNone(outbox._stamp_cache['fp'])

    def test_16_threads_single_flight(self):
        barrier = threading.Barrier(16)
        real = outbox._readonly_rows
        def load():
            barrier.wait(timeout=5)
            return outbox.list_unlanded('s')
        with patch.object(outbox, '_readonly_rows', wraps=real) as reader:
            with ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(lambda _: load(), range(16)))
            self.assertTrue(all(len(r) == 1 for r in results))
            self.assertEqual(reader.call_count, 1)

    def test_hot_read_does_not_wait_for_load_lock(self):
        outbox.unlanded_stamps()
        with outbox._snapshot_load_lock:
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertTrue(pool.submit(outbox.has_unlanded, 's').result(timeout=1))

    def test_external_outbox_updates_are_immediately_visible(self):
        outbox.unlanded_stamps()
        self.external("UPDATE board_outbox SET text='changed',updated_at=3 WHERE request_id='live1'")
        self.assertEqual(outbox.list_unlanded('s')[0]['text'], 'changed')
        self.external("UPDATE board_outbox SET landed=1 WHERE request_id='live1'")
        self.assertFalse(outbox.has_unlanded('s'))
        self.external("INSERT INTO board_outbox(request_id,session_id,provider,text,state,created_at,updated_at) VALUES('new','s','codex','new','queued',4,4)")
        self.assertEqual(outbox.list_unlanded('s')[0]['requestId'], 'new')

    def test_domain_probe_and_snapshot_share_physical_connection(self):
        close_pooled_connections(self.path)
        session_hosts._bump_read_cache()
        real = sqlite3.connect
        connections = []
        def connect(target, *a, **kw):
            db = real(target, *a, **kw)
            if str(target).endswith('?mode=ro'):
                connections.append(db)
            return db
        with patch.object(sqlite3, 'connect', side_effect=connect):
            session_hosts.domain_revisions(self.path)
            outbox.unlanded_stamps()
        self.assertEqual(len(connections), 1)

    def test_legacy_readonly_database_fallback_never_writes(self):
        with sqlite3.connect(self.path) as db:
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                db.execute(f'DROP TRIGGER "{name}"')
            db.execute('DROP TABLE host_domain_revs')
        close_pooled_connections(self.path)
        session_hosts._bump_read_cache()
        outbox._bump_cache()
        real = outbox._pooled_readonly
        def readonly(path):
            lease = real(path)
            def authorize(action, *args):
                self.assertNotIn(action, (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                                          sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_TRIGGER))
                return sqlite3.SQLITE_OK
            lease.set_authorizer(authorize)
            return lease
        with patch.object(outbox, '_pooled_readonly', side_effect=readonly), patch.object(outbox, '_writable_db', side_effect=AssertionError('read must not write')):
            self.assertTrue(outbox.has_unlanded('s'))
            self.external("UPDATE board_outbox SET landed=1 WHERE request_id='live1'")
            self.assertFalse(outbox.has_unlanded('s'))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE name='host_domain_revs'").fetchone()[0], 0)

    def test_busy_budget_and_terminal_paths_raise(self):
        outbox.unlanded_stamps()
        with closing(sqlite3.connect(self.path, timeout=0)) as locker:
            locker.execute('BEGIN IMMEDIATE')
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                with outbox._write_transaction(max_attempts=3, max_elapsed=0.04):
                    self.fail('locked transaction acquired')
            self.assertLess(time.monotonic() - started, 0.3)
            for operation in (
                lambda: outbox.update_state('live1', 's', state='failed'),
                lambda: outbox.reconcile('s', [{'role': 'user', 'request_id': 'live1', 'text': 'hello'}]),
            ):
                started = time.monotonic()
                with self.assertRaises(sqlite3.OperationalError):
                    operation()
                self.assertLess(time.monotonic() - started, 1.7)
            locker.rollback()
        self.assertTrue(outbox.update_state('live1', 's', state='failed'))

    def test_relevant_write_during_load_is_not_pinned(self):
        real = outbox._readonly_rows
        def read(sql, params=()):
            rows = real(sql, params)
            if sql == QUERY:
                self.external("UPDATE board_outbox SET text='fresh' WHERE request_id='live1'")
            return rows
        with patch.object(outbox, '_readonly_rows', side_effect=read):
            outbox.unlanded_stamps()
        self.assertIsNone(outbox._stamp_cache['fp'])
        self.assertEqual(outbox.list_unlanded('s')[0]['text'], 'fresh')

    def test_transaction_rolls_back_body_and_preserves_workflow_atomicity(self):
        with self.assertRaisesRegex(ValueError, 'abort'):
            with outbox._write_transaction() as db:
                db.execute("UPDATE board_outbox SET landed=1 WHERE request_id='live1'")
                raise ValueError('abort')
        self.assertTrue(outbox.has_unlanded('s'))
        result = outbox.upsert('workflow_1', 's', 'codex', 'raw',
                               workflow={'display_text': 'display', 'read_only': True})
        self.assertEqual(result['text'], 'display')
        self.assertEqual(outbox.list_unlanded('s')[-1]['text'], 'display')

    def test_open_busy_retries_and_non_busy_error_is_not_retried(self):
        real = outbox._writable_db
        attempts = []
        def opening(**kwargs):
            attempts.append(1)
            if len(attempts) < 3:
                raise sqlite3.OperationalError('database is locked')
            return real(**kwargs)
        with patch.object(outbox, '_writable_db', side_effect=opening):
            with outbox._write_transaction(max_elapsed=0.5):
                pass
        self.assertEqual(len(attempts), 3)
        with patch.object(outbox, '_writable_db', side_effect=sqlite3.OperationalError('other error')) as opener:
            with self.assertRaisesRegex(sqlite3.OperationalError, 'other error'):
                with outbox._write_transaction():
                    pass
            self.assertEqual(opener.call_count, 1)


if __name__ == '__main__':
    unittest.main()
