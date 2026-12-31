"""Caller integration and event-driven TRAE idle scheduling in temporary stores."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cli_continuations as cont
import session_hosts as hosts
import trae_native_transport as transport
from tatai import paths
from tatai.core import board as core_board
from tatai.hosts.codex import watch
from tatai.web import routes


class Stage2CallersTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for obj, attr, val in ((hosts, 'DB', self.root / 'session-hosts.sqlite3'),
                               (hosts, 'DATA_DIR', self.root), (paths, 'DATA_DIR', self.root)):
            p = patch.object(obj, attr, val)
            p.start()
            self.addCleanup(p.stop)
        transport._wake_event.clear()
        self.addCleanup(transport._wake_event.clear)
        hosts._bump_read_cache()
        cont._invalidate_cache()

    def patch_routes(self):
        for name, value in (
            ('board_signature', 'stable'), ('_session_list_generation', (None, None, None)),
            ('_session_list_memory_snapshot', ('memory', {}, {}, {})),
            ('_session_question_cache_state', (('questions',), False)),
            ('_installed_hosts_map', {}), ('load_ui_preferences', {}),
            ('claude_status', {}), ('antigravity_status', {}), ('relay_connected', False),
            ('codex_project_roots', {}), ('antigravity_mid_turn_bridge_ready', False)):
            p = patch.object(routes, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        for obj, attr, value in ((routes.session_hosts, 'status', {}),
                                  (routes.storage, 'get_all_session_prefs', {}),
                                  (routes.worktree, 'worktree_store', SimpleNamespace(data_dir=self.root))):
            p = patch.object(obj, attr, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def test_list_uses_revision_not_snapshot_and_ignores_unrelated_writes(self):
        with hosts.write_database(ensure_schema=cont._ensure_schema) as db:
            db.executemany('INSERT INTO cli_continuations VALUES(?,?,NULL,?,0,?,0)',
                           [(f'cold-{i}', 'codex', '[]', '[]') for i in range(2000)])
            db.execute('CREATE TABLE unrelated(id INTEGER PRIMARY KEY)')
        cont._invalidate_cache()
        self.patch_routes()
        server = SimpleNamespace(lock=threading.RLock(), sessions={}, booted_at=1)
        with patch.object(cont, 'all_continuations', side_effect=AssertionError('snapshot')), \
             patch.object(cont, 'continuations_revision', wraps=cont.continuations_revision) as revision:
            before = routes._session_list_inputs(server, False)[0]
            with closing(sqlite3.connect(hosts.DB)) as db:
                db.execute('INSERT INTO unrelated VALUES(1)')
                db.commit()
            self.assertEqual(routes._session_list_inputs(server, False)[0], before)
            root = '11111111-1111-4111-8111-111111111111'
            child = '22222222-2222-4222-8222-222222222222'
            cont.bind_child(root, 'codex', child)
            middle = routes._session_list_inputs(server, False)[0]
            self.assertNotEqual(middle, before)
            cont.record_completed_cli_turn(root, 'codex', prompt='work', summary='done')
            self.assertNotEqual(routes._session_list_inputs(server, False)[0], middle)
            self.assertEqual(revision.call_count, 4)

    def test_board_restore_queries_only_trae(self):
        class ReachedTrae(Exception):
            pass
        # Stop exactly at the caller under test, before subsequent services start.
        with patch.object(core_board.ThreadingHTTPServer, '__init__'), \
             patch.object(core_board.storage, 'ensure_migrated'), \
             patch.object(core_board.storage, 'load_created_threads', return_value={}), \
             patch.object(core_board.observed_sessions, 'read', return_value={}), \
             patch.object(core_board.Board, '_restore_observed_turn_sources'), \
             patch.object(hosts, 'observed_sessions', side_effect=ReachedTrae) as observed:
            with self.assertRaises(ReachedTrae):
                core_board.Board(('127.0.0.1', 0), None)
            observed.assert_called_once_with(provider='trae')

    def test_reconcile_queries_only_trae(self):
        server = SimpleNamespace(lock=threading.RLock(), sessions={
            'trae:one': {'provider': 'trae', 'status': 'running',
                         'updated_at': time.time(), 'last_activity_at': time.time()}})
        with patch.object(hosts, 'observed_sessions', return_value=[]) as observed, \
             patch.object(watch, '_trae_app_running', return_value=True):
            watch.reconcile_observed_status(server)
            observed.assert_called_once_with(include_prompt=False, provider='trae')

    def test_health_uses_cached_filtered_observations_without_connecting(self):
        hosts.register('trae', 'abcdef0123456789abcdef01', str(self.root))
        with patch.object(transport, 'rpc', return_value={'ready': True}):
            self.assertEqual(len(transport.health()), 1)
            with patch.object(hosts, 'observed_sessions', wraps=hosts.observed_sessions) as observed, \
                 patch.object(sqlite3, 'connect', side_effect=AssertionError('hot sqlite open')):
                result = transport.health()
                self.assertTrue(result[0]['ready'])
                observed.assert_called_once_with(False, provider='trae')

    def test_idle_interval_sequence_and_pending_reset(self):
        current = transport.WORKER_MIN_INTERVAL
        sequence = [current]
        for _ in range(5):
            current = transport._next_idle_interval(current, False)
            sequence.append(current)
        self.assertEqual(sequence, [1, 2, 4, 8, 15, 15])
        for current in sequence:
            self.assertEqual(transport._next_idle_interval(current, True), 1.0)

    def assert_immediate_wake(self, action):
        transport._wake_event.clear()
        ready = threading.Event()
        done = threading.Event()
        result = []
        def waiter():
            ready.set()
            result.append(transport._wake_event.wait(15.0))
            done.set()
        worker = threading.Thread(target=waiter, daemon=True)
        worker.start()
        self.assertTrue(ready.wait(1))
        started = time.monotonic()
        try:
            action()
            self.assertTrue(done.wait(0.19))
            self.assertLess(time.monotonic() - started, 0.2)
            self.assertEqual(result, [True])
        finally:
            transport.wake_worker()
            worker.join(1)

    def test_wake_worker_interrupts_fifteen_second_wait(self):
        self.assert_immediate_wake(transport.wake_worker)

    def test_enqueue_interrupts_fifteen_second_wait_after_commit(self):
        sid = hosts.register('trae', 'abcdef0123456789abcdef01', str(self.root))
        self.assert_immediate_wake(lambda: hosts.enqueue(sid, 'request-123456', 'work'))
        self.assertEqual(hosts.request('request-123456')['state'], 'queued')

    def test_probe_and_outcome_notify_after_commit(self):
        sid = hosts.register('trae', 'abcdef0123456789abcdef01', str(self.root))
        observations = []
        def wake():
            observations.append(hosts.request('probe-123456')['state'])
        with patch.object(transport, 'wake_worker', side_effect=wake):
            hosts.enqueue_probe(sid, 'probe-123456', 'check', 'ok')
            hosts.native_outcome('probe-123456', 'uncertain')
        self.assertEqual(observations, ['queued', 'uncertain'])

    def test_notify_does_not_import_or_start_worker(self):
        with patch.dict(sys.modules, {'trae_native_transport': None}):
            hosts._notify_trae_worker()
        with patch.dict(sys.modules, {'trae_native_transport': SimpleNamespace()}):
            hosts._notify_trae_worker()

    def test_tick_reports_observed_pending_even_if_not_deliverable(self):
        with patch.object(hosts, 'pending_native', return_value=[]) as pending:
            self.assertEqual(transport.tick(lambda _: True), 0)
            pending.assert_called_once_with()
        with patch.object(hosts, 'pending_native', return_value=[{'session_id': 'one'}]), \
             patch.object(hosts, 'owner', return_value={'cwd': None}):
            self.assertEqual(transport.tick(lambda _: True), 1)

    def test_worker_waits_with_backoff_and_resets_on_event(self):
        class StopWorker(BaseException):
            pass
        waits = []
        def wait(interval):
            waits.append(interval)
            if len(waits) == 5:
                raise StopWorker()
            return len(waits) == 3
        with patch.object(transport, '_worker_started', False), \
             patch.object(transport.threading, 'Thread') as thread, \
             patch.object(transport, 'tick', side_effect=[0, 0, 0, 0, 2]) as tick, \
             patch.object(transport, '_wake_event') as event:
            event.wait.side_effect = wait
            transport.start_worker(lambda _: True)
            transport.start_worker(lambda _: True)
            thread.assert_called_once()
            run = thread.call_args.kwargs['target']
            with self.assertRaises(StopWorker):
                run()
            self.assertEqual(waits, [2, 4, 8, 2, 1])
            event.clear.assert_called_once_with()
            self.assertEqual(tick.call_count, 5)


if __name__ == '__main__':
    unittest.main()
