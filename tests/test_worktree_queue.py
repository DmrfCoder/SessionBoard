from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import worktree
from tatai.core import worktree_queue as queue
from tatai.core.dispatch import dispatch_ready_worktree_waiters
from tatai.storage.db import open_db
from tatai.storage.schema import DB_FILENAME, SCHEMA_V1_DDL, SCHEMA_V1_NAME
from tatai.storage.stores import get_worktree_store
from tatai.web.handlers import worktree as orchestration
from tests.test_worktree_core import GitWorktreeFixture


class WorktreeQueueTests(GitWorktreeFixture):
    def enqueue(self, session_id, **kwargs):
        fields = {
            'session_id': session_id, 'repo_root': self.repo, 'host': 'codex',
            'title': session_id, 'payload': {'prompt': session_id, 'options': {'model': 'test'}},
            'waiting_for': ['existing'],
        }
        return queue.enqueue_waiter(self.store, **{**fields, **kwargs})

    def board(self):
        return SimpleNamespace(lock=threading.RLock(), worktree_store=self.store, sessions={},
                               followups={}, pending_cli_followups={}, bump_event_seq=Mock())

    def session_checkout(self, board, sid):
        row, checkout = self.create(sid)
        board.sessions[sid] = {'session_id': sid, 'cwd': str(checkout), 'status': 'completed'}
        (checkout / f'{sid}.txt').write_text(sid)
        orchestration.arm_worktree_auto_merge(board, sid)
        return row

    def dispatch(self, board):
        outcomes = dispatch_ready_worktree_waiters(board)
        for worker in threading.enumerate():
            if worker.name.startswith('worktree-auto-merge-'):
                worker.join(10)
                self.assertFalse(worker.is_alive())
        return outcomes

    def test_busy_merges_retry_in_order_before_waiting_new_sessions(self):
        board = self.board()
        root = str(self.repo)
        peer_ids = ('main', 'next', 'third', 'fourth')
        for peer in peer_ids:
            board.sessions[peer] = {'session_id': peer, 'cwd': root, 'status': 'running', 'title': peer}
        board.sessions['main']['title'] = '  主干\n\t部署 ' + 'x' * 100
        first = self.session_checkout(board, 'first-auto-merge')
        second = self.session_checkout(board, 'second-auto-merge')
        waiter = self.enqueue('new-session')
        with patch.object(orchestration, 'launch_waiter', return_value={'ok': True}) as launch:
            self.dispatch(board)
            self.dispatch(board)
            first_queued = self.store.get_worktree(first['session_id'])['meta']['auto_merge']
            second_queued = self.store.get_worktree(second['session_id'])['meta']['auto_merge']
            self.assertEqual([first_queued['state'], second_queued['state']], ['queued', 'queued'])
            self.assertLess(first_queued['queued_at'], second_queued['queued_at'])
            peers = first_queued['busy_sessions']
            self.assertEqual([peer['session_id'] for peer in peers], list(peer_ids[:3]))
            self.assertEqual(peers[0], {
                'session_id': 'main', 'title': '主干 部署 ' + 'x' * 89 + '…', 'status': 'running',
            })
            self.assertIn(peers[0]['title'], first_queued['message'])
            for _ in range(3):
                self.dispatch(board)
            self.assertEqual(self.store.get_worktree(first['session_id'])['meta']['auto_merge']['retry_count'], 0)

            board.sessions['main']['status'] = 'completed'
            self.dispatch(board)
            updated = self.store.get_worktree(first['session_id'])['meta']['auto_merge']
            self.assertEqual(updated['at'], first_queued['at'])
            self.assertEqual(updated['busy_sessions'][0]['session_id'], 'next')
            self.assertTrue(updated['message'].endswith('（占用会话「next」）'))
            self.assertNotIn(peers[0]['title'], updated['message'])
            for peer in peer_ids[1:]:
                board.sessions[peer]['status'] = 'completed'
            self.dispatch(board)
            launch.assert_not_called()
            self.assertTrue((self.repo / 'first-auto-merge.txt').exists())
            self.assertFalse((self.repo / 'second-auto-merge.txt').exists())
            self.assertEqual(self.store.get_waiter(waiter['session_id'])['status'], 'waiting')
            self.dispatch(board)
            self.dispatch(board)
            launch.assert_called_once()
            self.assertTrue((self.repo / 'second-auto-merge.txt').exists())
        self.assertEqual(self.store.get_waiter(waiter['session_id'])['status'], 'dispatched')

    def test_busy_retry_limit_only_counts_attempts_that_race_with_main(self):
        board = self.board()
        sid = self.session_checkout(board, 'busy-race')['session_id']
        # Selection observes an idle main checkout. Git preflight sees a newly running task.
        peer = {'session_id': 'racer', 'title': '临时占用', 'status': 'running'}
        with patch.object(orchestration, 'active_main_sessions', return_value=[peer]) as lookup:
            self.dispatch(board)
            for retry in range(orchestration.MAX_AUTO_MERGE_BUSY_RETRIES):
                previous = self.store.get_worktree(sid)['meta']['auto_merge']
                self.assertEqual((previous['state'], previous['retry_count']), ('queued', retry))
                self.dispatch(board)
            self.dispatch(board)
        lookup.assert_any_call(board, self.store.get_worktree(sid)['repo_root'], exclude_session_id=sid)
        state = self.store.get_worktree(sid)['meta']['auto_merge']
        self.assertEqual((state['state'], state['retry_count']), ('blocked', orchestration.MAX_AUTO_MERGE_BUSY_RETRIES))
        self.assertEqual(state['max_retries'], orchestration.MAX_AUTO_MERGE_BUSY_RETRIES)
        self.assertEqual(state['busy_sessions'], [peer])
        self.assertIn(peer['title'], state['message'])
        self.assertFalse(self.store.get_worktree(sid)['meta']['auto_merge_armed'])
        self.assertFalse((self.repo / 'busy-race.txt').exists())

    def test_restart_restores_merge_queue_and_blocks_interrupted_conflict_resolution(self):
        board = self.board()
        sid = self.session_checkout(board, 'recover-merging')['session_id']
        repair = self.session_checkout(board, 'recover-conflict')['session_id']
        queued_at = 321.0
        merging = {'state': 'merging', 'target_branch': 'main', 'queued_at': queued_at, 'retry_count': 2}
        self.store.update_worktree_meta(sid, {'auto_merge': merging})
        self.store.update_worktree_meta(repair, {'auto_merge': {'state': 'resolving_conflict', 'attempt': 1}})
        restored = self.board()
        restored.sessions.update(board.sessions)
        worktree.reconcile_worktrees(self.store)
        orchestration.reconcile_worktree_dispatch(restored, {sid: merging})
        queued = self.store.get_worktree(sid)['meta']['auto_merge']
        self.assertEqual((queued['state'], queued['queued_at'], queued['retry_count']), ('queued', queued_at, 2))
        self.assertEqual(queued['max_retries'], orchestration.MAX_AUTO_MERGE_BUSY_RETRIES)
        self.assertEqual(self.store.get_worktree(repair)['meta']['auto_merge']['state'], 'blocked')
        self.dispatch(restored)
        self.assertEqual(self.store.get_worktree(sid)['meta']['auto_merge']['state'], 'merged')
        self.assertFalse((self.repo / 'recover-conflict.txt').exists())

    def test_new_followup_exits_queue_and_gets_a_fresh_retry_budget(self):
        board = self.board()
        sid = self.session_checkout(board, 'new-followup')['session_id']
        peer = {'session_id': 'main', 'cwd': str(self.repo), 'status': 'running'}
        board.sessions['main'] = peer
        self.dispatch(board)
        first = self.store.get_worktree(sid)['meta']['auto_merge']
        self.assertEqual(first['state'], 'queued')
        board.sessions[sid]['status'] = 'running'
        orchestration.arm_worktree_auto_merge(board, sid)
        self.dispatch(board)
        self.assertEqual(self.store.get_worktree(sid)['meta']['auto_merge']['state'], 'skipped')
        self.assertFalse((self.repo / 'new-followup.txt').exists())
        board.sessions[sid]['status'] = 'completed'
        self.dispatch(board)
        queued = self.store.get_worktree(sid)['meta']['auto_merge']
        self.assertEqual((queued['state'], queued['retry_count']), ('queued', 0))
        self.assertGreater(queued['queued_at'], first['queued_at'])
        peer['status'] = 'completed'
        self.dispatch(board)
        self.assertEqual(self.store.get_worktree(sid)['meta']['auto_merge']['state'], 'merged')

    def test_restart_recovers_deployment_recorded_before_an_already_persisted_merge(self):
        board = self.board()
        row = self.session_checkout(board, 'recover-handoff')
        sid = row['session_id']
        self.store.update_worktree_meta(sid, {'deferred_deploy': {
            'requested': True, 'blocked_command': 'make macos-install', 'host': 'codex', 'at': 1,
        }})
        merged = worktree.auto_merge_worktree(row, store=self.store)
        self.assertEqual(merged['state'], 'merged')
        meta = self.store.get_worktree(sid)['meta']
        self.assertEqual(meta['auto_merge']['merged_commit'], merged['merged_commit'])
        self.assertFalse(meta['auto_merge_armed'])
        restored = self.board()
        orchestration.reconcile_worktree_dispatch(restored, {})
        handoff = self.store.get_worktree(sid)['meta']['deploy_handoff']
        self.assertEqual((handoff['state'], handoff['merged_commit']), ('queued', merged['merged_commit']))
        orchestration.reconcile_worktree_dispatch(restored, {})
        self.assertEqual(self.store.get_worktree(sid)['meta']['deploy_handoff'], handoff)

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
