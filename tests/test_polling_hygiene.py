"""Local regression coverage for idle waits and immediate legacy stop signals."""
import inspect
import sys
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import feishu_bridge
from tatai.core import dispatch, watchers
from tatai.web.handlers import worktree


class PollingHygieneTests(unittest.TestCase):
    def test_notifier_stop_interrupts_long_event_wait(self):
        notifier = feishu_bridge.Notifier.__new__(feishu_bridge.Notifier)
        notifier.stop = False
        ready = threading.Event()
        def waiting():
            ready.set()
            notifier._stop_event.wait(60)
        thread = threading.Thread(target=waiting)
        thread.start()
        ready.wait(1)
        notifier.stop = True
        thread.join(0.5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(notifier.stop)
        notifier.stop = False
        self.assertFalse(notifier.stop)

    def test_card_replies_stop_unblocks_stream(self):
        replies = feishu_bridge.CardReplies({})
        replies.process = Mock()
        replies.process.poll.return_value = None
        replies.stop = True
        replies.process.terminate.assert_called_once_with()
        self.assertTrue(replies._stop_event.is_set())

    def test_no_micro_sleep_in_legacy_run_loops(self):
        for cls in (feishu_bridge.Notifier, feishu_bridge.CardReplies):
            source = inspect.getsource(cls.run)
            self.assertNotIn('sleep(0.1)', source)
            self.assertIn('_stop_event.wait(', source)

    def test_idle_queue_only_runs_once_per_gc_window(self):
        board = SimpleNamespace()
        store = Mock()
        store.list_waiters.return_value = []
        with patch.object(worktree, 'worktree_store', return_value=store), patch.object(dispatch, 'wake_worktree_waiters') as wake:
            for now in (0, 5, 10, 15, 20, 25):
                self.assertFalse(dispatch._worktree_queue_tick(board, now))
            self.assertEqual(wake.call_count, 1)
            dispatch._worktree_queue_tick(board, 30)
            self.assertEqual(wake.call_count, 2)
            store.list_waiters.return_value = [{'session_id': 's'}]
            self.assertTrue(dispatch._worktree_queue_tick(board, 31))
            self.assertEqual(wake.call_count, 3)

    def test_explicit_queue_wake_is_not_throttled(self):
        board = SimpleNamespace(worktree_dispatch_lock=threading.Lock(), _worktree_queue_gc_at=100)
        with patch.object(dispatch.threading, 'Thread') as thread:
            dispatch.wake_worktree_waiters(board)
            thread.return_value.start.assert_called_once_with()
            self.assertEqual(thread.call_args.kwargs['name'], 'worktree-queue')
        board.worktree_dispatch_lock.release()

    def test_antigravity_idle_backoff_and_change_reset(self):
        board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={})
        self.assertEqual(watchers._antigravity_poll_interval(board, False, 0), (2, 1))
        self.assertEqual(watchers._antigravity_poll_interval(board, False, 1), (4, 2))
        self.assertEqual(watchers._antigravity_poll_interval(board, False, 2), (6, 3))
        self.assertEqual(watchers._antigravity_poll_interval(board, True, 20), (2, 0))
        board.sessions['s'] = {'provider': 'antigravity', 'status_pending': True}
        self.assertEqual(watchers._antigravity_poll_interval(board, False, 20), (2, 0))

    def test_followups_idle_and_active(self):
        board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={})
        self.assertFalse(dispatch._waiting_followups_active(board))
        board.followups['done'] = {'status': 'completed'}
        self.assertFalse(dispatch._waiting_followups_active(board))
        board.followups['s'] = {'status': 'waiting'}
        self.assertTrue(dispatch._waiting_followups_active(board))

    def test_waiting_watcher_uses_five_second_idle_delay(self):
        board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={})
        with patch.object(dispatch, '_worktree_queue_tick', return_value=False), \
             patch.object(dispatch, 'retry_waiting_followups'), \
             patch('tatai.hosts.claude.turns.end_orphaned_cli_turns'), \
             patch.object(dispatch, 'dispatch_ready_cli_followups'), \
             patch.object(dispatch, 'expire_stale_sidecar_jobs'), \
             patch.object(dispatch.time, 'sleep', side_effect=InterruptedError) as sleep:
            with self.assertRaises(InterruptedError):
                dispatch.watch_waiting_followups(board)
            sleep.assert_called_once_with(5.0)


    def test_schedule_reads_do_not_create_database_or_directory(self):
        import tempfile
        from tatai import paths
        from tatai.core import schedule_store as store
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'not-created'
            with patch.object(paths, 'DATA_DIR', directory):
                self.assertEqual(store.list_jobs(), [])
                self.assertIsNone(store.get_job('sched_0123456789ab'))
                self.assertEqual(store.list_runs(), [])
                self.assertIsNone(store.get_run('missing'))
                self.assertEqual(store.list_running_runs(), [])
                self.assertEqual(store.list_active_watches(), [])
                self.assertEqual(store.list_watches_by_session(), {})
                self.assertEqual(store.watch_chain_state('watch_chain'), {})
                self.assertEqual(store.summary_counts(), dict(active=0, paused=0, paused_error=0, running=0, watching=0))
                self.assertFalse(directory.exists())
                with store._connection(write=True) as conn:
                    self.assertIsNotNone(conn)
                self.assertTrue((directory / 'schedules.sqlite3').exists())
                self.assertEqual(store.list_jobs(), [])

    def test_schedule_missing_store_keeps_validation(self):
        import tempfile
        from tatai import paths
        from tatai.core import schedule_store as store
        with tempfile.TemporaryDirectory() as temp, patch.object(paths, 'DATA_DIR', Path(temp) / 'absent'):
            for query in (lambda: store.get_job('bad'), lambda: store.list_jobs(status='bad'),
                          lambda: store.list_active_watches('!'), lambda: store.watch_chain_state('!')):
                with self.assertRaises(store.ScheduleValidationError):
                    query()
