from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from tatai.core import worktree
from tatai.core import worktree_queue as queue
from tatai.storage.db import open_db
from tatai.storage.schema import DB_FILENAME, SCHEMA_V1_DDL, SCHEMA_V1_NAME
from tatai.storage.stores import get_worktree_store
from tests.test_worktree_core import GitWorktreeFixture


class WorktreeQueueTests(GitWorktreeFixture):
    def enqueue(self, session_id, **kwargs):
        fields = {
            'session_id': session_id, 'repo_root': self.repo, 'host': 'codex',
            'title': session_id, 'payload': {'prompt': session_id, 'options': {'model': 'test'}},
            'waiting_for': ['existing'],
        }
        return queue.enqueue_waiter(self.store, **{**fields, **kwargs})

    def test_fifo_dirty_handoff_waiting_state_and_persistence(self):
        first, second = [self.enqueue(name) for name in ('older', 'newer')]
        self.assertEqual(self.enqueue('older', title='ignored retry'), first)
        self.assertEqual(queue.get_waiter(get_worktree_store(self.data), 'newer'), second)

        launched = []
        def launch(row):
            self.assertEqual(queue.get_waiter(self.store, row['session_id'])['status'], 'dispatching')
            self.assertEqual(row['payload']['prompt'], row['session_id'])
            launched.append(row)

        active = ['active']
        no_start = queue.dispatch_ready_waiters(
            self.store, active_main_sessions_fn=lambda _: active, launcher=launch,
        )
        self.assertEqual(no_start, [])
        self.assertEqual(queue.get_waiter(self.store, 'older')['waiting_for'], active)
        self.assertEqual(queue.get_waiter(self.store, 'older')['status'], 'waiting')

        active.clear()
        (self.repo / 'leftover').write_text('from earlier task')
        result = queue.dispatch_ready_waiters(
            self.store, active_main_sessions_fn=lambda _: active, launcher=launch,
        )
        self.assertEqual([row['session_id'] for row in result], ['older'])
        self.assertEqual(result[0]['status'], 'dispatched')
        self.assertIn('1 个文件', result[0]['dirty_warning'])
        self.assertEqual(launched[0]['dirty_warning'], result[0]['dirty_warning'])
        self.assertEqual(result[0]['waiting_for'], [])
        self.assertEqual([row['session_id'] for row in queue.list_waiters(self.store)], ['newer'])
        self.assertEqual(len(queue.list_waiters(self.store, repo_root=self.repo, active_only=False)), 2)
        active.append('older')
        self.assertEqual(queue.dispatch_ready_waiters(
            self.store, active_main_sessions_fn=lambda _: active, launcher=launch,
        ), [])
        active.clear()
        result = queue.dispatch_ready_waiters(
            self.store, active_main_sessions_fn=lambda _: active, launcher=launch,
        )
        self.assertEqual([row['session_id'] for row in result], ['newer'])

    def test_concurrent_dispatchers_launch_only_one_and_cannot_cancel_claim(self):
        self.enqueue('first')
        self.enqueue('second')
        launching = threading.Event()
        release = threading.Event()

        def launch(row):
            launching.set()
            self.assertTrue(release.wait(5))

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(queue.dispatch_ready_waiters, self.store,
                                active_main_sessions_fn=lambda _: [], launcher=launch)
            try:
                self.assertTrue(launching.wait(5))
                self.assertIsNone(queue.cancel_waiter(self.store, 'first'))
                self.assertIsNone(queue.promote_waiter_to_worktree(self.store, 'first', launch))
                competing = pool.submit(queue.dispatch_ready_waiters, get_worktree_store(self.data),
                                        active_main_sessions_fn=lambda _: [], launcher=launch)
                self.assertEqual(competing.result(timeout=5), [])
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)[0]['status'], 'dispatched')
        self.assertEqual(queue.get_waiter(self.store, 'second')['status'], 'waiting')

    def test_promote_cancel_and_launcher_failure(self):
        for name in ('promote', 'cancel', 'throw', 'rejected'):
            self.enqueue(name)
        promoted = queue.promote_waiter_to_worktree(
            self.store, 'promote',
            lambda row: self.create(session_id=row['session_id'])[0],
        )
        self.assertEqual(promoted['status'], 'promoted')
        self.assertEqual(self.store.get_worktree('promote')['status'], 'active')
        self.assertIsNone(queue.promote_waiter_to_worktree(self.store, 'promote', self.fail))

        cancelled = queue.cancel_waiter(self.store, 'cancel')
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertIsNone(queue.promote_waiter_to_worktree(self.store, 'cancel', self.fail))

        def raises_error(row):
            raise RuntimeError('startup failure')

        failed = queue.promote_waiter_to_worktree(self.store, 'throw', raises_error)
        self.assertEqual(failed['status'], 'failed')
        self.assertEqual(failed['error_message'], 'startup failure')
        result = queue.dispatch_ready_waiters(
            self.store, active_main_sessions_fn=lambda _: [],
            launcher=lambda row: {'ok': False, 'error': 'host refused'},
        )
        self.assertEqual(result[0]['status'], 'failed')
        self.assertEqual(result[0]['error_message'], 'host refused')

    def test_lost_observation_leaves_waiter_queued(self):
        self.enqueue('queued')
        def lookup(root):
            raise RuntimeError('observer unavailable')

        self.assertEqual(queue.dispatch_ready_waiters(
            self.store, active_main_sessions_fn=lookup, launcher=self.fail,
        ), [])
        row = queue.get_waiter(self.store, 'queued')
        self.assertEqual(row['status'], 'waiting')
        self.assertIsNone(row['started_at'])
        self.assertEqual(row['error_message'], 'observer unavailable')

    def test_session_becoming_active_during_dirty_check_prevents_launch(self):
        self.enqueue('queued')
        observations = iter([[], ['new-active']])
        self.assertEqual(queue.dispatch_ready_waiters(
            self.store, active_main_sessions_fn=lambda _: next(observations), launcher=self.fail,
        ), [])
        self.assertEqual(queue.get_waiter(self.store, 'queued')['waiting_for'], ['new-active'])

    def test_reconcile_wait_queue_releases_interrupted_claim_without_relaunching_it(self):
        self.enqueue('interrupted')
        second = self.enqueue('next')
        self.assertEqual(self.store.claim_waiter(self.repo)['session_id'], 'interrupted')
        self.assertIsNone(self.store.claim_waiter(self.repo))

        reopened = get_worktree_store(self.data)
        self.assertEqual(queue.reconcile_wait_queue(reopened), {'recovered': ['interrupted']})
        row = reopened.get_waiter('interrupted')
        self.assertEqual(row['status'], 'failed')
        self.assertIn('服务重启', row['error_message'])
        self.assertEqual(reopened.get_waiter('next'), second)
        self.assertEqual(queue.reconcile_wait_queue(reopened), {'recovered': []})
        self.assertEqual(reopened.claim_waiter(self.repo)['session_id'], 'next')

        worktree.reconcile_worktrees(reopened)
        self.assertEqual(reopened.get_waiter('next')['status'], 'failed')

    def test_dispatch_marks_interrupted_claim_failed_before_reraising(self):
        for stage in ('observe', 'dirty', 'launch'):
            with self.subTest(stage=stage):
                self.enqueue(stage)
                interruption = KeyboardInterrupt()

                def observe(_):
                    if stage == 'observe':
                        raise interruption
                    return []

                def launch(_):
                    if stage == 'launch':
                        raise interruption
                    self.fail('unexpected launch')

                with patch.object(queue, 'dirty_files', side_effect=interruption if stage == 'dirty' else None,
                                  return_value=[]):
                    with self.assertRaises(KeyboardInterrupt) as raised:
                        queue.dispatch_ready_waiters(self.store, active_main_sessions_fn=observe, launcher=launch)
                self.assertIs(raised.exception, interruption)
                row = self.store.get_waiter(stage)
                self.assertEqual(row['status'], 'failed')
                self.assertIn('排队唤醒中断', row['error_message'])
                self.assertEqual(queue.reconcile_wait_queue(self.store), {'recovered': []})

        self.enqueue('next')
        result = queue.dispatch_ready_waiters(self.store, active_main_sessions_fn=lambda _: [], launcher=lambda _: True)
        self.assertEqual(result[0]['session_id'], 'next')
        self.assertEqual(result[0]['status'], 'dispatched')


class SchemaMigrationTests(unittest.TestCase):
    def test_v1_storage_migrates_in_place_and_preserves_legacy_data(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            db = data / DB_FILENAME
            with sqlite3.connect(db) as conn:
                conn.executescript(SCHEMA_V1_DDL)
                conn.execute('INSERT INTO schema_migrations VALUES (?, ?, ?)', (1, SCHEMA_V1_NAME, 42))
                conn.execute('PRAGMA user_version=1')
                conn.execute(
                    """INSERT INTO observed_sessions
                       (session_id, provider, native_session_id, status, metadata_json)
                       VALUES ('old', 'codex', 'native', 'completed', '{"existing":true}')"""
                )
                conn.execute("INSERT INTO runtime_kv VALUES ('persisted', '123', 99)")

            store = get_worktree_store(data)
            self.assertEqual(store.list_worktrees(), [])
            with open_db(data, readonly=True) as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 2)
                self.assertEqual(
                    [tuple(row) for row in conn.execute('SELECT version, applied_at FROM schema_migrations ORDER BY version')][0],
                    (1, 42),
                )
                self.assertEqual(conn.execute('SELECT count(*) FROM schema_migrations').fetchone()[0], 2)
                self.assertEqual(conn.execute('SELECT metadata_json FROM observed_sessions').fetchone()[0],
                                 '{"existing":true}')
                self.assertEqual(conn.execute('SELECT value_json FROM runtime_kv').fetchone()[0], '123')
                tables = {row['name'] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertTrue({'session_worktrees', 'worktree_wait_queue', 'worktree_repo_prefs'} <= tables)

            store.set_repo_preference('/repo', 'direct_main')
            self.assertEqual(store.get_repo_preference('/repo'), 'direct_main')
            self.assertTrue(store.delete_repo_preference('/repo'))
            self.assertIsNone(store.get_repo_preference('/repo'))
