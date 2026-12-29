"""Regression tests for SQLite WAL lock safety, SHM divergence recovery, and NO_CKPT_ON_CLOSE."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'scripts'))

import read_session
import session_hosts
from tatai import paths, storage
from tatai.core import worktree, worktree_integrator
from tatai.install import guards as install_guards
from tatai.storage import conn_pool, db, wal_keeper
from tatai.storage.stores import get_worktree_store


class SqliteWalSelfHealTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.addCleanup(wal_keeper.close_wal_keeper, self.data)
        self.hosts_db = self.data / 'session-hosts.sqlite3'
        for target, attr, val in (
            (paths, 'DATA_DIR', self.data),
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.hosts_db),
        ):
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def test_active_database_never_uses_raw_os_open_close_for_wal_or_health_probes(self):
        with db.open_db(self.data) as conn, db.write_transaction(conn):
            conn.execute("INSERT INTO runtime_kv(key, value_json, updated_at) VALUES('k', '\"v\"', 1.0)")
        target = db.db_path(self.data)
        self.assertTrue(wal_keeper.has_active_keeper(target))

        real_open = os.open
        db_paths = {str(target), str(target.resolve()), str(target) + '-shm', str(target) + '-wal'}

        def guarded_open(path, *args, **kwargs):
            if str(path) in db_paths:
                raise AssertionError(f'Raw os.open() called on active SQLite file: {path}')
            return real_open(path, *args, **kwargs)

        with patch.object(os, 'open', side_effect=guarded_open):
            self.assertTrue(wal_keeper.ensure_wal_keeper(target))
            self.assertTrue(wal_keeper.is_wal_database(target))
            self.assertEqual(db.ensure_healthy_db(self.data)['status'], 'ok')
            with db.open_db(self.data, readonly=True) as conn:
                self.assertEqual(conn.execute("SELECT value_json FROM runtime_kv WHERE key='k'").fetchone()[0], '"v"')
            wal_keeper.maybe_truncate_wal(target, max_wal_bytes=0, min_interval=0)

    def test_shm_sidecar_unlink_and_replacement_is_detected_and_self_heals_without_ioerr(self):
        store = get_worktree_store(self.data)
        store.set_repo_preference('/repo-a', 'use_worktree')
        with db.open_db(self.data) as conn:
            with db.write_transaction(conn):
                for i in range(40):
                    conn.execute(
                        'INSERT OR REPLACE INTO runtime_kv(key, value_json, updated_at) VALUES(?, ?, ?)',
                        (f'item_{i}', f'"{("x" * 2048)}"', float(i)),
                    )
            # Checkpoint schema + baseline rows into main DB, then append fresh WAL frames
            # so the live process holds an active non-empty WAL + SHM mapping just like production.
            conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchall()
            with db.write_transaction(conn):
                conn.execute(
                    'INSERT OR REPLACE INTO runtime_kv(key, value_json, updated_at) VALUES(?, ?, ?)',
                    ('wal_only_row', '"pending"', 99.0),
                )
        target = db.db_path(self.data)
        wal_path = Path(str(target) + '-wal')
        shm_path = Path(str(target) + '-shm')
        self.assertTrue(shm_path.is_file())
        original_shm_ino = shm_path.stat().st_ino

        # Simulate the live production failure mode: external unlink/recreation of -wal and -shm
        # while the long-lived process still holds pooled handles and a WAL keeper.
        shm_path.unlink()
        wal_path.unlink()
        subprocess.check_call([
            sys.executable, '-B', '-c',
            f'import sqlite3; c=sqlite3.connect({str(target)!r}); '
            'c.execute("SELECT COUNT(*) FROM runtime_kv").fetchall(); c.close()',
        ])

        # Divergence must be detected proactively.
        divergence = wal_keeper.detect_shm_divergence(target)
        self.assertIsNotNone(divergence)
        self.assertEqual(divergence['expected_shm_inode'], original_shm_ino)

        # Next normal reads and snapshots must self-heal cleanly without surfacing disk I/O error.
        snapshot = store.read_snapshot()
        self.assertIsInstance(snapshot, dict)
        self.assertIn('worktrees', snapshot)
        self.assertEqual(storage.get_kv(self.data, 'item_0'), 'x' * 2048)

        # Fresh keeper must now track the current on-disk -shm inode (no lingering divergence).
        self.assertIsNone(wal_keeper.detect_shm_divergence(target))

    def test_acquire_connection_flushes_pool_and_keeper_on_ioerr_and_retries_once(self):
        with db.open_db(self.data) as conn, db.write_transaction(conn):
            conn.execute("INSERT INTO runtime_kv(key, value_json, updated_at) VALUES('retry_ok', '\"yes\"', 1.0)")
        target = db.db_path(self.data)
        self.assertTrue(wal_keeper.has_active_keeper(target))

        calls = {'n': 0}

        def flaky_open():
            calls['n'] += 1
            if calls['n'] == 1:
                raise sqlite3.OperationalError('disk I/O error')
            return sqlite3.connect(target.as_uri() + '?mode=rw', uri=True, isolation_level=None, check_same_thread=False)

        with closing(conn_pool.acquire_connection(target, mode_tag='flaky_test', open_fn=flaky_open)) as conn:
            self.assertEqual(calls['n'], 2)
            self.assertEqual(conn.execute("SELECT value_json FROM runtime_kv WHERE key='retry_ok'").fetchone()[0], '"yes"')

    def test_acquire_connection_bounds_ioerr_retry_on_persistent_failure(self):
        target = self.data / 'persistent-ioerr.sqlite3'
        with closing(sqlite3.connect(target)) as raw:
            raw.execute('CREATE TABLE t(x INT)')
        calls = {'n': 0}

        def always_fail():
            calls['n'] += 1
            raise sqlite3.OperationalError('disk I/O error')

        with self.assertRaisesRegex(sqlite3.OperationalError, 'disk I/O error'):
            conn_pool.acquire_connection(target, mode_tag='always_fail', open_fn=always_fail)
        # Exactly 1 initial attempt + 1 recovery retry, never an infinite loop.
        self.assertEqual(calls['n'], 2)

    def test_read_snapshot_preserves_original_ioerr_without_rollback_masking(self):
        store = get_worktree_store(self.data)
        with db.open_db(self.data):
            pass

        class BrokenConn:
            in_transaction = False

            def execute(self, sql, params=()):
                if sql == 'BEGIN':
                    self.in_transaction = True
                    return None
                if sql == 'ROLLBACK':
                    raise sqlite3.OperationalError('cannot rollback - no transaction is active')
                self.in_transaction = False
                raise sqlite3.OperationalError('disk I/O error')

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch.object(store, '_reader', return_value=BrokenConn()):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'disk I/O error'):
                store.read_snapshot()

    def test_readonly_helpers_enable_no_ckpt_on_close_preserving_wal_sidecars(self):
        if getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None) is None:
            self.skipTest('SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE unavailable in this SQLite build')
        target = db.db_path(self.data)
        with closing(sqlite3.connect(target, isolation_level=None)) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('CREATE TABLE observed_sessions(session_id TEXT PRIMARY KEY, metadata_json TEXT)')
            writer.execute('CREATE TABLE worktree_integration_jobs(repo_root TEXT, branch_name TEXT, created_at REAL)')
            writer.execute("INSERT INTO observed_sessions VALUES('s1', '{\"title\":\"hi\"}')")
            conn_pool.disable_checkpoint_on_close(writer)

        wal_path = Path(str(target) + '-wal')
        shm_path = Path(str(target) + '-shm')
        self.assertTrue(wal_path.is_file())
        self.assertTrue(shm_path.is_file())
        before_inodes = (wal_path.stat().st_ino, shm_path.stat().st_ino)

        # Short-lived read-only helpers must not checkpoint/unlink WAL sidecars when closing.
        self.assertEqual(read_session.observed_metadata(self.data, 's1').get('title'), 'hi')
        store = get_worktree_store(self.data)
        self.assertIsNone(store.find_latest_integration_job_by_branch('/repo', 'main'))
        self.assertEqual((wal_path.stat().st_ino, shm_path.stat().st_ino), before_inodes)

        # Same guarantee for teams read-only helpers (install guard and worktree recovery hints).
        teams_db = self.data / 'teams.sqlite3'
        with closing(sqlite3.connect(teams_db, isolation_level=None)) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('CREATE TABLE team_sessions(root_session_id TEXT, config_json TEXT, state_json TEXT, updated_at REAL)')
            writer.execute('CREATE TABLE team_workers(root_session_id TEXT, worker_session_id TEXT)')
            writer.execute("INSERT INTO team_sessions VALUES('r1', '{}', '{}', 1.0)")
            conn_pool.disable_checkpoint_on_close(writer)
        t_wal = Path(str(teams_db) + '-wal')
        t_shm = Path(str(teams_db) + '-shm')
        t_before = (t_wal.stat().st_ino, t_shm.stat().st_ino)
        self.assertEqual(len(install_guards._query_team_session_rows(teams_db)), 1)
        roots, _, _ = worktree._team_recovery_hints(None, self.data)
        self.assertEqual(roots, {'r1'})
        self.assertEqual((t_wal.stat().st_ino, t_shm.stat().st_ino), t_before)

    def test_troubleshoot_prompt_prohibits_default_rw_sqlite_direct_connect(self):
        row = {'repo_root': str(self.data), 'session_id': 's-root', 'host': 'codex'}
        batch = {
            'batch_seq': 61,
            'target_branch': 'tatai-v1',
            'target_commit': 'abcdef1',
            'target_batch_id': None,
            'user_prompt': '排查超时原因',
        }
        prompt = worktree_integrator._troubleshoot_prompt(row, batch, host='codex', max_chars=4000)
        self.assertIn('严禁以默认读写模式直连活跃数据库文件', prompt)


if __name__ == '__main__':
    unittest.main()
