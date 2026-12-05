"""Regression tests preventing SQLite WAL `-shm` thrashing, uncached hot reads, and idle disk writes."""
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
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / 'scripts'))

import cli_continuations
import followup_outbox
import session_hosts
from tatai import paths, storage
from tatai.core import board as core_board
from tatai.core import events as core_events
from tatai.core import teams
from tatai.hosts.codex import watch as codex_watch
from tatai.storage import wal_keeper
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


if __name__ == '__main__':
    unittest.main()
