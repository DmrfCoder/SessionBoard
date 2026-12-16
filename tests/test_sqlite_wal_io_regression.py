"""Regression tests preventing SQLite WAL `-shm` thrashing, uncached hot reads, and idle disk writes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'scripts'))

import cli_continuations
import followup_outbox
import session_hosts
from tatai import paths, storage
from tatai.core import board as core_board
from tatai.core import events as core_events
from tatai.core import teams, worktree_integrator
from tatai.hosts.codex import watch as codex_watch
from tatai.storage import wal_keeper
from tatai.storage.schema import MIGRATIONS
from tatai.storage.stores import get_worktree_store
from tatai.web import app as web_app
from tatai.web import handler as web_handler


class SqliteWalIoRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.addCleanup(wal_keeper.close_wal_keeper, self.data)
        self.hosts_db = self.data / 'session-hosts.sqlite3'
        for target, attr, val in [
            (paths, 'DATA_DIR', self.data),
            (paths, 'SESSIONS_DIR', self.data / 'sessions'),
            (paths, 'GLOBAL_STATE', self.data / 'global-state.json'),
            (paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            (paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            (paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            (paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.hosts_db),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        (self.data / 'sessions').mkdir(parents=True, exist_ok=True)
        cli_continuations._invalidate_cache()
        followup_outbox._bump_cache()
        session_hosts._bump_read_cache()
        teams._invalidate_cache()

    def test_wal_keeper_prevents_shm_churn_and_allows_passive_checkpoint(self):
        with storage.open_db(self.data, readonly=False) as conn, storage.write_transaction(conn):
            conn.execute(
                "INSERT INTO runtime_kv(key, value_json, updated_at) VALUES('k1', '\"v1\"', 1.0)"
            )
        db_file = storage.db_path(self.data)
        shm_file = Path(str(db_file) + '-shm')
        self.assertTrue(shm_file.is_file(), 'WAL keeper must hold -shm mapped across closed queries')
        self.assertEqual(stat.S_IMODE(db_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(shm_file.stat().st_mode), 0o600)

        shm_before = (shm_file.stat().st_ino, shm_file.stat().st_mtime_ns)
        db_before = db_file.stat().st_mtime_ns
        time.sleep(0.02)

        for _ in range(40):
            self.assertEqual(storage.get_kv(self.data, 'k1'), 'v1')

        shm_after = (shm_file.stat().st_ino, shm_file.stat().st_mtime_ns)
        self.assertEqual(shm_before, shm_after, 'Repeated reads must not unlink/recreate/rewrite -shm')
        self.assertEqual(db_before, db_file.stat().st_mtime_ns)

        # Idle keeper must not block PASSIVE WAL checkpointing.
        with storage.open_db(self.data, readonly=False) as conn:
            with storage.write_transaction(conn):
                for i in range(60):
                    conn.execute(
                        'INSERT OR REPLACE INTO runtime_kv(key, value_json, updated_at) VALUES(?,?,?)',
                        (f'bulk_{i}', f'"{("x" * 1000)}"', float(i)),
                    )
            busy, log_frames, checkpointed = conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            self.assertEqual(busy, 0)
            self.assertEqual(log_frames, checkpointed)

        wal_keeper.close_wal_keeper(self.data)
        self.assertNotIn(str(db_file.resolve()), wal_keeper.active_keeper_paths())

    def test_wal_keeper_refuses_symlinks(self):
        decoy = self.data / 'decoy.sqlite3'
        with closing(sqlite3.connect(str(decoy))) as c:
            c.execute('PRAGMA journal_mode=WAL')
            c.execute('CREATE TABLE x(id INT)')
            c.commit()
        sym = self.data / 'sym.sqlite3'
        sym.symlink_to(decoy)
        self.assertFalse(wal_keeper.ensure_wal_keeper(sym))

    def test_wal_truncate_skips_small_wal_handles_busy_and_throttles_retries(self):
        with storage.open_db(self.data):
            pass
        target = storage.db_path(self.data)
        wal = Path(str(target) + '-wal')
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('small WAL opened')):
            self.assertFalse(wal_keeper.maybe_truncate_wal(target))

        with closing(sqlite3.connect(str(target), isolation_level=None)) as writer:
            writer.execute("INSERT INTO runtime_kv VALUES('bulk', zeroblob(7 * 1024 * 1024), 1)")
            self.assertGreater(wal.stat().st_size, 6 * 1024 * 1024)
            writer.execute('BEGIN IMMEDIATE')
            self.assertFalse(wal_keeper.maybe_truncate_wal(target))
            writer.execute('ROLLBACK')

        with patch.object(sqlite3, 'connect', side_effect=AssertionError('throttled WAL opened')):
            self.assertFalse(wal_keeper.maybe_truncate_wal(target))
        self.assertTrue(wal_keeper.maybe_truncate_wal(target, min_interval=0))
        self.assertEqual(wal.stat().st_size, 0)

    def test_wal_truncate_refuses_cyclic_symlink_before_opening_sqlite(self):
        target = self.data / 'cyclic.sqlite3'
        target.symlink_to(target.name)
        target.with_name(target.name + '-wal').write_bytes(b'wal')
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('symlinked database opened')):
            self.assertFalse(wal_keeper.maybe_truncate_wal(target, max_wal_bytes=0))

    def test_steady_writer_bypasses_directory_lock_and_cold_wal_skips_mode_change(self):
        with storage.open_db(self.data) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_size_limit').fetchone()[0], 4 * 1024 * 1024)
        target = storage.db_path(self.data)
        self.assertTrue(wal_keeper.is_wal_header(target))
        self.assertTrue(wal_keeper.is_schema_initialized('board_state', target))
        sql = []
        real_connect = sqlite3.connect

        def trace_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(sql.append)
            return conn

        with patch.object(sqlite3, 'connect', side_effect=trace_connect):
            with patch.object(storage.db, '_dir_lock', side_effect=AssertionError('steady writer took lock')):
                with storage.open_db(self.data) as conn:
                    self.assertEqual(conn.execute('PRAGMA journal_size_limit').fetchone()[0], 4 * 1024 * 1024)
            # Clearing the keeper and schema markers simulates a freshly started writer.
            wal_keeper.close_wal_keeper(target)
            self.assertFalse(wal_keeper.is_schema_initialized('board_state', target))
            with storage.open_db(self.data) as conn:
                self.assertEqual(conn.execute('PRAGMA journal_size_limit').fetchone()[0], 4 * 1024 * 1024)
        self.assertFalse(any('JOURNAL_MODE' in statement.upper() for statement in sql), sql)

    def test_worktree_snapshot_reads_all_rows_on_one_connection_and_one_schema_check(self):
        store = get_worktree_store(self.data)
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('missing database opened')):
            self.assertEqual(store.read_snapshot(), {
                'worktrees': [], 'repo_integrators': [], 'integration_jobs': [], 'repo_leases': [],
                'waiters': [], 'settings': store.get_settings(),
            })
        with patch.object(time, 'time', return_value=100):
            row = store.create_worktree(
                'session', repo_root='/repo', worktree_path='/worktree', branch_name='isolated', base_ref='main',
                base_commit='head', host='codex', managed_by_tower=True, status='active', meta={'key': 'value'},
            )
            integrator = store.upsert_repo_integrator('/repo', 'integrator', title='Integrator')
            job = store.create_integration_job(
                'job', repo_root='/repo', worktree_session_id='session', bound_session_id='integrator',
                turn_key='turn', branch_name='isolated', target_branch='main', deploy_requested=True,
            )
            store.acquire_repo_lease('/expired', holder_kind='merge', holder_id='expired', lease_ttl=1)
            active = store.acquire_repo_lease('/repo', holder_kind='merge', holder_id='active', lease_ttl=10)

        with patch.object(time, 'time', return_value=101), \
                patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect, \
                patch.object(storage.db, 'read_schema_version', wraps=storage.db.read_schema_version) as version:
            snapshot = store.read_snapshot()
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(version.call_count, 1)
        self.assertEqual(snapshot, {
            'worktrees': [row], 'repo_integrators': [integrator], 'integration_jobs': [job], 'repo_leases': [active],
            'waiters': [], 'settings': store.get_settings(),
        })

    def test_worktree_snapshot_upgrades_existing_schema_and_keeps_rows(self):
        target = storage.db_path(self.data)
        with closing(sqlite3.connect(str(target))) as legacy:
            for version, name, ddl in MIGRATIONS[:2]:
                legacy.executescript(ddl)
                legacy.execute('INSERT INTO schema_migrations VALUES(?, ?, 1)', (version, name))
            legacy.execute('PRAGMA user_version=2')
            legacy.execute(
                '''INSERT INTO session_worktrees (
                       session_id, repo_root, worktree_path, branch_name, base_ref, base_commit,
                       host, managed_by_tower, status, created_at, updated_at
                   ) VALUES ('legacy', '/repo', '/worktree', 'isolated', 'main', 'head', 'codex', 1, 'active', 1, 1)'''
            )
            legacy.commit()
        with storage.open_db(self.data, readonly=True) as conn:
            self.assertEqual(storage.db.read_schema_version(conn), 2)

        snapshot = get_worktree_store(self.data).read_snapshot()
        self.assertEqual([row['session_id'] for row in snapshot['worktrees']], ['legacy'])
        self.assertEqual(snapshot['repo_integrators'], [])
        self.assertEqual(snapshot['integration_jobs'], [])
        self.assertEqual(snapshot['repo_leases'], [])
        with storage.open_db(self.data, readonly=True) as conn:
            self.assertEqual(storage.db.read_schema_version(conn), storage.SCHEMA_VERSION)

    def test_cleanup_expired_repo_leases_writes_only_when_a_matching_lease_expired(self):
        store = get_worktree_store(self.data)
        with patch.object(time, 'time', return_value=100):
            store.acquire_repo_lease('/expired', holder_kind='merge', holder_id='expired', lease_ttl=1)
            store.acquire_repo_lease('/active', holder_kind='merge', holder_id='active', lease_ttl=10)
            with patch.object(store, '_write', side_effect=AssertionError('unexpired leases opened a write')):
                self.assertEqual(store.cleanup_expired_repo_leases(), 0)
        with patch.object(time, 'time', return_value=101):
            with patch.object(store, '_write', side_effect=AssertionError('unmatched leases opened a write')):
                self.assertEqual(store.cleanup_expired_repo_leases(repo_root='/active'), 0)
            self.assertEqual(store.cleanup_expired_repo_leases(), 1)
        self.assertEqual([row['repo_root'] for row in store.list_repo_leases(include_expired=True)], ['/active'])

    def test_worktree_fingerprint_ignores_local_usage_and_markers_preserving_external_and_worktree_writes(self):
        store = get_worktree_store(self.data)
        store.set_repo_preference('/repo', 'use_worktree')
        target = storage.db_path(self.data)
        signature = storage.db.effective_worktree_db_signature
        initial = signature(self.data)
        self.assertTrue(storage.save_usage_snapshot(self.data, 'claude', {'sampledAt': 1, 'windows': [{}]}))
        self.assertNotEqual(wal_keeper.db_and_wal_signature(target), initial)
        self.assertEqual(signature(self.data), initial)
        for seen_at in range(1, 75):
            storage.save_read_marker(self.data, 'session', seen_at)
            self.assertEqual(signature(self.data), initial)

        with closing(sqlite3.connect(str(target))) as external:
            external.execute("UPDATE worktree_repo_prefs SET preference='direct_main' WHERE repo_root='/repo'")
            external.commit()
        external_sig = signature(self.data)
        self.assertNotEqual(external_sig, initial)
        storage.save_read_marker(self.data, 'session', 100)
        self.assertEqual(signature(self.data), external_sig)

        revision = store.write_revision()
        store.set_repo_preference('/repo', 'use_worktree')
        self.assertGreater(store.write_revision(), revision)
        self.assertNotEqual(signature(self.data), external_sig)

    def test_worktree_fingerprint_does_not_absorb_external_commit_in_local_commit_gap(self):
        store = get_worktree_store(self.data)
        store.set_repo_preference('/repo', 'use_worktree')
        initial = storage.db.effective_worktree_db_signature(self.data)
        target = storage.db_path(self.data)
        with storage.open_db(self.data) as conn, closing(sqlite3.connect(str(target))) as external:
            def write_in_commit_gap(statement):
                if statement == 'PRAGMA busy_timeout=0':
                    external.execute("UPDATE worktree_repo_prefs SET preference='direct_main' WHERE repo_root='/repo'")
                    external.commit()

            conn.set_trace_callback(write_in_commit_gap)
            with storage.write_transaction(conn):
                conn.execute("INSERT INTO runtime_kv VALUES('local', '{}', 1)")
            self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone()[0], storage.BUSY_TIMEOUT_MS)
        self.assertEqual(store.get_repo_preference('/repo'), 'direct_main')
        self.assertNotEqual(storage.db.effective_worktree_db_signature(self.data), initial)

    def test_worktree_fingerprint_keeps_anchor_across_concurrent_local_commits(self):
        get_worktree_store(self.data).set_repo_preference('/repo', 'use_worktree')
        initial = storage.db.effective_worktree_db_signature(self.data)
        first_committed = threading.Event()
        second_opened = threading.Event()
        second_writing = threading.Event()
        release_first = threading.Event()
        record_commit = storage.db._record_non_worktree_commit

        def delay_first_record(*args):
            if not first_committed.is_set():
                first_committed.set()
                self.assertTrue(release_first.wait(5))
            return record_commit(*args)

        def write_marker(name, opened=None, writing=None):
            with storage.open_db(self.data) as conn:
                if opened is not None:
                    opened.set()
                with storage.write_transaction(conn):
                    if writing is not None:
                        writing.set()
                    conn.execute('INSERT INTO read_markers VALUES(?, 1, 1)', (name,))

        with patch.object(storage.db, '_record_non_worktree_commit', side_effect=delay_first_record), \
                ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(write_marker, 'first')
            try:
                self.assertTrue(first_committed.wait(5))
                second = pool.submit(write_marker, 'second', second_opened, second_writing)
                self.assertTrue(second_opened.wait(5))
                self.assertFalse(second_writing.wait(0.1))
            finally:
                release_first.set()
            first.result(timeout=5)
            second.result(timeout=5)

        self.assertEqual(storage.load_read_markers(self.data), {'first': 1, 'second': 1})
        self.assertEqual(storage.db.effective_worktree_db_signature(self.data), initial)

    def test_worktree_fingerprint_does_not_absorb_a_replaced_db_inode(self):
        store = get_worktree_store(self.data)
        store.set_repo_preference('/repo', 'use_worktree')
        target = storage.db_path(self.data)
        raw = wal_keeper.db_and_wal_signature(target)
        device, inode, mtime, size = raw[0]
        replacement = ((device, inode + 1, mtime, size), None)

        with storage.open_db(self.data) as conn, \
                patch.object(storage.db, 'db_and_wal_signature', side_effect=[raw, replacement, replacement]):
            with storage.write_transaction(conn):
                conn.execute("INSERT INTO runtime_kv VALUES('local', '{}', 1)")
            self.assertEqual(storage.db.effective_worktree_db_signature(self.data), replacement)

    def test_cli_continuations_get_cached_defensive_and_fresh_on_wal_writes(self):
        root_native = '11111111-1111-4111-8111-111111111111'
        child_native = '22222222-2222-4222-8222-222222222222'
        root_sid = session_hosts.register('antigravity', root_native, str(self.data))
        cli_continuations.bind_child(
            root_sid, 'antigravity', child_native, fork_msg_count=0, app_anchor_count=1, mode='handoff', cwd=str(self.data)
        )

        # Prime cache
        first = cli_continuations.get(root_sid)
        self.assertIsNotNone(first)
        self.assertEqual(first['active_cli_id'], child_native)
        # Mutating returned dict/list must not poison cache.
        first['active_cli_id'] = 'corrupted'
        first['cli_chain'].append({'cli_id': 'bogus'})

        # Subsequent calls across 100 iterations must hit memory cache with ZERO sqlite3.connect opens.
        with patch.object(cli_continuations.sqlite3, 'connect', side_effect=AssertionError('unexpected sqlite open')):
            for _ in range(100):
                cached = cli_continuations.get(root_sid)
                self.assertEqual(cached['active_cli_id'], child_native)
                self.assertEqual(len(cached['cli_chain']), 1)
                self.assertIsNone(cli_continuations.get('00000000-0000-4000-8000-000000000000'))
                self.assertIn(root_sid, cli_continuations.all_continuations())

        # External WAL write (without calling _invalidate_cache) must still bust cache via DB+WAL signature.
        with closing(sqlite3.connect(str(self.hosts_db), timeout=3)) as ext:
            ext.execute(
                "UPDATE cli_continuations SET active_cli_id='33333333-3333-4333-8333-333333333333', updated_at=? WHERE root_session_id=?",
                (time.time() + 10.0, root_sid),
            )
            ext.commit()
        refreshed = cli_continuations.get(root_sid)
        self.assertEqual(refreshed['active_cli_id'], '33333333-3333-4333-8333-333333333333')

    def test_pending_native_and_owner_avoid_db_creation_and_idle_sqlite_opens(self):
        # Must not create session-hosts.sqlite3 when absent.
        self.assertEqual(session_hosts.pending_native(), [])
        self.assertFalse(self.hosts_db.exists())

        # Register a session; prime pending_native and owner caches.
        trae_native = 'a' * 24
        sid = session_hosts.register('trae', trae_native, str(self.data))
        self.assertEqual(session_hosts.pending_native(), [])
        self.assertEqual(session_hosts.owner(sid)['provider'], 'trae')

        # Idle polls must hit cache with ZERO sqlite3.connect opens.
        with patch.object(session_hosts.sqlite3, 'connect', side_effect=AssertionError('unexpected sqlite open')):
            for _ in range(30):
                self.assertEqual(session_hosts.pending_native(), [])
                self.assertEqual(session_hosts.owner(sid)['provider'], 'trae')

        # Enqueueing a native request invalidates cache immediately.
        session_hosts.enqueue(sid, 'req_trae_1234', 'run test')
        pending = session_hosts.pending_native()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['request_id'], 'req_trae_1234')

    def test_idempotent_register_performs_zero_sqlite_writes(self):
        native = '44444444-4444-4444-8444-444444444444'
        sid = session_hosts.register('antigravity', native, '/work/proj')
        # Prime owner cache
        self.assertEqual(session_hosts.owner(sid)['cwd'], '/work/proj')
        wal_path = Path(str(self.hosts_db) + '-wal')
        wal_before = wal_path.stat().st_size if wal_path.is_file() else 0

        # Repeated register with same cwd or cwd=None must perform ZERO sqlite3.connect calls and ZERO WAL growth.
        with patch.object(session_hosts.sqlite3, 'connect', side_effect=AssertionError('unexpected sqlite open')):
            for _ in range(50):
                self.assertEqual(session_hosts.register('antigravity', native, '/work/proj'), sid)
                self.assertEqual(session_hosts.register('antigravity', native, None), sid)
        wal_after = wal_path.stat().st_size if wal_path.is_file() else 0
        self.assertEqual(wal_before, wal_after)

        # Updating cwd still writes through and updates owner() immediately.
        self.assertEqual(session_hosts.register('antigravity', native, '/work/new-proj'), sid)
        self.assertEqual(session_hosts.owner(sid)['cwd'], '/work/new-proj')

    def test_idle_watchers_and_board_signature_do_not_open_sqlite_repeatedly(self):
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.addCleanup(board.server_close)

        for i in range(50):
            sid = f'00000000-0000-4000-8000-{i:012d}'
            board.sessions[sid] = {
                'session_id': sid,
                'native_session_id': sid,
                'provider': 'codex',
                'status': 'completed',
                'title': f'Task {i}',
                'created_at': 1000.0 + i,
                'updated_at': 1000.0 + i,
                'last_activity_at': 1000.0 + i,
                'observed_by_board': True,
            }
        board.save_observed_sessions()
        # Prime caches once
        sig1 = core_events.board_signature(board)

        # Repeated board_signature, idle save_observed_sessions, poll_rollouts_once, reconcile_observed_status
        # must perform ZERO SQLite opens.
        with patch.object(cli_continuations.sqlite3, 'connect', side_effect=AssertionError('cli_continuations open')), \
                patch.object(followup_outbox.sqlite3, 'connect', side_effect=AssertionError('followup_outbox open')), \
                patch.object(session_hosts.sqlite3, 'connect', side_effect=AssertionError('session_hosts open')), \
                patch.object(teams.sqlite3, 'connect', side_effect=AssertionError('teams open')), \
                patch.object(storage.db.sqlite3, 'connect', side_effect=AssertionError('board-state open')):
            for _ in range(5):
                self.assertEqual(core_events.board_signature(board), sig1)
                board.save_observed_sessions()
                codex_watch.poll_rollouts_once(board)
                codex_watch.reconcile_observed_status(board)

    def test_board_signature_refreshes_integrator_writes_and_reuses_idle_snapshot(self):
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.addCleanup(board.server_close)
        store = board.worktree_store
        row = worktree_integrator.ensure_repo_integrator(store, self.data / 'repo')
        repo = row['repo_root']
        initial = core_events.board_signature(board)
        event_seq = board.event_seq

        worktree_integrator.record_merge_event(board, {
            'repo_root': repo, 'session_id': 'source', 'host': 'codex', 'meta': {}, 'branch_name': 'feature',
        }, {'target_branch': 'main', 'merged_commit': 'merged-head'})
        self.assertEqual(board.event_seq, event_seq)
        merged = core_events.board_signature(board)
        self.assertNotEqual(merged, initial)

        updated = store.update_repo_integrator(repo, last_deployed_commit='merged-head')
        self.assertEqual(updated['last_deployed_commit'], 'merged-head')
        deployed = core_events.board_signature(board)
        self.assertNotEqual(deployed, merged)
        with patch.object(storage.db.sqlite3, 'connect', side_effect=AssertionError('board-state open')):
            self.assertEqual(core_events.board_signature(board), deployed)
            board.read_markers[row['session_id']] = time.time()
            board.bump_event_seq()
            self.assertNotEqual(core_events.board_signature(board), deployed)

    def test_spotlight_exclusion_marker_created_safely_and_refuses_symlinks(self):
        web_app._ensure_spotlight_excluded(self.data)
        marker = self.data / '.metadata_never_index'
        self.assertTrue(marker.is_file())
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)

        # Idempotent on repeat calls
        web_app._ensure_spotlight_excluded(self.data)

        # Refuses symlink target without overwriting decoy
        sub = self.data / 'sym_spotlight'
        sub.mkdir(mode=0o700)
        decoy = self.data / 'decoy.txt'
        decoy.write_text('keep', encoding='utf-8')
        (sub / '.metadata_never_index').symlink_to(decoy)
        web_app._ensure_spotlight_excluded(sub)
        self.assertEqual(decoy.read_text(encoding='utf-8'), 'keep')

    def test_teams_ledger_stamp_and_get_team_session_cached_and_isolated(self):
        self.assertEqual(teams.ledger_stamp('missing', data_dir=self.data), 'team:0')
        self.assertIsNone(teams.get_team_session('missing', data_dir=self.data))
        self.assertFalse((self.data / 'teams.sqlite3').exists())

        sid = 'team-cache-root-1'
        teams.enable_team_session(sid, teams.daily_dev_preset(), data_dir=self.data)
        teams.append_ledger_entry(sid, 'user', 'hello team', data_dir=self.data)
        teams.bind_worker_session(sid, 'lead', 'worker-lead-1', 'codex', data_dir=self.data)

        stamp1 = teams.ledger_stamp(sid, data_dir=self.data)
        stamp_absent = teams.ledger_stamp('absent-sid', data_dir=self.data)
        self.assertEqual(stamp_absent, f"team:0:0:{hash('') & 0xffff:04x}")
        info1 = teams.get_team_session(sid, data_dir=self.data, allow_migration=False)
        info_mig = teams.get_team_session(sid, data_dir=self.data, allow_migration=True)
        self.assertIsNotNone(info1)
        self.assertEqual(info_mig['workers']['lead']['worker_session_id'], 'worker-lead-1')
        self.assertIsNone(teams.get_team_session('absent-sid', data_dir=self.data, allow_migration=False))

        # Mutating returned structures must not poison cached entries.
        info1['state']['status'] = 'mutated'
        info1['config']['roles'][0]['name'] = 'mutated-role'
        info1['workers']['lead']['provider'] = 'mutated-provider'

        with patch.object(teams.sqlite3, 'connect', side_effect=AssertionError('unexpected teams sqlite open')):
            for _ in range(20):
                self.assertEqual(teams.ledger_stamp(sid, data_dir=self.data), stamp1)
                self.assertEqual(teams.ledger_stamp('absent-sid', data_dir=self.data), stamp_absent)
                cached_no_mig = teams.get_team_session(sid, data_dir=self.data, allow_migration=False)
                cached_mig = teams.get_team_session(sid, data_dir=self.data, allow_migration=True)
                self.assertEqual(cached_no_mig['state']['status'], 'idle')
                self.assertNotEqual(cached_no_mig['config']['roles'][0]['name'], 'mutated-role')
                self.assertEqual(cached_no_mig['workers']['lead']['provider'], 'codex')
                self.assertEqual(cached_mig['workers']['lead']['worker_session_id'], 'worker-lead-1')
                self.assertIsNone(teams.get_team_session('absent-sid', data_dir=self.data, allow_migration=False))
                self.assertIsNone(teams.get_team_session('absent-sid', data_dir=self.data, allow_migration=True))

        # In-process writes invalidate immediately via _write_rev/_invalidate_cache().
        teams.update_team_state(sid, data_dir=self.data, status='running')
        stamp2 = teams.ledger_stamp(sid, data_dir=self.data)
        self.assertNotEqual(stamp2, stamp1)
        self.assertEqual(teams.get_team_session(sid, data_dir=self.data, allow_migration=False)['state']['status'], 'running')

        teams.append_ledger_entry(sid, 'role_reply', 'done', role_id='lead', data_dir=self.data)
        stamp3 = teams.ledger_stamp(sid, data_dir=self.data)
        self.assertNotEqual(stamp3, stamp2)

        teams.advance_worker_cursor(sid, 'lead', 7, data_dir=self.data)
        self.assertEqual(teams.get_team_session(sid, data_dir=self.data)['workers']['lead']['cursor_seq'], 7)

        # External DB writes invalidate via DB/WAL stat fingerprint.
        teams_db = self.data / 'teams.sqlite3'
        with closing(sqlite3.connect(str(teams_db), timeout=3)) as ext:
            ext.execute("UPDATE team_sessions SET state_json=? WHERE root_session_id=?", ('{"status":"external","enabled":true}', sid))
            ext.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v8'")
            ext.commit()
        self.assertNotEqual(teams.ledger_stamp(sid, data_dir=self.data), stamp3)
        ext_info = teams.get_team_session(sid, data_dir=self.data, allow_migration=False)
        self.assertEqual(ext_info['state']['status'], 'external')
        # allow_migration=True must not blindly hit allow_migration=False cache when unseeded.
        mig_info = teams.get_team_session(sid, data_dir=self.data, allow_migration=True)
        self.assertEqual(mig_info['state']['status'], 'external')
        with patch.object(teams.sqlite3, 'connect', side_effect=AssertionError('unexpected teams sqlite open')):
            self.assertEqual(teams.get_team_session(sid, data_dir=self.data, allow_migration=True)['state']['status'], 'external')

    def test_observed_sessions_no_temp_btree_ordered_cached_and_include_prompt_false(self):
        trae_a = 'a' * 24
        trae_b = 'b' * 24
        sid_a = session_hosts.register('trae', trae_a, str(self.data / 'a'))
        sid_b = session_hosts.register('trae', trae_b, str(self.data / 'b'))
        session_hosts.normalize_trae({
            'hook_event_name': 'UserPromptSubmit',
            'session_id': trae_b,
            'cwd': str(self.data / 'b'),
            'prompt': 'secret prompt B',
        })
        # Force sid_b older than sid_a in updated_at to verify ascending Python sort order.
        with closing(session_hosts.database()) as db:
            db.execute('UPDATE session_hosts SET updated_at=? WHERE session_id=?', (200.0, sid_a))
            db.execute('UPDATE session_hosts SET updated_at=? WHERE session_id=?', (100.0, sid_b))
            db.commit()
            idx_row = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_session_hosts_updated_at'"
            ).fetchone()
            self.assertIsNotNone(idx_row)
            plan = ' '.join(
                str(r['detail'])
                for r in db.execute(
                    'EXPLAIN QUERY PLAN SELECT h.session_id,h.provider,h.native_session_id,h.cwd,'
                    'h.updated_at,t.turn_id,t.open,t.prompt '
                    'FROM session_hosts h LEFT JOIN trae_turns t ON t.session_id=h.session_id'
                ).fetchall()
            )
            self.assertNotIn('USE TEMP B-TREE', plan.upper())
        session_hosts._bump_read_cache()

        executed_sql = []
        real_connect = session_hosts.sqlite3.connect

        def tracing_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(executed_sql.append)
            return conn

        with patch.object(session_hosts.sqlite3, 'connect', side_effect=tracing_connect):
            rows_no_prompt = session_hosts.observed_sessions(include_prompt=False)
            rows_with_prompt = session_hosts.observed_sessions(include_prompt=True)

        self.assertEqual([r['session_id'] for r in rows_no_prompt], [sid_b, sid_a])
        self.assertEqual([r['session_id'] for r in rows_with_prompt], [sid_b, sid_a])
        self.assertIsNone(rows_no_prompt[0]['prompt'])
        self.assertEqual(rows_with_prompt[0]['prompt'], 'secret prompt B')
        no_prompt_selects = [s for s in executed_sql if 'FROM session_hosts' in s and 't.prompt' not in s]
        self.assertTrue(no_prompt_selects)
        self.assertFalse(any('ORDER BY' in s.upper() for s in executed_sql if 'FROM session_hosts' in s))

        # Mutating returned dicts must not corrupt cached entries.
        rows_no_prompt[0]['cwd'] = 'corrupted'
        rows_with_prompt[0]['prompt'] = 'corrupted'
        with patch.object(session_hosts.sqlite3, 'connect', side_effect=AssertionError('unexpected session_hosts open')):
            for _ in range(10):
                p_false = session_hosts.observed_sessions(include_prompt=False)
                p_true = session_hosts.observed_sessions(include_prompt=True)
                self.assertEqual(p_false[0]['cwd'], str(self.data / 'b'))
                self.assertIsNone(p_false[0]['prompt'])
                self.assertEqual(p_true[0]['prompt'], 'secret prompt B')

        # Writes invalidate immediately.
        session_hosts.close_open_turns(sid_b)
        refreshed = session_hosts.observed_sessions(include_prompt=False)
        self.assertEqual(refreshed[0]['open'], 0)

    def test_relay_connector_harness_cleans_owned_data_dir_only(self):
        from tests import test_relay_connector
        if not test_relay_connector.DEPS:
            self.skipTest('relay connector dependencies missing')
        owned = test_relay_connector.Harness(self)
        owned_dir = Path(owned.data_dir)
        self.assertTrue(owned_dir.is_dir())
        owned.close()
        self.assertFalse(owned_dir.exists())

        caller_dir = self.data / 'caller-owned-connector'
        caller_dir.mkdir()
        borrowed = test_relay_connector.Harness(self, data_dir=str(caller_dir))
        borrowed.close()
        self.assertTrue(caller_dir.is_dir())


if __name__ == '__main__':
    unittest.main()
