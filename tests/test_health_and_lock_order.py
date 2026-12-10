"""Regression tests for the board lock, Worktree snapshots and runtime health."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import http.client
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths, storage
from tatai.core import board as core_board, events, teams, transcripts, worktree_integrator
from tatai.storage import wal_keeper
from tatai.web import handler, routes, summary
from tatai.web.handlers import followups, worktree as worktree_handlers


class _TrackingRLock:
    def __init__(self, *, reentrant=True):
        self._reentrant = reentrant
        self._lock = threading.RLock() if reentrant else threading.Lock()
        self._owner = threading.local()

    @property
    def depth(self):
        return getattr(self._owner, 'depth', 0)

    def _is_owned(self):
        return bool(self.depth)

    def acquire(self, blocking=True, timeout=-1):
        if not self._reentrant and self.depth:
            raise AssertionError('Reacquired a non-reentrant board.lock')
        ok = self._lock.acquire(blocking, timeout)
        if ok:
            self._owner.depth = self.depth + 1
        return ok

    def release(self):
        self._owner.depth = self.depth - 1
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


class HealthAndLockOrderTests(unittest.TestCase):
    def test_get_health_returns_200_when_board_lock_is_available(self):
        sent = []
        server = SimpleNamespace(
            lock=threading.RLock(),
            booted_at=100.0,
            observed_since=101.0,
        )
        handler = SimpleNamespace(
            path='/health?scope=runtime',
            server=server,
            send_json=lambda code, body: sent.append((code, body)),
        )
        with patch.object(routes, 'RUNTIME', {'pid': 12345}):
            routes.get_health(handler, '/health', None)
        self.assertEqual(len(sent), 1)
        code, body = sent[0]
        self.assertEqual(code, 200)
        self.assertEqual(body['booted_at'], 100.0)
        # Ensure lock was released after probing
        self.assertTrue(server.lock.acquire(blocking=False))
        server.lock.release()

    def test_get_health_returns_503_and_dumps_when_board_lock_is_blocked(self):
        lock = threading.RLock()
        held = threading.Event()
        release = threading.Event()

        def hold():
            with lock:
                held.set()
                release.wait(timeout=5.0)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.assertTrue(held.wait(timeout=2.0))
        sent = []
        server = SimpleNamespace(lock=lock, booted_at=100.0, observed_since=101.0)
        handler = SimpleNamespace(
            path='/health?scope=runtime',
            server=server,
            send_json=lambda code, body: sent.append((code, body)),
        )
        runtime = {'pid': 12345, 'root': '/tower', 'data_dir': '/state', 'version': 'test'}
        try:
            self.assertEqual(routes.HEALTH_LOCK_TIMEOUT, 2.0)
            self.assertEqual(routes._HEALTH_DUMP_INTERVAL, 30.0)
            with patch.object(routes, 'RUNTIME', runtime), \
                 patch.object(routes, 'HEALTH_LOCK_TIMEOUT', 0.05), \
                 patch.object(routes, '_last_health_dump_at', time.monotonic() - 31), \
                 patch.object(routes.faulthandler, 'dump_traceback') as dump_mock:
                routes.get_health(handler, '/health', None)
                routes.get_health(handler, '/health', None)
        finally:
            release.set()
            holder.join(timeout=2.0)

        expected = (503, {'error': 'board_lock_timeout', 'service': routes.identity.SERVICE,
                          'pid': runtime['pid'], 'runtime': runtime})
        self.assertEqual(sent, [expected, expected])
        self.assertIsNot(sent[0][1]['runtime'], runtime)
        dump_mock.assert_called_once_with(file=sys.stderr, all_threads=True)

    def test_run_auto_merge_reads_deploy_handoff_outside_board_lock(self):
        lock = _TrackingRLock()
        observed_lock_depths = []
        updated_metas = []

        record = {
            'session_id': 'wt-1',
            'repo_root': '/tmp/repo',
            'worktree_path': '/tmp/repo-wt',
            'branch_name': 'tower/wt-1',
            'host': 'codex',
            'channel': 'cli',
            'meta': {'auto_merge_armed_at': 100.0},
        }
        job = {
            'job_id': 'job-1',
            'repo_root': '/tmp/repo',
            'target_branch': 'main',
            'turn_key': 'turn-1',
            'deploy_requested': False,
            'deploy_summary': None,
            'head_commit': 'abc',
            'conflict_attempts': 0,
            'blocked_at': None,
            'meta': {},
            'state': 'merging',
        }
        lease = {'repo_root': '/tmp/repo', 'holder_kind': 'auto_merge', 'holder_id': 'job-1', 'acquired_at': 100.0}

        class FakeStore:
            def get_worktree(self, sid):
                return record

            def get_repo_lease(self, root):
                return lease

            def renew_repo_lease(self, *args, **kwargs):
                return True

            def release_repo_lease(self, *args, **kwargs):
                return True

            def update_worktree_meta(self, sid, patch_dict):
                updated_metas.append((sid, patch_dict))
                record['meta'].update(patch_dict)
                return record

            def list_worktrees(self, repo_root=None):
                return [record]

        board = SimpleNamespace(
            lock=lock,
            sessions={'sid-1': {'status': 'completed', 'cwd': '/tmp/repo-wt'}},
            followups={},
            bump_event_seq=lambda: None,
        )

        def fake_latest_handoff(b, sid, armed_at):
            observed_lock_depths.append(b.lock.depth)
            self.assertFalse(worktree_handlers._auto_merge_metadata_lock(b)._is_owned())
            return 'Deploy summary from transcript'

        def transition(*args, **kwargs):
            self.assertEqual(lock.depth, 0)
            self.assertTrue(worktree_handlers._auto_merge_metadata_lock(board)._is_owned())
            return {**job, 'state': 'merged'}

        merge_result = {
            'state': 'merged',
            'target_branch': 'main',
            'head_commit': 'def456',
            'merged_commit': 'def456',
            'message': 'merged',
        }

        with patch.object(worktree_handlers, '_latest_deploy_handoff', side_effect=fake_latest_handoff), \
             patch.object(worktree_handlers, '_transition_integration_job', side_effect=transition), \
             patch.object(worktree_handlers, '_queue_deploy_handoff', return_value=False), \
             patch.object(worktree_handlers.worktree, 'auto_merge_worktree', return_value=merge_result), \
             patch.object(worktree_handlers.worktree_integrator, 'record_merge_event'), \
             patch.object(worktree_handlers.worktree_integrator, 'dispatch_deployments'):
            worktree_handlers._run_auto_merge(board, 'sid-1', record, FakeStore(), job, lease)

        self.assertEqual(observed_lock_depths, [0])
        self.assertTrue(updated_metas)
        self.assertEqual(
            updated_metas[0][1]['deferred_deploy']['deploy_summary'],
            'Deploy summary from transcript',
        )


class BoardStorageLockTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name).resolve()
        self.addCleanup(wal_keeper.close_wal_keeper, self.data)
        patches = ExitStack()
        self.addCleanup(patches.close)
        for name, value in {
            'DATA_DIR': self.data,
            'READ_MARKERS_FILE': self.data / 'read-markers.json',
            'ARCHIVED_FILE': self.data / 'archived.json',
        }.items():
            patches.enter_context(patch.object(paths, name, value))
        self.board = core_board.Board(('127.0.0.1', 0), handler.Handler)
        self.addCleanup(self.board.server_close)
        self.runtime_lock = self.board.lock
        self.board.lock = _TrackingRLock()
        self.store = self.board.worktree_store
        self.sid = '00000000-0000-4000-8000-000000000001'
        self.child = '00000000-0000-4000-8000-000000000002'
        self.board.sessions.update({
            sid: {'session_id': sid, 'provider': 'claude', 'status': 'completed', 'title': 'Test session',
                  'updated_at': 10, 'last_activity_at': 10, 'app_unread': True, 'created_by_board': True}
            for sid in (self.sid, self.child)
        })
        self.repo = str(self.data / 'repo')

    def create_worktree(self, **meta):
        return self.store.create_worktree(
            self.sid, repo_root=self.repo, worktree_path=str(self.data / 'checkout'),
            branch_name='tower/tests', base_ref='main', base_commit='baseline', host='claude', channel='cli',
            status='active', managed_by_tower=True, meta=meta,
        )

    def test_hot_paths_access_sqlite_with_board_lock_released(self):
        self.create_worktree(deploy_handoff={'deploy_session_id': self.child, 'state': 'started', 'at': 10})
        worktree_integrator.ensure_repo_integrator(self.store, self.repo)
        calls = []
        connect = sqlite3.connect

        def checked(fn):
            def call(*args, **kwargs):
                self.assertEqual(self.board.lock.depth, 0, fn.__name__)
                calls.append(fn.__name__)
                return fn(*args, **kwargs)
            return call

        operations = (
            ('board_signature', lambda: events.board_signature(self.board, transcript_snapshot={})),
            ('build_summary', lambda: summary.build_summary(self.board)),
            ('build_service_activity', lambda: summary.build_service_activity(self.board)),
            ('_session_summary_rows', lambda: routes._session_summary_rows(self.board, is_local=True)),
            ('dispatch_ready_worktree_auto_merges', lambda: worktree_handlers.dispatch_ready_worktree_auto_merges(self.board)),
            ('integrator_session_views', lambda: worktree_integrator.integrator_session_views(self.board)),
            ('mark_deploy_children_read', lambda: worktree_handlers.mark_deploy_children_read(self.board, self.sid)),
            ('arm_worktree_auto_merge', lambda: worktree_handlers.arm_worktree_auto_merge(self.board, self.sid)),
            ('mark_read', lambda: self.board.mark_read(self.sid)),
            ('advance_read_marker', lambda: self.board.advance_read_marker(
                self.sid, self.board.read_markers.get(self.sid, 0) + 10,
            )),
            ('set_archived', lambda: self.board.set_archived(self.sid, True)),
        )
        with ExitStack() as patches:
            patches.enter_context(patch.object(sqlite3, 'connect', side_effect=checked(connect)))
            for fn in ('is_team_session', 'root_for_worker_session', 'resolve_single_model_target'):
                patches.enter_context(patch.object(teams, fn, side_effect=checked(getattr(teams, fn))))
            for name, run in operations:
                with self.subTest(path=name):
                    self.board.__dict__.pop('_worktree_snapshot_cache', None)
                    calls.clear()
                    run()
                    self.assertIn('connect', calls)

    def test_deployment_views_and_interrupt_use_non_reentrant_lock(self):
        self.create_worktree(deploy_handoff={'deploy_session_id': self.child, 'state': 'started', 'at': 10})
        self.board.sessions[self.child]['status'] = 'running'
        self.board.lock = _TrackingRLock(reentrant=False)
        connect = sqlite3.connect

        def check_connect(*args, **kwargs):
            self.assertEqual(self.board.lock.depth, 0)
            return connect(*args, **kwargs)

        stopped = []
        request = SimpleNamespace(server=self.board, handle_claude_stop=stopped.append)
        with patch.object(sqlite3, 'connect', side_effect=check_connect), \
             patch.object(transcripts, '_read_session_transcript', return_value={'messages': [], 'revision': 0}), \
             patch.object(followups.session_hosts, 'owner', return_value={'provider': 'claude'}):
            self.assertTrue(routes._session_summary_rows(self.board, is_local=True))
            events.board_signature(self.board, transcript_snapshot={})
            summary.build_summary(self.board)
            events.content_stamp(self.board, self.board.sessions[self.sid])
            transcripts.read_transcript(self.board, self.sid)
            worktree_handlers.mark_deploy_children_read(self.board, self.sid)
            followups.FollowupHandlers.handle_interrupt(request, self.sid)
        self.assertEqual(stopped, [self.child])

    def test_pending_deploy_checks_main_checkout_outside_board_lock(self):
        self.create_worktree()
        worktree_integrator.ensure_repo_integrator(self.store, self.repo)
        self.store.update_repo_integrator(self.repo, meta={'manual_request': {'kind': 'deploy'}})

        def dirty_files(root):
            self.assertEqual(self.board.lock.depth, 0)
            self.assertEqual(root, self.repo)
            return {'count': 1, 'files': ['dirty.py']}

        git = worktree_integrator.worktree
        with patch.object(git, '_ongoing_git_operation', return_value=None), \
             patch.object(git, 'dirty_file_summary', side_effect=dirty_files) as probe:
            views = worktree_integrator.integrator_session_views(self.board)
            self.assertEqual(views[0]['integrator']['queue_blocker']['reason'], 'main_repo_dirty')
            signature = events.board_signature(self.board)
            with patch.object(sqlite3, 'connect', side_effect=AssertionError('idle signature reopened SQLite')):
                self.assertEqual(events.board_signature(self.board), signature)
        self.assertEqual(probe.call_count, 3)

    def test_runtime_health_responds_while_hot_path_waits_for_storage(self):
        self.create_worktree()
        runtime = {'pid': 12345, 'root': '/tower', 'data_dir': str(self.data)}
        runtime_patch = patch.object(routes, 'RUNTIME', runtime)
        runtime_patch.start()
        self.addCleanup(runtime_patch.stop)
        serving = threading.Thread(target=self.board.serve_forever, daemon=True)
        serving.start()
        self.addCleanup(serving.join, 2)
        self.addCleanup(self.board.shutdown)
        operations = (
            (events.board_signature, 'read_snapshot'),
            (summary.build_summary, 'read_snapshot'),
            (worktree_handlers.dispatch_ready_worktree_auto_merges, 'list_repo_integrators'),
        )
        for run, method in operations:
            with self.subTest(path=run.__name__):
                self.board.__dict__.pop('_worktree_snapshot_cache', None)
                entered, release = threading.Event(), threading.Event()
                original = getattr(self.store, method)

                def slow_read(*args, **kwargs):
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError('storage read was never released')
                    return original(*args, **kwargs)

                with patch.object(self.store, method, side_effect=slow_read), \
                     patch.object(routes, 'HEALTH_LOCK_TIMEOUT', 0.08), \
                     patch.object(routes.faulthandler, 'dump_traceback') as dump, \
                     ThreadPoolExecutor(2) as pool:
                    future = pool.submit(run, self.board)
                    try:
                        self.assertTrue(entered.wait(2))
                        started = time.monotonic()
                        with closing(http.client.HTTPConnection('127.0.0.1', self.board.server_address[1], timeout=1)) as conn:
                            conn.request('GET', '/health?scope=runtime')
                            response = conn.getresponse()
                            self.assertEqual(response.status, 200)
                            self.assertEqual(json.load(response)['runtime'], runtime)
                        self.assertLess(time.monotonic() - started, 0.25)
                        self.assertFalse(future.done())
                        dump.assert_not_called()
                        if run is worktree_handlers.dispatch_ready_worktree_auto_merges:
                            self.assertIsNone(pool.submit(run, self.board).result(timeout=0.25))
                    finally:
                        release.set()
                    future.result(timeout=2)

    def test_worktree_snapshot_refreshes_only_for_relevant_writes_and_expiry(self):
        self.create_worktree()
        worktree_integrator.ensure_repo_integrator(self.store, self.repo)
        with patch.object(self.store, 'read_snapshot', wraps=self.store.read_snapshot) as read:
            def view():
                records, _, _, integrators, _ = events.worktree_view_inputs(self.board)
                return records[0]['meta'], integrators[0]['integrator']['repo_lease']

            self.assertEqual(view(), ({}, None))
            storage.save_read_marker(self.data, self.sid, 20)
            self.assertTrue(storage.save_usage_snapshot(
                self.data, 'claude', {'sampledAt': 20, 'windows': [{'remainingPercent': 50}]},
            ))
            self.assertEqual(view(), ({}, None))
            self.assertEqual(read.call_count, 1)

            self.store.update_worktree_meta(self.sid, {'local': True})
            self.assertEqual(view(), ({'local': True}, None))
            self.assertEqual(read.call_count, 2)
            subprocess.run([
                sys.executable, '-B', '-c',
                'import sqlite3, sys; '
                'conn = sqlite3.connect(sys.argv[1]); '
                'conn.execute("UPDATE session_worktrees SET meta_json=? WHERE session_id=?", '
                '(sys.argv[2], sys.argv[3])); conn.commit(); conn.close()',
                str(storage.db_path(self.data)), json.dumps({'external': True}), self.sid,
            ], check=True, timeout=5)
            self.assertEqual(view(), ({'external': True}, None))
            self.assertEqual(read.call_count, 3)

            now = time.time()
            lease = self.store.acquire_repo_lease(self.repo, holder_kind='merge', holder_id='lease', lease_ttl=60)
            self.assertEqual(view(), ({'external': True}, lease))
            self.assertEqual(read.call_count, 4)
            with patch.object(time, 'time', return_value=now + 61):
                self.assertEqual(view(), ({'external': True}, None))
                self.assertEqual(view(), ({'external': True}, None))
            self.assertEqual(read.call_count, 5)

    def test_read_does_not_clear_reply_arriving_during_persistence(self):
        real_save = storage.stores.save_read_marker

        def save(*args, **kwargs):
            with self.board.lock:
                self.board.sessions[self.sid].update(turn_id='new', last_activity_at=20, app_unread=True)
            return real_save(*args, **kwargs)

        with patch.object(core_board.storage, 'save_read_marker', side_effect=save):
            self.assertTrue(self.board.mark_read(self.sid))
        self.assertEqual(self.board.read_markers[self.sid], 10)
        self.assertTrue(self.board.sessions[self.sid]['app_unread'])

    def test_archive_expires_if_new_activity_arrives_during_persistence(self):
        real_save = core_board.storage.set_archived_session

        def save(*args, **kwargs):
            archived_at = args[2]
            with self.board.lock:
                self.board.sessions[self.sid].update(last_activity_at=archived_at + 1, updated_at=archived_at + 1)
            return real_save(*args, **kwargs)

        with patch.object(core_board.storage, 'set_archived_session', side_effect=save):
            self.assertTrue(self.board.set_archived(self.sid, True))
        self.assertNotIn(self.sid, self.board.archived_sessions)
        self.assertNotIn(self.sid, storage.stores.load_archived_sessions(self.data))

    def test_failed_write_leaves_read_and_archive_memory_unchanged(self):
        seq = self.board.event_seq
        for api, run in (
            ('save_read_marker', lambda: self.board.mark_read(self.sid)),
            ('save_read_marker', lambda: self.board.advance_read_marker(self.sid, 20)),
            ('set_archived_session', lambda: self.board.set_archived(self.sid, True)),
        ):
            with self.subTest(api=api), patch.object(core_board.storage, api, side_effect=sqlite3.OperationalError), \
                 self.assertRaises(sqlite3.OperationalError):
                run()
        self.assertNotIn(self.sid, self.board.read_markers)
        self.assertTrue(self.board.sessions[self.sid]['app_unread'])
        self.assertNotIn(self.sid, self.board.archived_sessions)
        self.assertEqual(self.board.event_seq, seq)

    def test_followup_unarchive_under_board_lock_is_flushed_by_event_watcher(self):
        self.assertTrue(self.board.set_archived(self.sid, True))
        with self.board.lock, patch.object(sqlite3, 'connect', side_effect=AssertionError('SQLite under board.lock')):
            self.assertTrue(self.board.set_archived(self.sid, False))
            self.assertNotIn(self.sid, self.board.archived_sessions)

        real_truncate = wal_keeper.maybe_truncate_wal

        def truncate(path):
            self.assertEqual(self.board.lock.depth, 0)
            return real_truncate(path)

        with patch.object(wal_keeper, 'maybe_truncate_wal', side_effect=truncate) as truncate_mock:
            events.watch_board_events(self.board, rounds=1)
        truncate_mock.assert_called_once_with(storage.db_path(self.data))
        self.assertNotIn(self.sid, storage.stores.load_archived_sessions(self.data))

    def test_followup_admission_arms_worktree_after_releasing_board_lock(self):
        record = self.create_worktree()
        self.board.lock = self.runtime_lock
        connect = sqlite3.connect

        def check_connect(*args, **kwargs):
            self.assertFalse(self.board.lock._is_owned())
            return connect(*args, **kwargs)

        with patch.object(sqlite3, 'connect', side_effect=check_connect) as probe:
            with self.board.lock:
                with self.board.lock:
                    worktree_handlers.arm_worktree_auto_merge(self.board, self.sid, record=record, request_id='new-turn')
                    self.board.record_followup_request(self.sid, 'new-turn')
                probe.assert_not_called()
            probe.assert_called()
        self.assertEqual(self.store.get_worktree(self.sid)['meta']['auto_merge_request_id'], 'new-turn')
        self.assertIn(f'{self.sid}:new-turn', storage.load_followup_requests(self.data))

    def test_created_thread_settlement_does_not_overwrite_a_newer_turn(self):
        self.board.lock = self.runtime_lock
        self.board.sessions[self.sid].update(status='running', updated_at=10)
        self.board.save_created_threads()
        settlement = {'status': 'completed', 'updated_at': 20}
        with patch.object(storage, 'open_db', side_effect=sqlite3.OperationalError), \
             self.assertLogs(core_board.__name__, level='WARNING'):
            with self.board.lock:
                self.assertTrue(self.board.reconcile_created_team_thread(self.sid, settlement, stale_only=True))
        self.board.sessions[self.sid].update(status='running', updated_at=30)
        self.board.save_created_threads()
        self.board.flush_deferred_created_thread_settlements()
        persisted = storage.load_created_threads(self.data)[self.sid]
        self.assertEqual((persisted['status'], persisted['updated_at']), ('running', 30))

    def test_failed_created_thread_settlement_retries_without_stopping_other_callbacks(self):
        self.board.lock = self.runtime_lock
        self.board.save_created_threads()
        reconcile = self.board.reconcile_created_team_thread
        after = threading.Event()

        def intermittent_failure(sid, *args, **kwargs):
            if sid == self.sid and not self.board.lock._is_owned():
                raise sqlite3.OperationalError('database is locked')
            return reconcile(sid, *args, **kwargs)

        settlement = {'status': 'stopped', 'updated_at': 20}
        with patch.object(self.board, 'reconcile_created_team_thread', side_effect=intermittent_failure), \
             self.assertLogs(core_board.__name__, level='WARNING'):
            with self.board.lock:
                for sid in (self.sid, self.child):
                    self.board.reconcile_created_team_thread(sid, settlement)
                self.board.lock.after_release(after.set)
        self.assertTrue(after.is_set())
        self.assertEqual(set(self.board._deferred_created_thread_settlements), {self.sid})
        self.assertEqual(storage.load_created_threads(self.data)[self.child]['status'], 'stopped')

        events.watch_board_events(self.board, rounds=1)
        self.assertEqual(storage.load_created_threads(self.data)[self.sid]['status'], 'stopped')
        self.assertFalse(self.board._deferred_created_thread_settlements)

    def test_plain_rlock_persists_settlement_and_auto_merge_arm_synchronously(self):
        self.board.lock = threading.RLock()
        self.board.save_created_threads()
        record = self.create_worktree()
        with self.board.lock:
            self.assertTrue(self.board.reconcile_created_team_thread(
                self.sid, {'status': 'stopped', 'updated_at': 20},
            ))
            worktree_handlers.arm_worktree_auto_merge(self.board, self.sid, record=record, request_id='turn')
            self.assertEqual(storage.load_created_threads(self.data)[self.sid]['status'], 'stopped')
            self.assertEqual(self.store.get_worktree(self.sid)['meta']['auto_merge_request_id'], 'turn')
        self.assertFalse(self.board._deferred_auto_merge_arms)

    def test_failed_deferred_arm_is_removed_without_being_retried(self):
        record = self.create_worktree()
        self.board.lock = self.runtime_lock
        with patch.object(worktree_handlers, '_apply_auto_merge_arm', side_effect=sqlite3.OperationalError) as arm:
            with self.assertRaises(sqlite3.OperationalError), self.board.lock:
                worktree_handlers.arm_worktree_auto_merge(self.board, self.sid, record=record, request_id='failed')
            worktree_handlers._flush_deferred_auto_merge_arms(self.board)
            arm.assert_called_once()
        self.assertNotIn(self.sid, self.board._deferred_auto_merge_arms)
        self.assertFalse(self.store.get_worktree(self.sid)['meta'].get('auto_merge_armed'))

    def assert_arm_waits_for_metadata_update(self, run, entered, release):
        lock = worktree_handlers._auto_merge_metadata_lock(self.board)
        arm_started = threading.Event()

        def arm():
            arm_started.set()
            return worktree_handlers.arm_worktree_auto_merge(self.board, self.sid, request_id='next-turn')

        with ThreadPoolExecutor(max_workers=2) as pool:
            update = pool.submit(run)
            try:
                self.assertTrue(entered.wait(5))
                available = lock.acquire(blocking=False)
                if available:
                    lock.release()
                self.assertFalse(available, 'metadata boundary must exclude a concurrent arm')
                next_turn = pool.submit(arm)
                self.assertTrue(arm_started.wait(5))
                self.assertFalse(next_turn.done())
            finally:
                release.set()
            update.result(timeout=5)
            next_turn.result(timeout=5)
        current = self.store.get_worktree(self.sid)['meta']
        self.assertTrue(current['auto_merge_armed'])
        self.assertEqual(current['auto_merge_request_id'], 'next-turn')

    def test_observer_flushes_and_reads_the_armed_turn_before_a_concurrent_arm(self):
        stale = self.create_worktree(auto_merge_armed=True, auto_merge_request_id='stale')
        self.board._deferred_auto_merge_arms[self.sid] = {
            'record': stale, 'prompt': None, 'internal': False, 'request_id': 'admitted',
        }
        entered, release = threading.Event(), threading.Event()

        def classify(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return 'completed', None

        with patch.object(worktree_handlers, '_classify_auto_merge_turn', side_effect=classify):
            self.assert_arm_waits_for_metadata_update(
                lambda: worktree_handlers._observe_integration_turn(self.board, self.store, stale, True, {}),
                entered, release,
            )
        self.assertEqual(self.store.get_latest_integration_job(self.sid)['turn_key'], 'request:admitted')
        self.assertFalse(self.board._deferred_auto_merge_arms)

    def test_merge_settles_under_the_same_lock_as_a_concurrent_arm(self):
        record = self.create_worktree()
        record = worktree_handlers.arm_worktree_auto_merge(self.board, self.sid, record=record, request_id='merging')
        job = worktree_handlers._create_turn_integration(self.store, record)
        job = worktree_handlers._transition_integration_job(self.store, record, job, 'merging')
        lease = self.store.acquire_repo_lease(self.repo, holder_kind='merge', holder_id=job['job_id'])
        entered, release = threading.Event(), threading.Event()
        get_lease = self.store.get_repo_lease

        def read_lease(root):
            entered.set()
            self.assertTrue(release.wait(10))
            return get_lease(root)

        result = {'state': 'merged', 'target_branch': 'main', 'merged_commit': 'merged-head'}
        lock = worktree_handlers._auto_merge_metadata_lock(self.board)

        def dispatch(*args, **kwargs):
            self.assertFalse(lock._is_owned())

        with patch.object(self.store, 'get_repo_lease', side_effect=read_lease), \
             patch.object(worktree_handlers.worktree, 'auto_merge_worktree', return_value=result), \
             patch.object(worktree_handlers, '_read_agent_deploy_handoff', return_value=''), \
             patch.object(worktree_integrator, 'record_merge_event'), \
             patch.object(worktree_integrator, 'dispatch_deployments', side_effect=dispatch) as dispatch_mock:
            self.assert_arm_waits_for_metadata_update(
                lambda: worktree_handlers._run_auto_merge(self.board, self.sid, record, self.store, job, lease),
                entered, release,
            )
            dispatch_mock.assert_called_once()
        self.assertEqual(self.store.get_integration_job(job['job_id'])['state'], 'merged')

    def test_new_conflict_alert_survives_read_of_old_guard(self):
        guard = {'job_id': 'old', 'started_at': 10, 'active': True, 'alert_unread': True,
                 'baseline': {'app_unread': True, 'last_activity_at': 10}}
        record = self.create_worktree(conflict_activity_guard=guard)
        new_guard = {**guard, 'job_id': 'new'}
        self.store.update_worktree_meta(self.sid, {'conflict_activity_guard': new_guard})
        with patch.object(worktree_handlers, 'conflict_records', return_value={self.sid: record}):
            self.assertEqual(worktree_handlers.mark_conflict_guard_read(self.board, self.sid), 10)
        self.assertEqual(self.store.get_worktree(self.sid)['meta']['conflict_activity_guard'], new_guard)


if __name__ == '__main__':
    unittest.main()
