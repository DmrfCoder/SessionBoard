"""Hot/cold host reads, cross-process revisions and bounded lock retries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'scripts'))
import session_hosts as hosts
from tatai.storage import conn_pool, wal_keeper


class HostCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.db = self.data / 'session-hosts.sqlite3'
        for name, value in [('DB', self.db), ('DATA_DIR', self.data)]:
            p = patch.object(hosts, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(conn_pool.close_pooled_connections, self.db)
        self.addCleanup(wal_keeper.close_wal_keeper, self.db)
        hosts._bump_read_cache()
        with closing(hosts.database()) as db:
            db.execute('CREATE TABLE IF NOT EXISTS board_outbox(id INTEGER PRIMARY KEY, body TEXT)')
            hosts.install_domain_triggers(db, 'board_outbox', hosts.DOMAIN_BOARD_OUTBOX)

    @contextmanager
    def trace(self):
        # Trace leases, not just connect(): warmed pool connections must count too.
        sql = []
        original = hosts._read_connection
        def read(*args, **kwargs):
            db = original(*args, **kwargs)
            db.set_trace_callback(sql.append)
            return db
        with patch.object(hosts, '_read_connection', side_effect=read):
            yield sql

    def seed_cold(self, count=5100):
        rows = [(f'00000000-0000-4000-8000-{i:012d}', 'codex',
                 f'00000000-0000-4000-8000-{i:012d}', None, float(i)) for i in range(count)]
        with closing(sqlite3.connect(self.db)) as db:
            db.executemany('INSERT INTO session_hosts VALUES(?,?,?,?,?)', rows)
            db.commit()
        return [row[0] for row in rows]

    @staticmethod
    def owner_selects(sql):
        return [s for s in sql if s.startswith('SELECT session_id, provider, native_session_id')]

    def test_legacy_timeout_and_bounded_fast_write_lease(self):
        with closing(hosts.database()) as db:
            self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0], 3000)
        with hosts.write_database() as db:
            self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0], 0)
        with closing(sqlite3.connect(self.db)) as locker:
            locker.execute('BEGIN IMMEDIATE')
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                with hosts.write_database(max_attempts=3, max_elapsed=0.04):
                    self.fail('write body ran without a transaction')
            self.assertLess(time.monotonic() - started, 0.3)
            locker.rollback()
        with closing(hosts.database()) as db:
            self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0], 3000)

    def test_write_database_schema_callback_and_rollback(self):
        def schema(db):
            db.execute('CREATE TABLE IF NOT EXISTS helper_test(x INTEGER)')
        with self.assertRaises(ValueError):
            with hosts.write_database(ensure_schema=schema) as db:
                db.execute('INSERT INTO helper_test VALUES(1)')
                raise ValueError('rollback')
        with hosts.write_database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM helper_test').fetchone()[0], 0)

    def test_domain_cantopen_falls_back_to_query_only_rw(self):
        original = hosts._read_connection
        modes = []
        def read(path, *, mode='ro'):
            modes.append(mode)
            if mode == 'domain-ro':
                raise sqlite3.OperationalError('unable to open database file')
            db = original(path, mode=mode)
            self.assertEqual(db.execute('PRAGMA query_only').fetchone()[0], 1)
            return db
        hosts.note_local_domain_write('hosts')
        with patch.object(hosts, '_read_connection', side_effect=read):
            self.assertIn('hosts', hosts.domain_revisions()[2])
        self.assertEqual(modes, ['domain-ro', 'domain-rw'])

    def test_domain_immutable_and_controlled_io_fallback(self):
        original = hosts._read_connection
        modes = []
        def read(path, *, mode='ro'):
            modes.append(mode)
            if mode != 'immutable':
                raise sqlite3.OperationalError('attempt to write a readonly database')
            return original(path, mode=mode)
        hosts.note_local_domain_write('hosts')
        with patch.object(hosts, '_read_connection', side_effect=read):
            self.assertEqual(hosts.domain_revisions()[2], frozenset())
        self.assertEqual(modes, ['domain-ro', 'domain-rw', 'immutable'])
        hosts.note_local_domain_write('hosts')
        with patch.object(hosts, '_read_connection', side_effect=sqlite3.OperationalError('unable to open database file')):
            self.assertEqual(hosts.domain_revisions()[2], frozenset())

    def test_hot_reads_do_not_wait_for_load_or_writer_locks(self):
        sid = hosts.register('trae', 'a' * 24)
        hosts.owner(sid)
        hosts.owner('missing')
        hosts.observed_sessions()
        hosts.observed_sessions(False, provider='trae')
        hosts.pending_native()
        with patch('trae_native_transport.rpc', return_value={'ready': True}):
            hosts.status()
            hosts.domain_revisions()
            locks = [hosts._owner_load_lock, hosts._observed_load_lock,
                     hosts._pending_native_load_lock, hosts._status_load_lock,
                     hosts._domain_load_lock]
            for lock in locks:
                lock.acquire()
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    def read():
                        self.assertEqual(hosts.owner(sid)['provider'], 'trae')
                        self.assertEqual(hosts.owner('missing')['provider'], 'codex')
                        self.assertEqual(len(hosts.observed_sessions()), 1)
                        self.assertEqual(hosts.pending_native(), [])
                        self.assertEqual(hosts.status()['sessions'], 1)
                        self.assertIn('hosts', hosts.domain_revisions()[2])
                    future = pool.submit(read)
                    try:
                        future.result(timeout=1)
                    finally:
                        for lock in locks:
                            lock.release()
                        locks = []
            finally:
                for lock in locks:
                    lock.release()

    def test_5100_cold_rows_point_lookup_and_idempotent_register(self):
        ids = self.seed_cold()
        with self.trace() as sql:
            self.assertEqual(hosts.owner(ids[4999])['provider'], 'codex')
            for _ in range(30):
                self.assertEqual(hosts.register('codex', ids[4999]), ids[4999])
                self.assertEqual(hosts.owner(ids[4999])['provider'], 'codex')
        queries = self.owner_selects(sql)
        self.assertEqual(len(queries), 1)
        self.assertIn('WHERE session_id=', queries[0])
        self.assertEqual(len(hosts._owner_lru), 1)
        with closing(hosts._read_connection(self.db)) as db:
            plan = ' '.join(r[3] for r in db.execute('EXPLAIN QUERY PLAN SELECT * FROM session_hosts WHERE session_id=?', (ids[0],)))
        self.assertIn('INDEX', plan.upper())

    def test_lru_has_hard_limit_and_negative_entries(self):
        ids = self.seed_cold()
        for sid in ids[:hosts.OWNER_CACHE_MAX + 2]:
            hosts.owner(sid)
        self.assertEqual(len(hosts._owner_lru), hosts.OWNER_CACHE_MAX)
        self.assertNotIn(ids[0], hosts._owner_lru)
        with self.trace() as sql:
            for _ in range(40):
                self.assertEqual(hosts.owner('missing')['provider'], 'codex')
        self.assertEqual(len(self.owner_selects(sql)), 1)
        self.assertEqual(len(hosts._owner_lru), hosts.OWNER_CACHE_MAX)
        cached = hosts.owner(ids[1000])
        cached['provider'] = 'poisoned'
        self.assertEqual(hosts.owner(ids[1000])['provider'], 'codex')

    def test_unrelated_external_wal_and_internal_requests_preserve_hot_lru(self):
        sid = hosts.register('trae', 'a' * 24)
        hosts.owner(sid)
        hosts.owner('missing')
        initial = list(hosts._owner_lru)
        with self.trace() as sql:
            for i in range(25):
                with closing(sqlite3.connect(self.db)) as ext:
                    ext.execute('INSERT INTO board_outbox(body) VALUES(?)', (str(i),))
                    ext.execute("INSERT INTO trae_requests(request_id,session_id,prompt,digest,state,created_at,updated_at) "
                                "VALUES(?,?,?,'d','completed',1,1)", ('external_' + str(i), sid, 'p'))
                    ext.commit()
                self.assertEqual(hosts.owner(sid)['provider'], 'trae')
                self.assertEqual(hosts.owner('missing')['provider'], 'codex')
            for i in range(5):
                hosts.enqueue(sid, 'internal_' + str(i), 'p')
                self.assertEqual(hosts.owner(sid)['provider'], 'trae')
            self.assertEqual(list(hosts._owner_lru), ['missing', sid])
        self.assertEqual(set(initial), set(hosts._owner_lru))
        self.assertEqual(self.owner_selects(sql), [])
        # A changed file fingerprint has one tiny domain probe, never a hosts scan.
        self.assertTrue(any('SELECT domain,rev' in s for s in sql))

    def test_external_hosts_insert_update_delete_and_negative_cache_visibility(self):
        sid = '00000000-0000-4000-8000-000000009999'
        self.assertEqual(hosts.owner(sid)['provider'], 'codex')
        before = hosts.domain_revision(hosts.DOMAIN_HOSTS)[1]
        with closing(sqlite3.connect(self.db)) as ext:
            ext.execute('INSERT INTO session_hosts VALUES(?,?,?,?,?)', (sid, 'claude', 'native', '/one', 1))
            ext.commit()
        self.assertEqual(hosts.domain_revision(hosts.DOMAIN_HOSTS)[1], before + 1)
        self.assertEqual(hosts.owner(sid)['provider'], 'claude')
        with closing(sqlite3.connect(self.db)) as ext:
            ext.execute('UPDATE session_hosts SET cwd=? WHERE session_id=?', ('/two', sid))
            ext.commit()
        self.assertEqual(hosts.owner(sid)['cwd'], '/two')
        with closing(sqlite3.connect(self.db)) as ext:
            ext.execute('DELETE FROM session_hosts WHERE session_id=?', (sid,))
            ext.commit()
        self.assertEqual(hosts.owner(sid)['provider'], 'codex')

    def test_local_write_through_preserves_other_hot_entries(self):
        one = hosts.register('trae', 'a' * 24, '/one')
        two = hosts.register('trae', 'b' * 24, '/two')
        hosts.owner(one)
        hosts.register('trae', 'b' * 24, '/new')
        with self.trace() as sql:
            self.assertEqual(hosts.owner(one)['cwd'], '/one')
            self.assertEqual(hosts.owner(two)['cwd'], '/new')
        self.assertEqual(self.owner_selects(sql), [])

    def test_revision_gap_discards_old_hot_entries(self):
        one = hosts.register('trae', 'a' * 24, '/one')
        two = hosts.register('trae', 'b' * 24, '/two')
        original = hosts._write_database
        @contextmanager
        def write():
            with closing(sqlite3.connect(self.db)) as ext:
                ext.execute('UPDATE session_hosts SET cwd=? WHERE session_id=?', ('/external', one))
                ext.commit()
            with original() as db:
                yield db
        with patch.object(hosts, '_write_database', write):
            hosts.register('trae', 'b' * 24, '/local')
        self.assertNotIn(one, hosts._owner_lru)
        self.assertEqual(hosts.owner(one)['cwd'], '/external')
        self.assertEqual(hosts.owner(two)['cwd'], '/local')

    def test_filtered_observed_uses_index_and_reuses_snapshot_across_unrelated_writes(self):
        self.seed_cold()
        sid = hosts.register('trae', 'a' * 24)
        with closing(hosts._read_connection(self.db)) as db:
            plan = ' '.join(r[3] for r in db.execute('EXPLAIN QUERY PLAN SELECT * FROM session_hosts h WHERE h.provider=?', ('trae',)))
        self.assertIn('INDEX', plan.upper())
        original = hosts._read_connection
        class ReadProxy:
            def __init__(self, db):
                self.db = db
            def execute(self, sql, *args):
                cursor = self.db.execute(sql, *args)
                if 'FROM session_hosts h' in sql:
                    with closing(sqlite3.connect(self_outer.db)) as ext:
                        ext.execute("INSERT INTO board_outbox(body) VALUES('during read')")
                        ext.commit()
                return cursor
            def __getattr__(self, name):
                return getattr(self.db, name)
        self_outer = self
        with patch.object(hosts, '_read_connection', side_effect=lambda *a, **k: ReadProxy(original(*a, **k))):
            self.assertEqual([r['session_id'] for r in hosts.observed_sessions(False, provider='trae')], [sid])
        with self.trace() as sql:
            self.assertEqual(len(hosts.observed_sessions(False, provider='trae')), 1)
            self.assertEqual(len(hosts.observed_sessions(True, provider='trae')), 1)
            self.assertEqual(len(hosts.observed_sessions(False)), 5101)
        filtered = [s for s in sql if 'FROM session_hosts h' in s and "WHERE h.provider='trae'" in s]
        self.assertEqual(len(filtered), 1)  # only the separate include_prompt slot
        self.assertIn('t.prompt', filtered[0])

    def test_pending_native_single_flight_and_domain_dependencies(self):
        sid = hosts.register('trae', 'a' * 24)
        hosts.enqueue(sid, 'request_123', 'p')
        hosts.pending_native()
        with self.trace() as sql:
            for i in range(5):
                with closing(sqlite3.connect(self.db)) as ext:
                    ext.execute('INSERT INTO board_outbox(body) VALUES(?)', (str(i),))
                    ext.commit()
                self.assertEqual(len(hosts.pending_native()), 1)
        self.assertFalse(any('SELECT r.* FROM trae_requests' in s for s in sql))
        hosts.native_outcome('request_123', 'waking')
        self.assertEqual(hosts.pending_native()[0]['state'], 'waking')
        hosts.close_open_turns(sid)
        self.assertTrue(hosts.pending_native())

    def test_status_steady_poll_performs_zero_sql(self):
        sid = hosts.register('trae', 'a' * 24, '/isolated')
        hosts.enqueue(sid, 'request_123', 'p')
        with patch('trae_native_transport.rpc', return_value={'ready': True}):
            self.assertEqual(hosts.status()['queued'], 1)
            with patch.object(hosts, '_read_connection', side_effect=AssertionError('idle SQL')):
                for _ in range(30):
                    self.assertEqual(hosts.status()['sessions'], 1)
            with closing(sqlite3.connect(self.db)) as ext:
                ext.execute("UPDATE trae_requests SET state='completed'")
                ext.commit()
            self.assertEqual(hosts.status()['queued'], 0)

    def test_domain_probes_single_flight_and_schema_ready_cache(self):
        hosts.domain_revisions()
        with closing(sqlite3.connect(self.db)) as ext:
            ext.execute("INSERT INTO board_outbox(body) VALUES('change')")
            ext.commit()
        with self.trace() as sql:
            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(lambda _: hosts.domain_revisions(), range(36)))
        self.assertTrue(all(hosts.DOMAIN_HOSTS in r[2] for r in results))
        self.assertEqual(sum('SELECT domain,rev FROM host_domain_revs' in s for s in sql), 1)
        self.assertEqual(sum("SELECT tbl_name,sql FROM sqlite_master" in s for s in sql), 0)
        with patch.object(hosts, '_read_connection', side_effect=AssertionError('stable fp opened SQL')):
            hosts.domain_revisions()
        # Caller mutation cannot poison the shared revisions cache.
        results[0][1]['hosts'] = -100
        self.assertGreaterEqual(hosts.domain_revision('hosts')[1], 0)

    def test_changed_fingerprint_during_domain_probe_not_pinned_to_new_fp(self):
        original = hosts._file_fp
        before = original(self.db)
        after = (before[0], ((before[1][0][0], before[1][0][1], 12345, 999), before[1][1]))
        hosts.note_local_domain_write('hosts')
        with patch.object(hosts, '_file_fp', side_effect=[before, before, after]):
            fp, revs, ready = hosts.domain_revisions()
        self.assertEqual(fp, before)
        self.assertIn('hosts', revs)
        self.assertIn('hosts', ready)
        self.assertIsNone(hosts._domain_rev_cache['fp'])

    def test_trigger_installation_idempotent_and_transactional(self):
        before = hosts.domain_revision('hosts')[1]
        with closing(hosts.database()) as db:
            hosts.install_domain_triggers(db, 'session_hosts', 'hosts')
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT INTO session_hosts VALUES('rolledback','codex','rolledback',NULL,1)")
            db.rollback()
        self.assertEqual(hosts.domain_revision('hosts')[1], before)
        with closing(hosts._read_connection(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='session_hosts'").fetchone()[0], 3)

    def test_legacy_readonly_without_domains_does_not_write_and_tracks_external_updates(self):
        legacy = self.data / 'legacy.sqlite3'
        with closing(sqlite3.connect(legacy)) as db:
            db.execute('CREATE TABLE session_hosts(session_id TEXT PRIMARY KEY,provider TEXT,native_session_id TEXT,cwd TEXT,updated_at REAL)')
            db.execute('CREATE TABLE trae_turns(session_id TEXT PRIMARY KEY,turn_id TEXT,open INTEGER,prompt TEXT,updated_at REAL)')
            db.execute("INSERT INTO session_hosts VALUES('legacy','trae','a',NULL,1)")
            db.commit()
        legacy.chmod(0o400)
        with patch.object(hosts, 'DB', legacy):
            with patch.object(hosts, 'database', side_effect=AssertionError('read path initialized schema')):
                self.assertEqual(hosts.domain_revisions()[2], frozenset())
                self.assertEqual(hosts.owner('legacy')['provider'], 'trae')
                self.assertEqual(hosts.owner('missing')['provider'], 'codex')
                self.assertEqual(len(hosts.observed_sessions(provider='trae')), 1)
            legacy.chmod(0o600)
            with closing(sqlite3.connect(legacy)) as ext:
                ext.execute("UPDATE session_hosts SET cwd='/external' WHERE session_id='legacy'")
                ext.commit()
            legacy.chmod(0o400)
            self.assertEqual(hosts.owner('legacy')['cwd'], '/external')
        conn_pool.close_pooled_connections(legacy)
        wal_keeper.close_wal_keeper(legacy)

    def test_legacy_schema_marker_cannot_skip_domain_installation(self):
        # Old processes may have marked the previous namespace ready.
        with closing(hosts.database()) as db:
            db.execute('DROP TRIGGER host_dom_session_hosts_insert')
            wal_keeper.mark_schema_initialized('session_hosts', self.db, conn=db)
        with closing(hosts.database()) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='host_dom_session_hosts_insert'").fetchone())
        self.assertIn('hosts', hosts.domain_revisions()[2])

    def test_selective_cache_bump_keeps_owner_and_unrelated_snapshots(self):
        sid = hosts.register('trae', 'a' * 24)
        hosts.owner(sid)
        hosts.observed_sessions()
        hosts.pending_native()
        before = hosts._owner_cache['fp']
        hosts._bump_read_cache({hosts.DOMAIN_TRAE_REQUESTS})
        self.assertEqual(hosts._owner_cache['fp'], before)
        self.assertIn(sid, hosts._owner_lru)
        self.assertIsNotNone(hosts._observed_cache[(None, True)]['fp'])
        self.assertIsNone(hosts._pending_native_cache['fp'])
        hosts._bump_read_cache()
        self.assertEqual(len(hosts._owner_lru), 0)

    def test_non_mutating_hook_does_not_drop_observed_or_pending_cache(self):
        native = 'a' * 24
        hosts.register('trae', native)
        hosts.observed_sessions()
        hosts.pending_native()
        observed_key = hosts._observed_cache[(None, True)]['fp']
        pending_key = hosts._pending_native_cache['fp']
        hosts.normalize_trae({'hook_event_name': 'PreToolUse', 'session_id': native})
        self.assertEqual(hosts._observed_cache[(None, True)]['fp'], observed_key)
        self.assertEqual(hosts._pending_native_cache['fp'], pending_key)

    def test_partial_trigger_set_falls_back_to_fingerprint(self):
        sid = hosts.register('trae', 'a' * 24, '/old')
        with closing(sqlite3.connect(self.db)) as ext:
            ext.execute('DROP TRIGGER host_dom_session_hosts_update')
            ext.commit()
        self.assertNotIn('hosts', hosts.domain_revisions()[2])
        self.assertEqual(hosts.owner(sid)['cwd'], '/old')
        with closing(sqlite3.connect(self.db)) as ext:
            ext.execute('UPDATE session_hosts SET cwd=? WHERE session_id=?', ('/new', sid))
            ext.commit()
        self.assertEqual(hosts.owner(sid)['cwd'], '/new')

    def test_concurrent_cold_owner_and_snapshot_reads_are_single_flight(self):
        ids = self.seed_cold()
        def read(_):
            self.assertEqual(hosts.owner(ids[100])['provider'], 'codex')
            self.assertEqual(hosts.observed_sessions(provider='trae'), [])
            self.assertEqual(hosts.pending_native(), [])
        with self.trace() as sql:
            with ThreadPoolExecutor(max_workers=10) as pool:
                list(pool.map(read, range(30)))
        self.assertEqual(len(self.owner_selects(sql)), 1)
        self.assertEqual(sum('FROM session_hosts h' in s for s in sql), 1)
        self.assertEqual(sum('SELECT r.* FROM trae_requests r' in s for s in sql), 1)

    def test_busy_transaction_acquisition_is_bounded_and_recovers(self):
        # Use a separate thread to release a real SQLite writer lock.
        entered = threading.Event()
        release = threading.Event()
        def locker():
            with closing(sqlite3.connect(self.db)) as db:
                db.execute('BEGIN IMMEDIATE')
                entered.set()
                release.wait(2)
                db.rollback()
                db.commit()
        thread = threading.Thread(target=locker)
        thread.start()
        self.assertTrue(entered.wait(2))
        timer = threading.Timer(0.025, release.set)
        timer.start()
        try:
            sid = hosts.register('trae', 'c' * 24)
            self.assertEqual(hosts.owner(sid)['provider'], 'trae')
        finally:
            release.set()
            thread.join(2)
            timer.cancel()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('BEGIN IMMEDIATE')
            with self.assertRaises(sqlite3.OperationalError):
                hosts.register('trae', 'd' * 24)
            db.rollback()
            db.commit()
        self.assertEqual(hosts.owner(hosts.canonical('trae', 'd' * 24))['provider'], 'codex')


class BusyBackoffTests(unittest.TestCase):
    def test_transient_busy_recovers(self):
        calls = []
        def fn():
            calls.append(1)
            if len(calls) < 3:
                raise sqlite3.OperationalError('database is locked')
            return 'success'
        with patch.object(hosts.time, 'sleep') as sleep:
            self.assertEqual(hosts.run_with_busy_backoff(fn), 'success')
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleep.call_count, 2)

    def test_attempt_budget_raises_original_error(self):
        error = sqlite3.OperationalError('database table is locked: x')
        with patch.object(hosts.time, 'sleep') as sleep:
            fn = Mock(side_effect=error)
            with self.assertRaises(sqlite3.OperationalError) as raised:
                hosts.run_with_busy_backoff(fn, max_attempts=3)
        self.assertIs(raised.exception, error)
        self.assertEqual(fn.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_elapsed_budget_exits_without_another_attempt(self):
        error = sqlite3.OperationalError('database is locked')
        fn = Mock(side_effect=error)
        with patch.object(hosts.time, 'monotonic', side_effect=[0, 0.02]):
            with self.assertRaises(sqlite3.OperationalError) as raised:
                hosts.run_with_busy_backoff(fn, max_elapsed=0.01)
        self.assertIs(raised.exception, error)
        self.assertEqual(fn.call_count, 1)

    def test_delay_cannot_exceed_remaining_budget(self):
        error = sqlite3.OperationalError('SQLITE_LOCKED')
        fn = Mock(side_effect=error)
        with patch.object(hosts.random, 'uniform', return_value=1), patch.object(hosts.time, 'sleep') as sleep:
            with self.assertRaises(sqlite3.OperationalError):
                hosts.run_with_busy_backoff(fn, max_elapsed=0.001, base_delay=0.1)
        sleep.assert_not_called()
        self.assertEqual(fn.call_count, 1)

    def test_non_busy_errors_never_retry(self):
        for message in ('no such table: x', 'disk I/O error', 'database is readonly', 'syntax error'):
            fn = Mock(side_effect=sqlite3.OperationalError(message))
            with self.assertRaises(sqlite3.OperationalError):
                hosts.run_with_busy_backoff(fn)
            self.assertEqual(fn.call_count, 1)

    def test_extended_busy_code_is_retryable(self):
        error = sqlite3.OperationalError('snapshot contention')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY | (2 << 8)
        fn = Mock(side_effect=[error, 'recovered'])
        with patch.object(hosts.time, 'sleep'):
            self.assertEqual(hosts.run_with_busy_backoff(fn), 'recovered')


if __name__ == '__main__':
    unittest.main()
