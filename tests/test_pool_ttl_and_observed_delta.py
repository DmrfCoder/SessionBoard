"""Global idle budgets, write-domain fingerprints and O(1) board revisions."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
import sys
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from unittest.mock import patch
from tatai import paths, storage
from tatai.storage import conn_pool as pool, db, wal_keeper
from tatai.storage.stores import get_worktree_store
from tatai.core.board import Board, _TrackedSessionsMap, _EventSessionMap, _EVENT_SESSION_MAPS


class PoolTTLAndObservedDeltaTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(wal_keeper.close_wal_keeper, self.root)
        pool.close_pooled_connections()

    def borrow(self, path, readonly=False):
        return pool.acquire_connection(path, readonly=readonly, open_fn=lambda: sqlite3.connect(
            path.as_uri() + ('?mode=ro' if readonly else ''), uri=True,
            isolation_level=None, check_same_thread=False))

    def test_global_cap_evicts_oldest_across_buckets(self):
        cap = pool.MAX_TOTAL_IDLE_CONNECTIONS
        self.assertEqual(cap, 48)
        files = [self.root / f'{i}.sqlite3' for i in range(cap + 1)]
        before = pool.pool_stats()['evicted_cap']
        handles = []
        for path in files:
            with closing(self.borrow(path)) as conn:
                handles.append(conn._entry.conn)

        stats = pool.pool_stats()
        self.assertEqual(stats['idle'], cap)
        self.assertEqual(stats['evicted_cap'] - before, 1)
        self.assertEqual(stats['leased'], 0)
        with self.assertRaises(sqlite3.ProgrammingError):
            handles[0].execute('SELECT 1')
        with closing(self.borrow(files[1])) as conn:
            self.assertIs(conn._entry.conn, handles[1])

    def test_idle_eviction_never_closes_under_registry_lock_or_leased(self):
        files = [self.root / f'lease-{i}.sqlite3' for i in range(3)]
        for path in files:
            with closing(sqlite3.connect(path)) as conn:
                conn.execute('CREATE TABLE t(x)')
        leased = self.borrow(files[0])
        real_close = pool._close
        def checked_close(conn):
            self.assertFalse(pool._LOCK._is_owned())
            return real_close(conn)
        try:
            with patch.object(pool, 'MAX_TOTAL_IDLE_CONNECTIONS', 1), patch.object(pool, '_close', side_effect=checked_close):
                for path in files[1:]:
                    self.borrow(path).close()
                self.assertEqual(leased.execute('SELECT 42').fetchone()[0], 42)
                self.assertFalse(leased._entry.retired)
                self.assertEqual(pool.pool_stats()['leased'], 1)
                self.assertLessEqual(pool.pool_stats()['idle'], 1)
        finally:
            leased.close()

    def test_ttl_and_readonly_cache_reuse(self):
        path = self.root / 'raw.sqlite3'
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('CREATE TABLE t(x)')
        with patch.object(pool, 'IDLE_TTL_SECONDS', 0.05):
            first = self.borrow(path, True)
            physical = first._entry.conn
            self.assertEqual(first.execute('PRAGMA cache_size').fetchone()[0], -512)
            first.close()
            second = self.borrow(path, True)
            self.assertIs(second._entry.conn, physical)
            self.assertFalse(second._entry.retired)
            second.close()
            before = pool.pool_stats()['evicted_ttl']
            time.sleep(0.06)
            with closing(self.borrow(path, True)) as third:
                self.assertIsNot(third._entry.conn, physical)
            self.assertGreater(pool.pool_stats()['evicted_ttl'], before)

    def test_hot_returns_keep_page_cache_until_shrink_interval(self):
        path = self.root / 'hot.sqlite3'
        clock = SimpleNamespace(monotonic=lambda: now)
        now = 100.0
        statements = []
        with patch.object(pool, 'time', clock), patch.object(pool, 'SHRINK_INTERVAL_S', 10):
            conn = self.borrow(path)
            physical = conn._entry.conn
            physical.set_trace_callback(statements.append)
            try:
                self.assertEqual(conn.execute('PRAGMA cache_size').fetchone()[0], -2000)
                for _ in range(20):
                    self.assertIs(conn._entry.conn, physical)
                    conn.close()
                    conn = self.borrow(path)
                self.assertEqual(statements.count('PRAGMA shrink_memory'), 0)

                now += 11
                conn.close()
                self.borrow(path).close()
                self.assertEqual(statements.count('PRAGMA shrink_memory'), 1)
            finally:
                physical.set_trace_callback(None)
                conn.close()

    def test_domain_signature_reuses_path_resolution_and_tracks_symlink_retargets(self):
        first, second = self.root / 'first', self.root / 'second'
        for directory in (first, second):
            with db.open_db(directory):
                pass
        alias = self.root / 'alias'
        alias.symlink_to(first, target_is_directory=True)

        initial = db.effective_worktree_db_signature(alias)
        self.assertEqual(initial, db.effective_worktree_db_signature(first))
        with patch.object(Path, 'resolve', side_effect=AssertionError('resolved a cached path')):
            self.assertEqual(db.effective_worktree_db_signature(alias), initial)
        alias.unlink()
        alias.symlink_to(second, target_is_directory=True)
        self.assertNotEqual(db.effective_worktree_db_signature(alias), initial)
        self.assertEqual(db.effective_worktree_db_signature(alias), db.effective_worktree_db_signature(second))

    def test_domain_fingerprints_external_and_worktree(self):
        with db.open_db(self.root):
            pass
        initial = db.effective_observed_db_signature(self.root)
        wt_initial = db.effective_worktree_db_signature(self.root)
        storage.save_read_marker(self.root, 's', 1)
        self.assertEqual(db.effective_observed_db_signature(self.root), initial)
        self.assertEqual(db.effective_worktree_db_signature(self.root), wt_initial)
        storage.upsert_observed_sessions_delta(self.root, [{'session_id': '00000000-0000-4000-8000-000000000001', 'provider': 'codex', 'updated_at': 1}])
        self.assertNotEqual(db.effective_observed_db_signature(self.root), initial)
        self.assertEqual(db.effective_worktree_db_signature(self.root), wt_initial)
        observed = db.effective_observed_db_signature(self.root)
        get_worktree_store(self.root).set_repo_preference('/repo', 'use_worktree')
        self.assertEqual(db.effective_observed_db_signature(self.root), observed)
        with closing(sqlite3.connect(db.db_path(self.root))) as ext:
            ext.execute("UPDATE observed_sessions SET metadata_json=json_set(metadata_json, '$.title', 'external')")
            ext.commit()
        self.assertNotEqual(db.effective_observed_db_signature(self.root), observed)

    def make_board(self):
        board = Board.__new__(Board)
        board.lock = threading.RLock()
        board.sessions = _TrackedSessionsMap(lock=board.lock)
        board.excluded_sessions = set()
        for name in _EVENT_SESSION_MAPS:
            setattr(board, name, _EventSessionMap({}, lambda sid: None))
        return board

    def test_revisions_questions_aliases_and_map_fallback(self):
        board = self.make_board()
        alias = {'provider': 'antigravity', 'status': 'idle'}
        board.sessions['a'] = alias
        last = board.memory_state_revision()
        for field, value in [('model', 'm'), ('needs_input', True), ('desktop_awaiting_question', True)]:
            board.sessions['a'][field] = value
            current = board.memory_state_revision()
            self.assertGreater(current[0], last[0])
            last = current
        self.assertEqual(board.desktop_question_session_ids(), frozenset({'a'}))
        alias['desktop_awaiting_question'] = False
        self.assertGreater(board.memory_state_revision()[0], last[0])
        self.assertEqual(board.desktop_question_session_ids(), frozenset())
        for name in _EVENT_SESSION_MAPS:
            last = board.memory_state_revision()
            getattr(board, name)['x'] = None
            self.assertNotEqual(board.memory_state_revision(), last)
        board.rollout_paths = {}
        self.assertIsNone(board.memory_state_revision())

    def test_remove_and_aux_map_mutations(self):
        board = self.make_board()
        for remove in (lambda: board.sessions.pop('a'), lambda: board.sessions.popitem(), lambda: board.sessions.clear(), lambda: board.sessions.__delitem__('a')):
            board.sessions['a'] = {'provider': 'antigravity', 'desktop_awaiting_question': True}
            old = board.memory_state_revision()
            remove()
            self.assertGreater(board.memory_state_revision()[0], old[0])
            self.assertFalse(board.desktop_question_session_ids())
        mapping = board.followups
        for action in (lambda: mapping.update(a=1), lambda: mapping.setdefault('b', 2), lambda: mapping.pop('a'), lambda: mapping.popitem(), lambda: mapping.update(c=3), lambda: mapping.clear()):
            old = mapping._revision
            action()
            self.assertGreater(mapping._revision, old)

    def test_observed_save_ignores_other_tables_and_detects_external_write(self):
        board = self.make_board()
        board.observed_sessions_path = self.root / 'observed-sessions.json'
        with patch.object(paths, 'DATA_DIR', self.root):
            for i in range(50):
                sid = f'00000000-0000-4000-8000-{i:012d}'
                board.sessions[sid] = {'session_id': sid, 'provider': 'codex', 'status': 'completed',
                                       'title': 'old', 'updated_at': 1000., 'observed_by_board': True}
            board.save_observed_sessions()
            storage.save_read_marker(self.root, 's', 1)
            storage.save_created_threads(self.root, {'00000000-0000-4000-8000-000000000001': {'provider': 'codex', 'updated_at': 1}})
            storage.record_followup_request(self.root, '00000000-0000-4000-8000-000000000001', 'request')
            get_worktree_store(self.root).set_repo_preference('/repo', 'use_worktree')
            sid = next(iter(board.sessions))
            board.sessions[sid]['title'] = 'changed'
            with patch('tatai.core.board.observed_sessions.upsert', wraps=__import__('observed_sessions').upsert) as full, patch.object(storage, 'upsert_observed_sessions_delta', wraps=storage.upsert_observed_sessions_delta) as delta:
                board.save_observed_sessions()
                self.assertEqual(full.call_count, 0)
                self.assertEqual(delta.call_count, 1)
            with closing(sqlite3.connect(db.db_path(self.root))) as ext:
                ext.execute("UPDATE observed_sessions SET metadata_json=json_set(metadata_json, '$.title', 'external')")
                ext.commit()
            board.sessions[sid]['title'] = 'changed again'
            with patch('tatai.core.board.observed_sessions.upsert', wraps=__import__('observed_sessions').upsert) as full:
                board.save_observed_sessions()
                self.assertEqual(full.call_count, 1)


    def test_precise_session_row_revisions(self):
        board = self.make_board()
        alias = {'session_id': 'a', 'title': 'old'}
        board.sessions.update(a=alias, b={'title': 'unchanged'})
        baseline = board.session_row_revisions()
        for change in (lambda: board.sessions['a'].__setitem__('title', 'new'),
                       lambda: board.sessions.__setitem__('a', {'title': 'replacement'})):
            change()
            current = board.session_row_revisions()
            self.assertGreater(current['a'], baseline['a'])
            self.assertEqual(current['b'], baseline['b'])
            baseline = current
        alias = {'title': 'alias'}
        board.sessions['a'] = alias
        baseline = board.session_row_revisions()
        alias['title'] = 'external alias'
        self.assertGreater(board.session_row_revisions()['a'], baseline['a'])
        self.assertEqual(board.session_row_revisions()['b'], baseline['b'])
        board.sessions.pop('a')
        self.assertNotIn('a', board.session_row_revisions())
        board.sessions['a'] = {'title': 'recreated'}
        self.assertGreater(board.session_row_revisions()['a'], baseline['a'])
        board.sessions.clear()
        self.assertEqual(board.session_row_revisions(), {})
        board.sessions = {}
        self.assertIsNone(board.session_row_revisions())

    def test_external_observed_domain_changes(self):
        board = self.make_board()
        board.observed_sessions_path = self.root / 'observed-sessions.json'
        sid = '00000000-0000-4000-8000-000000000001'
        board.sessions[sid] = {'session_id': sid, 'provider': 'codex', 'status': 'completed',
                               'title': 'old', 'updated_at': 1000., 'observed_by_board': True}
        with patch.object(paths, 'DATA_DIR', self.root):
            board.save_observed_sessions()
            before = db.observed_domain_revision(self.root)
            with closing(sqlite3.connect(db.db_path(self.root))) as ext, ext:
                ext.execute("INSERT INTO read_markers VALUES('other', 1, 1)")
                ext.execute("INSERT INTO followup_requests VALUES('other', 'other', 'r', 1)")
            self.assertEqual(db.observed_domain_revision(self.root), before)
            board.sessions[sid]['title'] = 'delta'
            with patch('tatai.core.board.observed_sessions.upsert', wraps=__import__('observed_sessions').upsert) as full, patch.object(storage, 'upsert_observed_sessions_delta', wraps=storage.upsert_observed_sessions_delta) as delta:
                board.save_observed_sessions()
                self.assertEqual(full.call_count, 0)
                self.assertEqual(delta.call_count, 1)
            for sql in ("UPDATE observed_sessions SET updated_at=updated_at+1", "DELETE FROM observed_sessions",
                        "INSERT INTO observed_sessions(session_id, provider, native_session_id, status, title, cwd, updated_at, metadata_json) VALUES('external', 'codex', 'external', 'idle', '', '', 1, '{}')"):
                before = db.observed_domain_revision(self.root)
                with closing(sqlite3.connect(db.db_path(self.root))) as ext, ext:
                    ext.execute(sql)
                self.assertGreater(db.observed_domain_revision(self.root), before)
                board.sessions[sid]['title'] = sql
                with patch('tatai.core.board.observed_sessions.upsert', wraps=__import__('observed_sessions').upsert) as full:
                    board.save_observed_sessions()
                    self.assertEqual(full.call_count, 1)

            delta_write = storage.upsert_observed_sessions_delta

            def delta_with_external_write(*args, **kwargs):
                result = delta_write(*args, **kwargs)
                with closing(sqlite3.connect(db.db_path(self.root))) as ext, ext:
                    ext.execute("UPDATE observed_sessions SET updated_at=updated_at+1 WHERE session_id='external'")
                return result

            board.sessions[sid]['title'] = 'delta with concurrent external write'
            with patch.object(storage, 'upsert_observed_sessions_delta', side_effect=delta_with_external_write):
                board.save_observed_sessions()
            board.sessions[sid]['title'] = 'next save'
            with patch('tatai.core.board.observed_sessions.upsert', wraps=__import__('observed_sessions').upsert) as full:
                board.save_observed_sessions()
                full.assert_called_once()
