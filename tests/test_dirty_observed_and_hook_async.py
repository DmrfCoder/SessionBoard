"""Tests for Slice 2: O(delta) dirty-tracking persistence, coalesced writer, and async hook post-response."""
import copy
import http.client
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(REPO_ROOT / 'scripts'))

import antigravity_sessions  # noqa: E402
import claude_sessions  # noqa: E402
import observed_sessions  # noqa: E402
import session_hosts  # noqa: E402
from tatai import paths, storage  # noqa: E402
from tatai.core import board as core_board  # noqa: E402
from tatai.core.hook_executor import HookPostResponseExecutor  # noqa: E402
from tatai.storage import wal_keeper  # noqa: E402
from tatai.storage.wal_keeper import db_and_wal_signature  # noqa: E402
from tatai.web import handler as web_handler  # noqa: E402
from tatai.web.handlers import antigravity as agy_handlers_mod  # noqa: E402
from tatai.web.handlers import claude as claude_handlers_mod  # noqa: E402
from tatai.web.handlers.antigravity import AntigravityHandlers  # noqa: E402
from tatai.web.handlers.claude import ClaudeHandlers  # noqa: E402


class _TrackingRLock:
    def __init__(self):
        self._lock = threading.RLock()
        self.depth = 0
        self.hold_times = []
        self._entered_at = None

    def acquire(self, blocking=True, timeout=-1):
        ok = self._lock.acquire(blocking, timeout)
        if ok:
            if self.depth == 0:
                self._entered_at = time.perf_counter()
            self.depth += 1
        return ok

    def release(self):
        self.depth -= 1
        if self.depth == 0 and self._entered_at is not None:
            self.hold_times.append(time.perf_counter() - self._entered_at)
            self._entered_at = None
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


def _make_row(idx, *, status='completed', provider='codex', app_unread=False):
    sid = f'50000000-0000-4000-8000-{idx:012d}'
    return sid, {
        'session_id': sid,
        'native_session_id': sid,
        'provider': provider,
        'title': f'Task {idx}',
        'cwd': '/tmp/repo',
        'project_name': 'repo',
        'created_at': 1000.0 + idx,
        'updated_at': 2000.0 + idx,
        'last_activity_at': 2000.0 + idx,
        'status': status,
        'app_unread': app_unread,
        'observed_by_board': True,
    }


class _IsolatedBoardTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name).resolve()
        self.addCleanup(wal_keeper.close_wal_keeper, self.data)
        self.hosts_db = self.data / 'session-hosts.sqlite3'
        self.addCleanup(wal_keeper.close_wal_keeper, self.hosts_db)
        self._boards = []
        self.addCleanup(self._close_boards)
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
            (core_board, 'observation_boundary', lambda _now: 1.0),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        (self.data / 'sessions').mkdir(parents=True, exist_ok=True)

    def _close_boards(self):
        for board in self._boards:
            try:
                board.server_close()
            except Exception:
                pass

    def _make_board(self):
        with patch.object(session_hosts, 'observed_sessions', return_value=[]):
            board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self._boards.append(board)
        return board


class DirtyObservedPersistenceTests(_IsolatedBoardTestCase):
    def test_3064_row_board_idle_single_delta_and_ephemeral_mutations(self):
        board = self._make_board()
        board.lock = _TrackingRLock()

        for i in range(3064):
            sid, row = _make_row(i, status='running' if i < 3 else 'completed', app_unread=(i == 1))
            board.sessions[sid] = row

        # Cold save populates SQLite & marks board initialized.
        board.save_observed_sessions()
        self.assertEqual(len(storage.read_observed_sessions(self.data)), 3064)

        # Secondary O(1) indices reflect running & unread rows accurately.
        self.assertEqual(len(board.active_session_ids()), 3)
        self.assertEqual(board.unread_session_ids(), frozenset({'50000000-0000-4000-8000-000000000001'}))

        # 1) Idle save_observed_sessions() -> 0 SQLite opens, 0 WAL writes, < 1ms.
        sig_before = db_and_wal_signature(storage.db_path(self.data))
        with patch.object(storage.db.sqlite3, 'connect', side_effect=AssertionError('unexpected sqlite open')), \
                patch.object(storage, 'upsert_observed_sessions_delta', side_effect=AssertionError('unexpected delta write')):
            t0 = time.perf_counter()
            board.save_observed_sessions()
            idle_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(idle_ms, 1.0)
        self.assertEqual(db_and_wal_signature(storage.db_path(self.data)), sig_before)

        # 2) Ephemeral-only mutations -> 0 dirty rows, 0 SQLite opens.
        target_sid = '50000000-0000-4000-8000-000000000042'
        board.sessions[target_sid]['current_turn_tokens'] = 12345
        board.sessions[target_sid]['current_turn_usage'] = {'input_tokens': 100}
        board.sessions[target_sid]['active_subagents'] = [{'id': 'a1', 'name': 'sub'}]
        board.sessions[target_sid]['_activity_gen'] = 9
        board.sessions[target_sid]['_turn_stats_gen'] = 9
        board.sessions[target_sid]['_context_gen'] = 9
        with patch.object(storage.db.sqlite3, 'connect', side_effect=AssertionError('ephemeral must not open sqlite')), \
                patch.object(storage, 'upsert_observed_sessions_delta', side_effect=AssertionError('ephemeral must not write')):
            board.save_observed_sessions()
        self.assertEqual(db_and_wal_signature(storage.db_path(self.data)), sig_before)

        # 3) 1-row persistable mutation -> writes ONLY that 1 row, lock hold < 0.5ms (or minimal), total fast.
        board.lock.hold_times.clear()
        board.sessions[target_sid]['title'] = 'updated'
        board.sessions[target_sid]['updated_at'] = 9999.0

        delta_calls = []
        orig_delta = storage.upsert_observed_sessions_delta

        def spy_delta(base_dir, rows, *, deleted=(), **kwargs):
            delta_calls.append(([r['session_id'] for r in rows], list(deleted)))
            return orig_delta(base_dir, rows, deleted=deleted, **kwargs)

        with patch.object(storage, 'upsert_observed_sessions_delta', side_effect=spy_delta):
            t0 = time.perf_counter()
            board.save_observed_sessions()
            save_ms = (time.perf_counter() - t0) * 1000.0

        self.assertEqual(delta_calls, [([target_sid], [])])
        self.assertLess(save_ms, 5.0)
        self.assertTrue(board.lock.hold_times)
        self.assertLess(max(board.lock.hold_times) * 1000.0, 0.5)
        reloaded = storage.read_observed_sessions(self.data)
        self.assertEqual(reloaded[target_sid]['title'], 'updated')

    def test_tracked_row_semantics_deepcopy_json_type_equality_and_observers(self):
        board = self._make_board()
        events = []
        unsub = board.add_session_observer(lambda sid, kind: events.append((sid, kind)))
        sid, row = _make_row(1, status='running', app_unread=False)
        board.sessions[sid] = row
        tracked = board.sessions[sid]

        self.assertIsInstance(tracked, dict)
        # Native json.dumps support
        encoded = json.dumps(tracked)
        self.assertEqual(json.loads(encoded)['session_id'], sid)

        # __deepcopy__ returns plain dict
        copied = copy.deepcopy(tracked)
        self.assertIs(type(copied), dict)
        self.assertEqual(copied['session_id'], sid)

        # Exact-type equal skip vs int/bool distinction
        board.save_observed_sessions()
        events.clear()
        tracked['title'] = 'Task 1'  # same value -> no dirty, no notify
        self.assertEqual(board.sessions.drain_dirty_observed(), set())
        self.assertEqual(events, [])

        tracked['app_unread'] = 1  # bool False -> int 1 must NOT be skipped
        self.assertIn(sid, board.sessions.drain_dirty_observed())
        tracked['app_unread'] = True
        self.assertIn(sid, board.unread_session_ids())

        # Observer notified on status change, unsubscribed cleanly
        tracked['status'] = 'completed'
        self.assertEqual(board.active_session_ids(), frozenset())
        self.assertIn((sid, 'updated'), events)
        unsub()
        events.clear()
        tracked['title'] = 'After Unsub'
        self.assertEqual(events, [])

        # _TrackedExcludedSet marks dirty on add & discard
        board.sessions.drain_dirty_observed()
        board.excluded_sessions.add(sid)
        self.assertIn(sid, board.sessions.drain_dirty_observed())
        board.excluded_sessions.discard(sid)
        self.assertIn(sid, board.sessions.drain_dirty_observed())

    def test_coalesced_writer_batches_50_rapid_mutations_and_flushes_on_close(self):
        board = self._make_board()
        sid, row = _make_row(1)
        board.sessions[sid] = row
        board.save_observed_sessions()

        delta_calls = []
        orig_delta = storage.upsert_observed_sessions_delta

        def spy_delta(base_dir, rows, *, deleted=(), **kwargs):
            delta_calls.append(([r['title'] for r in rows], list(deleted)))
            return orig_delta(base_dir, rows, deleted=deleted, **kwargs)

        with patch.object(storage, 'upsert_observed_sessions_delta', side_effect=spy_delta):
            board.start_async_persistence(debounce_s=0.08, max_delay_s=0.3)
            for i in range(50):
                with board.lock:
                    board.sessions[sid]['title'] = f'Burst {i}'
                    board.sessions[sid]['updated_at'] = 3000.0 + i
                board.schedule_observed_save()
                time.sleep(0.002)
            # Wait past debounce window
            time.sleep(0.18)
            self.assertGreaterEqual(len(delta_calls), 1)
            self.assertLessEqual(len(delta_calls), 2)

            # Mutate one final time and close immediately -> server_close() must flush with zero loss!
            with board.lock:
                board.sessions[sid]['title'] = 'Final On Close'
                board.sessions[sid]['updated_at'] = 9000.0
            board.schedule_observed_save()
            board.server_close()

        loaded = storage.read_observed_sessions(self.data)
        self.assertEqual(loaded[sid]['title'], 'Final On Close')

    def test_save_failure_restores_dirty_sids_without_deadlock(self):
        board = self._make_board()
        sid, row = _make_row(1)
        board.sessions[sid] = row
        board.save_observed_sessions()

        board.sessions[sid]['title'] = 'Will Retry'
        board.sessions[sid]['updated_at'] = 4000.0
        with patch.object(storage, 'upsert_observed_sessions_delta', side_effect=sqlite3.OperationalError('disk busy')):
            with self.assertRaises(sqlite3.OperationalError):
                board.save_observed_sessions()

        # Retry succeeds because dirty_sids was restored!
        board.save_observed_sessions()
        loaded = storage.read_observed_sessions(self.data)
        self.assertEqual(loaded[sid]['title'], 'Will Retry')


class HookPostResponseExecutorUnitTests(unittest.TestCase):
    def test_per_session_fifo_ordering(self):
        executor = HookPostResponseExecutor(max_workers=2, max_queued=16)
        executor.start()
        self.addCleanup(executor.stop)

        order = []
        active = 0
        overlap = False
        mu = threading.Lock()

        def make_task(idx):
            def _run():
                nonlocal active, overlap
                with mu:
                    active += 1
                    if active > 1:
                        overlap = True
                time.sleep(0.01)
                with mu:
                    active -= 1
                    order.append(idx)
            return _run

        for i in range(5):
            executor.submit('same-session', make_task(i))
        self.assertTrue(executor.drain(timeout=2.0))
        self.assertEqual(order, [0, 1, 2, 3, 4])
        self.assertFalse(overlap)

    def test_overflow_executes_inline_without_dropping(self):
        executor = HookPostResponseExecutor(max_workers=1, max_queued=1)
        executor.start()
        self.addCleanup(executor.stop)

        gate = threading.Event()
        ran = []
        mu = threading.Lock()

        def blocker():
            gate.wait(timeout=1.0)
            with mu:
                ran.append('blocker')

        def make_item(idx):
            def _run():
                with mu:
                    ran.append(idx)
            return _run

        executor.submit('s1', blocker)
        # Ensure worker is busy inside blocker so queue fills up.
        time.sleep(0.01)
        executor.submit('s2', make_item('queued'))
        executor.submit('s3', make_item('inline-overflow'))
        gate.set()
        self.assertTrue(executor.drain(timeout=2.0))
        self.assertEqual(set(ran), {'blocker', 'queued', 'inline-overflow'})


class HookAsyncDecouplingHttpTests(_IsolatedBoardTestCase):
    def _post_json(self, port, path, token, payload):
        body = json.dumps(payload).encode('utf-8')
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5.0)
        try:
            conn.request(
                'POST',
                path,
                body=body,
                headers={
                    'Host': f'127.0.0.1:{port}',
                    'Content-Type': 'application/json',
                    'Content-Length': str(len(body)),
                    'X-Board-Token': token,
                },
            )
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw.decode('utf-8'))
        finally:
            conn.close()

    def test_antigravity_and_claude_hooks_return_before_150ms_post_io(self):
        board = self._make_board()
        board.start_async_persistence()
        board.start_hook_post_executor()
        thread = threading.Thread(target=board.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(board.shutdown)
        port = board.server_address[1]

        agy_sid = '60000000-0000-4000-8000-000000000001'
        claude_sid = '60000000-0000-4000-8000-000000000002'
        finished = []
        orig_agy_finish = AntigravityHandlers._finish_antigravity_activity_io
        orig_claude_finish = ClaudeHandlers._finish_claude_activity_io

        def slow_agy_finish(self_h, post_io):
            time.sleep(0.15)
            orig_agy_finish(self_h, post_io)
            finished.append('agy')

        def slow_claude_finish(self_h, post_io):
            time.sleep(0.15)
            orig_claude_finish(self_h, post_io)
            finished.append('claude')

        with patch.object(AntigravityHandlers, '_finish_antigravity_activity_io', slow_agy_finish), \
                patch.object(ClaudeHandlers, '_finish_claude_activity_io', slow_claude_finish), \
                patch.object(agy_handlers_mod.hook_bridge, 'request_policy', return_value={}), \
                patch.object(claude_handlers_mod.hook_bridge, 'request_policy', return_value={}):
            t0 = time.perf_counter()
            st1, body1 = self._post_json(port, '/internal/antigravity-hooks', board.token, {
                'hookEventName': 'PreInvocation',
                'conversationId': agy_sid,
                'cwd': str(self.data),
                'lastUserInput': '<USER_REQUEST>\nAsync agy test\n</USER_REQUEST>',
            })
            agy_elapsed_ms = (time.perf_counter() - t0) * 1000.0

            t1 = time.perf_counter()
            st2, body2 = self._post_json(port, '/internal/claude-hooks', board.token, {
                'hook_event_name': 'UserPromptSubmit',
                'session_id': claude_sid,
                'cwd': str(self.data),
                'prompt': 'Async claude test',
            })
            claude_elapsed_ms = (time.perf_counter() - t1) * 1000.0

            self.assertEqual(st1, 200, body1)
            self.assertEqual(st2, 200, body2)
            self.assertLess(agy_elapsed_ms, 80.0)
            self.assertLess(claude_elapsed_ms, 80.0)
            self.assertTrue(board.drain_hook_post_io(timeout=2.0))
            self.assertEqual(set(finished), {'agy', 'claude'})

    def test_stop_followed_by_preinvocation_race_never_clobbers_running_or_model(self):
        board = self._make_board()
        board.start_async_persistence()
        board.start_hook_post_executor()
        thread = threading.Thread(target=board.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(board.shutdown)
        port = board.server_address[1]

        native = '70000000-0000-4000-8000-000000000001'
        sid = session_hosts.canonical('antigravity', native)
        with board.lock:
            board.sessions[sid] = {
                'session_id': sid,
                'native_session_id': native,
                'provider': 'antigravity',
                'title': 'Race Test',
                'cwd': str(self.data),
                'model': 'old-model',
                'created_at': 1000.0,
                'updated_at': 1000.0,
                'status': 'running',
            }
            board.followups[sid] = {
                'provider': 'antigravity',
                'transport': 'app_sidecar',
                'status': 'running',
                'sidecar_job_id': 'job-1',
                'client_request_id': 'req-1',
            }

        orig_finish = AntigravityHandlers._finish_antigravity_activity_io
        stop_entered = threading.Event()

        def delayed_stop_finish(self_h, post_io):
            if post_io and post_io.get('sidecar_settle'):
                stop_entered.set()
                time.sleep(0.08)
            orig_finish(self_h, post_io)

        with patch.object(AntigravityHandlers, '_finish_antigravity_activity_io', delayed_stop_finish), \
                patch.object(agy_handlers_mod.hook_bridge, 'request_policy', return_value={}), \
                patch.object(antigravity_sessions, 'find_transcript', return_value=self.data / 't.jsonl'), \
                patch.object(antigravity_sessions, 'turn_stats', return_value={'model': 'old-model', 'last_turn_tokens': 50}), \
                patch.object(antigravity_sessions, 'turn_metrics_summary', return_value={}):
            st1, _ = self._post_json(port, '/internal/antigravity-hooks', board.token, {
                'hookEventName': 'Stop',
                'conversationId': native,
                'cwd': str(self.data),
                'fullyIdle': True,
            })
            self.assertEqual(st1, 200)
            self.assertTrue(stop_entered.wait(timeout=1.0))

            # New PreInvocation arrives while Stop's post-IO is still delayed!
            st2, _ = self._post_json(port, '/internal/antigravity-hooks', board.token, {
                'hookEventName': 'PreInvocation',
                'conversationId': native,
                'cwd': str(self.data),
                'modelName': 'new-model',
                'invocationNum': 2,
                'lastUserInput': '<USER_REQUEST>\nSecond turn\n</USER_REQUEST>',
            })
            self.assertEqual(st2, 200)
            self.assertTrue(board.drain_hook_post_io(timeout=2.0))

        with board.lock:
            self.assertEqual(board.sessions[sid]['status'], 'running')
            self.assertEqual(board.sessions[sid]['model'], 'new-model')
            self.assertEqual(board.followups[sid]['status'], 'completed')

    def test_interleaved_stop_then_postinvocation_heartbeat_still_settles_sidecar(self):
        board = self._make_board()
        board.start_async_persistence()
        board.start_hook_post_executor()
        thread = threading.Thread(target=board.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(board.shutdown)
        port = board.server_address[1]

        native = '71000000-0000-4000-8000-000000000001'
        sid = session_hosts.canonical('antigravity', native)
        with board.lock:
            board.sessions[sid] = {
                'session_id': sid,
                'native_session_id': native,
                'provider': 'antigravity',
                'title': 'Heartbeat Race Test',
                'cwd': str(self.data),
                'created_at': 1000.0,
                'updated_at': 1000.0,
                'status': 'running',
            }
            board.followups[sid] = {
                'provider': 'antigravity',
                'transport': 'app_sidecar',
                'status': 'running',
                'sidecar_job_id': 'job-hb-1',
                'client_request_id': 'req-hb-1',
            }

        orig_finish = AntigravityHandlers._finish_antigravity_activity_io
        stop_entered = threading.Event()

        def delayed_stop_finish(self_h, post_io):
            if post_io and post_io.get('sidecar_settle'):
                stop_entered.set()
                time.sleep(0.08)
            orig_finish(self_h, post_io)

        with patch.object(AntigravityHandlers, '_finish_antigravity_activity_io', delayed_stop_finish), \
                patch.object(agy_handlers_mod.hook_bridge, 'request_policy', return_value={}), \
                patch.object(antigravity_sessions, 'find_transcript', return_value=None):
            st1, _ = self._post_json(port, '/internal/antigravity-hooks', board.token, {
                'hookEventName': 'Stop',
                'conversationId': native,
                'cwd': str(self.data),
                'fullyIdle': True,
            })
            self.assertEqual(st1, 200)
            self.assertTrue(stop_entered.wait(timeout=1.0))

            # Trailing PostInvocation heartbeat bumps _activity_gen while Stop post-IO is delayed.
            st2, _ = self._post_json(port, '/internal/antigravity-hooks', board.token, {
                'hookEventName': 'PostInvocation',
                'conversationId': native,
                'cwd': str(self.data),
                'invocationNum': 1,
            })
            self.assertEqual(st2, 200)
            self.assertTrue(board.drain_hook_post_io(timeout=2.0))

        with board.lock:
            self.assertEqual(board.sessions[sid]['status'], 'completed')
            self.assertEqual(board.followups[sid]['status'], 'completed')

    def test_concurrent_tracked_map_alias_mutation_and_secondary_indices(self):
        board = self._make_board()
        errors = []
        stop_event = threading.Event()

        def writer():
            try:
                for i in range(150):
                    sid, row = _make_row(i % 20, status='completed', app_unread=False)
                    with board.lock:
                        board.sessions[sid] = row
                        row['status'] = 'running' if i % 2 == 0 else 'completed'
                        row['app_unread'] = (i % 3 == 0)
                        row['status_pending'] = (i % 5 == 0)
                        if i % 11 == 0:
                            board.sessions.pop(sid, None)
                    if i % 17 == 0:
                        board.save_observed_sessions()
            except Exception as exc:
                errors.append(exc)
            finally:
                stop_event.set()

        def reader():
            try:
                while not stop_event.is_set():
                    _ = board.active_session_ids()
                    _ = board.active_session_ids(include_pending=True)
                    _ = board.pending_session_ids()
                    _ = board.unread_session_ids()
            except Exception as exc:
                errors.append(exc)

        wt = threading.Thread(target=writer)
        rt = threading.Thread(target=reader)
        wt.start()
        rt.start()
        wt.join(timeout=5.0)
        rt.join(timeout=5.0)
        self.assertEqual(errors, [])

    def test_advance_read_marker_clears_unread_and_status_pending_tracked(self):
        board = self._make_board()
        sid_unread, row1 = _make_row(1, status='completed', provider='antigravity', app_unread=True)
        sid_pending, row2 = _make_row(2, status='completed', provider='codex', app_unread=False)
        row2['status_pending'] = True
        with board.lock:
            board.sessions[sid_unread] = row1
            board.sessions[sid_pending] = row2

        self.assertIn(sid_unread, board.unread_session_ids())
        self.assertIn(sid_pending, board.pending_session_ids())
        self.assertNotIn(sid_pending, board.active_session_ids())
        self.assertIn(sid_pending, board.active_session_ids(include_pending=True))

        # Viewing before last_activity_at keeps app_unread intact
        self.assertTrue(board.advance_read_marker(sid_unread, 1500.0))
        self.assertIn(sid_unread, board.unread_session_ids())

        # Viewing at/after last_activity_at clears app_unread and drops from unread_session_ids()
        self.assertTrue(board.advance_read_marker(sid_unread, row1['last_activity_at']))
        self.assertFalse(board.sessions[sid_unread]['app_unread'])
        self.assertNotIn(sid_unread, board.unread_session_ids())

        # Clearing status_pending updates pending index
        board.sessions[sid_pending]['status_pending'] = False
        self.assertNotIn(sid_pending, board.pending_session_ids())
        self.assertNotIn(sid_pending, board.active_session_ids(include_pending=True))

        # SimpleNamespace fake board holding _TrackedSessionsMap works with Board.save_observed_sessions
        fake_lock = threading.RLock()
        fake_sessions = core_board._TrackedSessionsMap(lock=fake_lock)
        fake_sessions[sid_unread] = dict(row1, title='SimpleNamespace Tracked')
        fake_board = SimpleNamespace(
            lock=fake_lock,
            _observed_save_lock=threading.Lock(),
            sessions=fake_sessions,
            excluded_sessions=core_board._TrackedExcludedSet(fake_sessions),
            _pending_observed_deletions=set(),
            observed_sessions_path=self.data / 'ns-observed.json',
        )
        core_board.Board.save_observed_sessions(fake_board)
        self.assertEqual(observed_sessions.read(fake_board.observed_sessions_path)[sid_unread]['title'], 'SimpleNamespace Tracked')

    def test_record_antigravity_activity_locked_calls_neither_first_title_nor_find_transcript(self):
        lock = _TrackingRLock()
        sid = '80000000-0000-4000-8000-000000000001'
        board = self._make_board()
        board.lock = lock
        handler = AntigravityHandlers.__new__(AntigravityHandlers)
        handler.server = board

        title_depths = []
        find_depths = []

        def spy_first_title(_path):
            title_depths.append(lock.depth)
            return 'Title From Transcript'

        def spy_find_transcript(_nid):
            find_depths.append(lock.depth)
            return None

        with patch.object(antigravity_sessions, 'first_title', side_effect=spy_first_title), \
                patch.object(antigravity_sessions, 'find_transcript', side_effect=spy_find_transcript), \
                patch.object(antigravity_sessions, 'turn_stats', return_value={}), \
                patch.object(antigravity_sessions, 'turn_metrics_summary', return_value={}):
            handler.record_antigravity_activity({
                'hook_event_name': 'PreInvocation',
                'session_id': sid,
                'native_session_id': sid,
                'root_board_sid': sid,
                'is_child_continuation': False,
                'transcript_path': str(self.data / 'agy.jsonl'),
                'cwd': str(self.data),
            })
            board.antigravity_transcripts.pop(sid, None)
            handler.record_antigravity_activity({
                'hook_event_name': 'Stop',
                'session_id': sid,
                'native_session_id': sid,
                'root_board_sid': sid,
                'is_child_continuation': False,
                'cwd': str(self.data),
            })

        self.assertEqual(title_depths, [0])
        self.assertEqual(find_depths, [0])
        self.assertEqual(board.sessions[sid]['title'], 'Title From Transcript')


if __name__ == '__main__':
    unittest.main()
