"""Regression tests for Tower 100% CPU hotspots and Hook/board.lock decoupling."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(REPO_ROOT / 'scripts'))

import antigravity_sessions  # noqa: E402
import claude_sessions  # noqa: E402
import observed_sessions  # noqa: E402
from tatai import paths, storage  # noqa: E402
from tatai.core.board import Board  # noqa: E402
from tatai.hosts.codex import transcript as codex_transcript  # noqa: E402
from tatai.hosts.codex import watch as codex_watch  # noqa: E402
from tatai.integrations.feishu.service import FeishuService, _completion_key  # noqa: E402
from tatai.storage.wal_keeper import db_and_wal_signature  # noqa: E402
from tatai.web.handlers import antigravity as agy_handlers_mod  # noqa: E402
from tatai.web.handlers import claude as claude_handlers_mod  # noqa: E402
from tatai.web.handlers.antigravity import AntigravityHandlers  # noqa: E402
from tatai.web.handlers.claude import ClaudeHandlers  # noqa: E402


class _TrackingRLock:
    def __init__(self):
        self._lock = threading.RLock()
        self.depth = 0

    def acquire(self, blocking=True, timeout=-1):
        ok = self._lock.acquire(blocking, timeout)
        if ok:
            self.depth += 1
        return ok

    def release(self):
        self.depth -= 1
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


class AntigravityCacheGovernanceTests(unittest.TestCase):
    def test_discover_sessions_caches_above_512_and_invalidates_on_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            gemini_home = Path(tmp) / '.gemini'
            brain_dir = gemini_home / 'antigravity' / 'brain'
            ann_dir = gemini_home / 'antigravity' / 'annotations'
            brain_dir.mkdir(parents=True)
            ann_dir.mkdir(parents=True)

            # Create 560 sessions (> previous 512 cache eviction cliff)
            target_cid = '10000000-0000-4000-8000-000000000005'
            target_log = None
            target_ann = None
            for i in range(560):
                cid = f'10000000-0000-4000-8000-{i:012d}'
                logs_dir = brain_dir / cid / '.system_generated' / 'logs'
                logs_dir.mkdir(parents=True)
                log_path = logs_dir / 'transcript.jsonl'
                lines = [
                    json.dumps({
                        'type': 'USER_INPUT',
                        'source': 'USER_EXPLICIT',
                        'timestamp': '2026-12-09T10:00:00Z',
                        'content': f'Task {i}',
                    }),
                    json.dumps({
                        'type': 'PLANNER_RESPONSE',
                        'timestamp': '2026-12-09T10:00:05Z',
                        'content': f'Done {i}',
                        'usage': {'input_tokens': 100, 'output_tokens': 20},
                    }),
                ]
                log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
                ann_path = ann_dir / f'{cid}.pbtxt'
                ann_path.write_text(
                    'last_user_view_time: { seconds: 1765274405 }\n',
                    encoding='utf-8',
                )
                if cid == target_cid:
                    target_log = log_path
                    target_ann = ann_path

            with patch.object(
                antigravity_sessions,
                '_scan_desktop_summaries_with_health',
                return_value=({}, set(), {}, set(), set()),
            ):
                first, _ = antigravity_sessions.discover_sessions(gemini_home=gemini_home)
                self.assertEqual(len(first), 560)

                orig_open = Path.open
                opened_files = []

                def tracked_open(self_path, *args, **kwargs):
                    opened_files.append(str(self_path))
                    return orig_open(self_path, *args, **kwargs)

                with patch.object(Path, 'open', tracked_open):
                    second, _ = antigravity_sessions.discover_sessions(gemini_home=gemini_home)
                self.assertEqual(len(second), 560)
                # Warm pass must not re-open any unchanged transcript or annotation file.
                reopened = [p for p in opened_files if str(gemini_home) in p]
                self.assertEqual(reopened, [])

                # Mutate one transcript + one annotation (bump size & mtime_ns)
                with target_log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({
                        'type': 'PLANNER_RESPONSE',
                        'timestamp': '2026-12-09T10:01:00Z',
                        'content': 'Updated answer',
                        'usage': {'input_tokens': 250, 'output_tokens': 40},
                    }) + '\n')
                st = target_log.stat()
                os.utime(target_log, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
                target_ann.write_text(
                    'last_user_view_time: { seconds: 1765275000 }\n',
                    encoding='utf-8',
                )
                st_ann = target_ann.stat()
                os.utime(target_ann, ns=(st_ann.st_atime_ns, st_ann.st_mtime_ns + 1_000_000))

                opened_files.clear()
                with patch.object(Path, 'open', tracked_open):
                    third, _ = antigravity_sessions.discover_sessions(gemini_home=gemini_home)
                updated_item = next(item for item in third if item['native_session_id'] == target_cid)
                self.assertEqual(updated_item['last_view_at'], 1765275000.0)
                reopened_after = {Path(p).resolve() for p in opened_files if str(gemini_home) in p}
                self.assertLessEqual(len(reopened_after), 2)
                self.assertIn(target_ann.resolve(), reopened_after)


class CodexRolloutIndexAndWatchTests(unittest.TestCase):
    def test_find_codex_rollout_caches_negative_miss_and_detects_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions_dir = Path(tmp) / 'sessions'
            day_dir = sessions_dir / '2026' / '12' / '09'
            day_dir.mkdir(parents=True)
            existing = day_dir / 'rollout-2026-12-09T10-00-00-11111111-1111-4111-8111-111111111111.jsonl'
            existing.write_text('{}\n', encoding='utf-8')

            board = SimpleNamespace(lock=threading.RLock(), rollout_paths={})
            with patch.object(paths, 'SESSIONS_DIR', sessions_dir):
                # Warm index with existing file
                found = codex_transcript._find_codex_rollout(board, '11111111-1111-4111-8111-111111111111')
                self.assertEqual(found, existing)

                # Negative miss must not rescan leaf directory when dir mtime is unchanged
                with patch.object(
                    codex_transcript,
                    '_scan_single_rollout_dir',
                    wraps=codex_transcript._scan_single_rollout_dir,
                ) as scan_spy:
                    miss1 = codex_transcript._find_codex_rollout(board, '99999999-9999-4999-8999-999999999999')
                    miss2 = codex_transcript._find_codex_rollout(board, '88888888-8888-4888-8888-888888888888')
                    self.assertIsNone(miss1)
                    self.assertIsNone(miss2)
                    self.assertEqual(scan_spy.call_count, 0)

                # Create a new rollout file; dir mtime bump triggers targeted refresh
                new_file = day_dir / 'rollout-2026-12-09T10-05-00-22222222-2222-4222-8222-222222222222.jsonl'
                new_file.write_text('{}\n', encoding='utf-8')
                st = day_dir.stat()
                os.utime(day_dir, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
                found_new = codex_transcript._find_codex_rollout(board, '22222222-2222-4222-8222-222222222222')
                self.assertEqual(found_new, new_file)

    def test_poll_rollouts_prunes_ancient_unchanged_date_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions_dir = Path(tmp) / 'sessions'
            old_dir = sessions_dir / '2020' / '01' / '01'
            today = time.localtime()
            recent_dir = sessions_dir / f'{today.tm_year:04d}' / f'{today.tm_mon:02d}' / f'{today.tm_mday:02d}'
            old_dir.mkdir(parents=True)
            recent_dir.mkdir(parents=True)

            old_sid = '11111111-1111-4111-8111-111111111111'
            recent_sid = '22222222-2222-4222-8222-222222222222'
            old_file = old_dir / f'rollout-2020-01-01-{old_sid}.jsonl'
            old_file.write_text('{}\n', encoding='utf-8')
            recent_file = recent_dir / f'rollout-today-{recent_sid}.jsonl'
            recent_file.write_text('{}\n', encoding='utf-8')

            board = SimpleNamespace(
                lock=threading.RLock(),
                rollout_paths={recent_sid: recent_file},
                observed_since=time.time() - 60.0,
            )
            state = {}
            with patch.object(paths, 'SESSIONS_DIR', sessions_dir):
                first_paths = [c[2] for c in codex_watch._collect_rollout_candidates(board, {}, {}, state)]
                self.assertIn(old_file, first_paths)
                self.assertIn(recent_file, first_paths)

                # Incremental pass skips unchanged ancient date dir while keeping recent & tracked files
                second_paths = [c[2] for c in codex_watch._collect_rollout_candidates(board, {}, {}, state)]
                self.assertNotIn(old_file, second_paths)
                self.assertIn(recent_file, second_paths)


class FeishuCompletionScanCacheTests(unittest.TestCase):
    def test_scan_task_completion_skips_unchanged_notified_session(self):
        now = time.time()
        sid = '33333333-3333-4333-8333-333333333333'
        task = {
            'session_id': sid,
            'provider': 'codex',
            'status': 'completed',
            'updated_at': now - 300,
            'turns': 2,
            'title': 'Finished task',
        }
        final_msg = {'timestamp': '2026-12-09T10:00:00Z', 'text': 'Final answer text'}
        board = SimpleNamespace(
            lock=threading.RLock(),
            sessions={sid: task},
            rollout_paths={},
            claude_transcripts={},
            antigravity_transcripts={},
            followups={},
            events=Mock(),
        )
        svc = FeishuService(board)
        svc._state['active_sessions'] = []
        svc._state['last_completion_keys'] = {
            sid: _completion_key(task, final_msg),
        }
        svc._read_final_message = Mock(return_value=final_msg)
        svc._deliver_completion = Mock()

        settings = {'push_completions': True}
        channel = Mock()

        # First scan reads final message once, matches existing key, and caches scan_fp
        svc._scan_task_completion(task, settings, channel, team_flags=(set(), set(), {}))
        self.assertEqual(svc._read_final_message.call_count, 1)

        # Second scan with identical unchanged state must skip _read_final_message completely
        svc._scan_task_completion(task, settings, channel, team_flags=(set(), set(), {}))
        self.assertEqual(svc._read_final_message.call_count, 1)

        # Mutating task updated_at invalidates the scan fingerprint and re-reads
        task['updated_at'] = now
        svc._scan_task_completion(task, settings, channel, team_flags=(set(), set(), {}))
        self.assertEqual(svc._read_final_message.call_count, 2)


class BoardSaveObservedLockTests(unittest.TestCase):
    def test_save_observed_sessions_delta_writes_sqlite_outside_board_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            obs_path = data_dir / observed_sessions.STANDARD_FILENAME
            sids = [f'40000000-0000-4000-8000-{i:012d}' for i in range(40)]
            board = SimpleNamespace(
                lock=threading.RLock(),
                _observed_save_lock=threading.Lock(),
                sessions={
                    sid: {
                        'session_id': sid,
                        'provider': 'codex',
                        'title': f'Session {i}',
                        'cwd': '/tmp/repo',
                        'created_at': 1000.0 + i,
                        'updated_at': 2000.0 + i,
                        'status': 'completed',
                    }
                    for i, sid in enumerate(sids)
                },
                excluded_sessions=set(),
                _pending_observed_deletions=set(),
                observed_sessions_path=obs_path,
            )

            # Cold save populates SQLite & snapshot map
            Board.save_observed_sessions(board)
            self.assertEqual(len(storage.read_observed_sessions(data_dir)), 40)

            # Mutate 1 row + delete 1 row
            sid_upd = sids[3]
            sid_del = sids[7]
            board.sessions[sid_upd]['title'] = 'Session 3 Updated'
            board.sessions[sid_upd]['updated_at'] = 3000.0
            board.sessions.pop(sid_del)
            board._pending_observed_deletions.add(sid_del)

            lock_free_from_other_thread = []
            delta_calls = []
            orig_delta = storage.upsert_observed_sessions_delta

            def spy_delta(base_dir, rows, *, deleted=(), **kwargs):
                delta_calls.append((list(rows), list(deleted)))
                probe_result = []

                def probe():
                    got = board.lock.acquire(blocking=False)
                    if got:
                        board.lock.release()
                    probe_result.append(got)

                t = threading.Thread(target=probe)
                t.start()
                t.join(timeout=2.0)
                lock_free_from_other_thread.extend(probe_result)
                return orig_delta(base_dir, rows, deleted=deleted, **kwargs)

            with patch.object(storage, 'upsert_observed_sessions_delta', side_effect=spy_delta):
                Board.save_observed_sessions(board)

            self.assertEqual(len(delta_calls), 1)
            changed_rows, deleted_sids = delta_calls[0]
            self.assertEqual([r['session_id'] for r in changed_rows], [sid_upd])
            self.assertEqual(deleted_sids, [sid_del])
            # Proves board.lock was NOT held while SQLite write ran!
            self.assertEqual(lock_free_from_other_thread, [True])

            loaded = storage.read_observed_sessions(data_dir)
            self.assertEqual(len(loaded), 39)
            self.assertNotIn(sid_del, loaded)
            self.assertEqual(loaded[sid_upd]['title'], 'Session 3 Updated')

            # Subsequent idle save must NOT touch DB or WAL
            sig_before = db_and_wal_signature(storage.db_path(data_dir))
            with patch.object(storage, 'upsert_observed_sessions_delta', side_effect=AssertionError('unexpected write')):
                Board.save_observed_sessions(board)
            sig_after = db_and_wal_signature(storage.db_path(data_dir))
            self.assertEqual(sig_before, sig_after)


class HookLockDecouplingTests(unittest.TestCase):
    def test_antigravity_hook_releases_board_lock_for_io_and_skips_post_heartbeat_queries(self):
        lock = _TrackingRLock()
        sid = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        server = SimpleNamespace(
            lock=lock,
            sessions={
                sid: {
                    'session_id': sid,
                    'provider': 'antigravity',
                    'title': 'Test',
                    'cwd': '/tmp/repo',
                    'created_at': 1000.0,
                    'updated_at': 1000.0,
                    'status': 'running',
                },
            },
            excluded_sessions=set(),
            followups={},
            events=Mock(),
            antigravity_transcripts={sid: '/tmp/fake-agy-transcript.jsonl'},
            antigravity_launches={},
            _pending_observed_deletions=set(),
        )
        sent = []
        handler = AntigravityHandlers.__new__(AntigravityHandlers)
        handler.server = server
        handler.headers = {'X-Board-Token': 'tok'}
        handler.send_json = lambda code, body: sent.append((code, body))
        handler.read_plugin_json = lambda: {
            'hookEventName': 'PostToolUse',
            'conversationId': sid,
            'cwd': '/tmp/repo',
            'toolCall': {'name': 'read_file', 'args': {'Path': 'a.py'}},
        }

        lock_depths_during_io = []

        def fake_persist(srv):
            lock_depths_during_io.append(('persist', srv.lock.depth))

        def fake_turn_stats(path):
            lock_depths_during_io.append(('turn_stats', server.lock.depth))
            return {'turns': 1}

        def fake_turn_metrics(path):
            lock_depths_during_io.append(('turn_metrics', server.lock.depth))
            return {}

        with patch.object(agy_handlers_mod, 'bound_worktree', side_effect=AssertionError('PostToolUse should skip bound_worktree')), \
             patch.object(agy_handlers_mod._teams, 'get_team_session', side_effect=AssertionError('PostToolUse should skip get_team_session')), \
             patch.object(agy_handlers_mod, 'persist_observed', side_effect=fake_persist), \
             patch.object(agy_handlers_mod, 'observe_main_deploy_hook'), \
             patch.object(agy_handlers_mod.session_hosts, 'register', return_value=sid), \
             patch.object(agy_handlers_mod.hook_bridge, 'request_policy', return_value={}):
            handler.handle_antigravity_hook()

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], 200, f'unexpected status: {sent[0]}')
        self.assertEqual(lock.depth, 0)

        # Now test Stop hook where turn_stats / turn_metrics / persist_observed actually run
        handler.read_plugin_json = lambda: {
            'hookEventName': 'Stop',
            'conversationId': sid,
            'cwd': '/tmp/repo',
            'transcriptPath': '/tmp/fake-agy-transcript.jsonl',
        }
        with patch.object(agy_handlers_mod, 'bound_worktree', return_value=None), \
             patch.object(agy_handlers_mod._teams, 'root_for_worker_session', return_value=None), \
             patch.object(agy_handlers_mod, 'persist_observed', side_effect=fake_persist), \
             patch.object(agy_handlers_mod, 'observe_main_deploy_hook'), \
             patch.object(agy_handlers_mod.session_hosts, 'register', return_value=sid), \
             patch.object(agy_handlers_mod.hook_bridge, 'request_policy', return_value={}), \
             patch.object(antigravity_sessions, 'turn_stats', side_effect=fake_turn_stats), \
             patch.object(antigravity_sessions, 'turn_metrics_summary', side_effect=fake_turn_metrics):
            handler.handle_antigravity_hook()

        self.assertEqual(lock.depth, 0)
        self.assertTrue(lock_depths_during_io, 'expected post-lock I/O callbacks to run on Stop')
        for label, depth in lock_depths_during_io:
            self.assertEqual(depth, 0, f'{label} ran while holding board.lock (depth={depth})')

    def test_claude_hook_releases_board_lock_before_stats_and_persist(self):
        lock = _TrackingRLock()
        sid = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        server = SimpleNamespace(
            lock=lock,
            sessions={
                sid: {
                    'session_id': sid,
                    'provider': 'claude',
                    'title': 'Claude Test',
                    'cwd': '/tmp/repo',
                    'created_at': 1000.0,
                    'updated_at': 1000.0,
                    'status': 'running',
                },
            },
            excluded_sessions=set(),
            followups={},
            events=Mock(),
            claude_transcripts={sid: '/tmp/fake-claude-transcript.jsonl'},
            _pending_observed_deletions=set(),
        )
        sent = []
        handler = ClaudeHandlers.__new__(ClaudeHandlers)
        handler.server = server
        handler.headers = {'X-Board-Token': 'tok'}
        handler.send_json = lambda code, body: sent.append((code, body))
        handler.read_plugin_json = lambda: {
            'hook_event_name': 'Stop',
            'session_id': sid,
            'cwd': '/tmp/repo',
            'transcript_path': '/tmp/fake-claude-transcript.jsonl',
        }

        lock_depths_during_io = []

        def fake_persist(srv):
            lock_depths_during_io.append(('persist', srv.lock.depth))

        def fake_turn_stats(path):
            lock_depths_during_io.append(('turn_stats', server.lock.depth))
            return {'turns': 1}

        def fake_turn_metrics(path):
            lock_depths_during_io.append(('turn_metrics', server.lock.depth))
            return {}

        with patch.object(claude_handlers_mod, 'persist_observed', side_effect=fake_persist), \
             patch.object(claude_handlers_mod, 'observe_main_deploy_hook'), \
             patch.object(claude_handlers_mod.claude_statusline, 'trigger_background_sample', return_value=False), \
             patch.object(claude_handlers_mod.session_hosts, 'register', return_value=sid), \
             patch.object(claude_handlers_mod.hook_bridge, 'request_policy', return_value={}), \
             patch.object(claude_sessions, 'turn_stats', side_effect=fake_turn_stats), \
             patch.object(claude_sessions, 'turn_metrics_summary', side_effect=fake_turn_metrics):
            handler.handle_claude_hook()

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], 200, f'unexpected status: {sent[0]}')
        self.assertEqual(lock.depth, 0)
        self.assertTrue(lock_depths_during_io)
        for label, depth in lock_depths_during_io:
            self.assertEqual(depth, 0, f'{label} ran while holding board.lock (depth={depth})')

    def test_antigravity_hook_never_calls_teams_sqlite_while_holding_board_lock(self):
        from tatai.web.handlers import antigravity as agy_handlers_mod
        from tatai.web.handlers.antigravity import AntigravityHandlers

        lock = _TrackingRLock()
        sid = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        root_team = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        launch_id = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
        server = SimpleNamespace(
            lock=lock,
            sessions={
                sid: {
                    'session_id': sid,
                    'provider': 'antigravity',
                    'title': 'Worker Test',
                    'cwd': '/tmp/repo',
                    'created_at': 1000.0,
                    'updated_at': 1000.0,
                    'status': 'running',
                },
            },
            excluded_sessions=set(),
            followups={},
            events=Mock(),
            antigravity_transcripts={},
            antigravity_launches={
                launch_id: {
                    'launch_id': launch_id,
                    'is_team_worker': True,
                    'team_root_session_id': root_team,
                    'team_role_id': 'dev',
                    'cwd': '/tmp/repo',
                },
            },
            _pending_observed_deletions=set(),
        )
        sent = []
        handler = AntigravityHandlers.__new__(AntigravityHandlers)
        handler.server = server
        handler.headers = {'X-Board-Token': 'tok'}
        handler.send_json = lambda code, body: sent.append((code, body))
        handler.read_plugin_json = lambda: {
            'hookEventName': 'PreInvocation',
            'conversationId': sid,
            'cwd': '/tmp/repo',
            'launchId': launch_id,
        }

        depths = []

        def track(label, rv=None):
            def _fn(*_a, **_kw):
                depths.append((label, server.lock.depth))
                return rv
            return _fn

        with patch.object(agy_handlers_mod, 'bound_worktree', return_value=None), \
             patch.object(agy_handlers_mod, 'persist_observed', side_effect=track('persist')), \
             patch.object(agy_handlers_mod, 'observe_main_deploy_hook'), \
             patch.object(agy_handlers_mod.session_hosts, 'register', return_value=sid), \
             patch.object(agy_handlers_mod.hook_bridge, 'request_policy', return_value={}), \
             patch.object(agy_handlers_mod._teams, 'root_for_worker_session', side_effect=track('root_for_worker', root_team)), \
             patch.object(agy_handlers_mod._teams, 'get_team_session', side_effect=track('get_team_session', {'workers': {}})), \
             patch.object(agy_handlers_mod._teams, 'record_worker_history', side_effect=track('record_worker_history', True)), \
             patch.object(agy_handlers_mod._teams, 'consume_worker_delta_for_desktop_hook', side_effect=track('consume_worker_delta', None)), \
             patch.object(agy_handlers_mod.cli_continuations, 'consume_unsynced_for_app', side_effect=track('consume_unsynced', None)):
            handler.handle_antigravity_hook()

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], 200)
        self.assertEqual(lock.depth, 0)
        called_labels = {label for label, _ in depths}
        self.assertIn('root_for_worker', called_labels)
        self.assertIn('record_worker_history', called_labels)
        self.assertIn('consume_unsynced', called_labels)
        for label, depth in depths:
            self.assertEqual(depth, 0, f'{label} ran while holding board.lock (depth={depth})')

    def test_record_worker_history_is_idempotent_without_sessions_rev_churn(self):
        import tempfile
        from pathlib import Path
        from tatai.core import teams

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            root = '11111111-1111-4111-8111-111111111111'
            worker = '22222222-2222-4222-8222-222222222222'
            self.assertTrue(
                teams.record_worker_history(
                    root, worker, role_id='dev', provider='antigravity',
                    native_session_id=worker, data_dir=data,
                )
            )
            conn = teams._open_db(data, write=False)
            try:
                rev1 = teams._sessions_revision(conn)
            finally:
                conn.close()
            # Repeated calls with identical metadata must not write or bump __sessions_rev__.
            for _ in range(5):
                self.assertTrue(
                    teams.record_worker_history(
                        root, worker, role_id='dev', provider='antigravity',
                        native_session_id=worker, data_dir=data,
                    )
                )
            # Also verify cold-cache DB check skips write after _invalidate_cache().
            teams._invalidate_cache()
            self.assertTrue(
                teams.record_worker_history(
                    root, worker, role_id='dev', provider='antigravity',
                    native_session_id=worker, data_dir=data,
                )
            )
            conn = teams._open_db(data, write=False)
            try:
                rev2 = teams._sessions_revision(conn)
            finally:
                conn.close()
            self.assertEqual(rev1, rev2)

    def test_session_hosts_owner_map_single_flight_deduplicates_concurrent_reloads(self):
        import tempfile
        import threading
        from pathlib import Path
        import session_hosts

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'session-hosts.sqlite3'
            orig_db = session_hosts.DB
            try:
                session_hosts.DB = db_path
                session_hosts._bump_read_cache()
                sid = session_hosts.register('antigravity', '33333333-3333-4333-8333-333333333333', '/tmp/repo')
                session_hosts._bump_read_cache()

                domain_opens = 0
                owner_opens = 0
                opens_lock = threading.Lock()
                orig_read_conn = session_hosts._read_connection
                domain_entered = threading.Event()
                domain_release = threading.Event()
                owner_entered = threading.Event()
                owner_release = threading.Event()

                def slow_read_conn(*args, **kwargs):
                    nonlocal domain_opens, owner_opens
                    is_domain = kwargs.get('mode') in {'domain-ro', 'domain-rw'}
                    with opens_lock:
                        if is_domain:
                            domain_opens += 1
                        else:
                            owner_opens += 1
                    entered = domain_entered if is_domain else owner_entered
                    release = domain_release if is_domain else owner_release
                    entered.set()
                    release.wait(timeout=5.0)
                    return orig_read_conn(*args, **kwargs)

                results = []
                errors = []
                threads = []
                with patch.object(session_hosts, '_read_connection', side_effect=slow_read_conn):
                    def worker():
                        try:
                            results.append(session_hosts.owner(sid))
                        except Exception as exc:
                            errors.append(exc)

                    for _ in range(12):
                        t = threading.Thread(target=worker)
                        t.start()
                        threads.append(t)
                    try:
                        self.assertTrue(domain_entered.wait(timeout=2.0))
                        # Queue peers behind the domain probe before allowing owner reads.
                        time.sleep(0.05)
                        with opens_lock:
                            self.assertEqual(domain_opens, 1)
                            self.assertEqual(owner_opens, 0)
                        domain_release.set()
                        self.assertTrue(owner_entered.wait(timeout=2.0))
                        # Independently queue peers behind the owner point lookup.
                        time.sleep(0.05)
                        with opens_lock:
                            self.assertEqual(domain_opens, 1)
                            self.assertEqual(owner_opens, 1)
                    finally:
                        domain_release.set()
                        owner_release.set()
                        for t in threads:
                            t.join(timeout=5.0)
                    self.assertTrue(all(not t.is_alive() for t in threads))

                self.assertEqual(errors, [])
                self.assertEqual(len(results), 12)
                self.assertEqual(domain_opens, 1, f'expected 1 domain probe, got {domain_opens}')
                self.assertEqual(owner_opens, 1, f'expected 1 owner lookup, got {owner_opens}')
                self.assertTrue(all(r['provider'] == 'antigravity' for r in results))
            finally:
                session_hosts.DB = orig_db
                session_hosts._bump_read_cache()


if __name__ == '__main__':
    unittest.main()
