"""Session-scoped SSE notifications and conservative fallback."""
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import board as core_board, events
from tatai.web import handler


class SSEDeltaSignalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patcher = patch.object(paths, 'DATA_DIR', Path(temp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.board = core_board.Board.__new__(core_board.Board)
        self.board.lock = RLock()
        self.board.events = core_board._BoardEventStreams()
        self.board.event_seq = 0
        self.board.booted_at = 123.0
        self.board.sessions = core_board._TrackedSessionsMap(lock=self.board.lock)
        self.board._init_event_tracking()

    def stream(self, mutate, *, guest=False):
        request = handler.BaseHandler.__new__(handler.BaseHandler)
        request.server = self.board
        request.command = 'GET'
        request.wfile = BytesIO()
        request.send_response = Mock()
        request.send_header = Mock()
        request.end_headers = Mock()
        request.current_principal = lambda: SimpleNamespace(
            is_local=False, kind='share_guest' if guest else 'device',
            share_session_id='s1', share_id='share-1',
        )

        def wait(*args, **kwargs):
            if self.board.event_seq:
                raise BrokenPipeError
            mutate()

        with patch.object(self.board.events, 'wait_for', side_effect=wait), \
             patch.object(handler, '_share_guest_event_signature', side_effect=['before', 'after']):
            request.stream_events()
        return request.wfile.getvalue().decode()

    def test_stream_writes_delta_before_legacy_token(self):
        stream = self.stream(lambda: self.board.bump_event_seq('s1'))
        initial, delta, legacy, _ = stream.split('\n\n')
        self.assertEqual(initial, 'retry: 3000\ndata: 123.0.0')
        event, data = delta.split('\n')
        self.assertEqual(event, 'event: delta')
        self.assertEqual(json.loads(data[len('data: '):]), {'seq': 1, 'sids': ['s1']})
        self.assertEqual(legacy, 'data: 123.0.1')

    def test_share_stream_only_sends_legacy_token(self):
        with patch.object(self.board, 'event_changes_since', side_effect=AssertionError):
            stream = self.stream(lambda: self.board.bump_event_seq(sids=['private', 's1']), guest=True)
        self.assertNotIn('event: delta', stream)
        self.assertNotIn('private', stream)
        self.assertIn('data: 123.0.1', stream)

    def test_global_change_does_not_write_delta(self):
        stream = self.stream(self.board.bump_event_seq)
        self.assertNotIn('event: delta', stream)
        self.assertIn('data: 123.0.1', stream)

    def test_range_union_and_unknown_ranges(self):
        bump = self.board.bump_event_seq
        changes = self.board.event_changes_since
        bump('s1')
        bump(sids=['s2', 's1'])
        self.assertEqual(changes(0, 2), ('sids', ('s1', 's2')))
        self.assertEqual(changes(0, 1), ('sids', ('s1',)))
        self.assertEqual(changes(2, 2), ('all', ()))
        bump()
        self.assertEqual(changes(1, 3), ('all', ()))
        with self.board.events:
            self.board.event_seq += 1
        bump('s3')
        self.assertEqual(changes(3, 5), ('all', ()))
        self.assertEqual(changes(4, 5), ('sids', ('s3',)))
        bump(sids=(str(i) for i in range(33)))
        self.assertEqual(changes(5, 6), ('all', ()))
        for _ in range(129):
            bump('s1')
        self.assertEqual(changes(6, 135), ('all', ()))
        self.assertEqual(changes(7, 135), ('sids', ('s1',)))

    def test_watcher_publishes_row_changes_consumed_by_an_http_reader_without_self_waking(self):
        def tick(timeout):
            self.assertFalse(self.board.event_wake.is_set())
            self.assertEqual(self.board._event_dirty_sids, set())
            if self.board.event_seq == 1:
                self.board.sessions['s1'] = {'session_id': 's1', 'title': 'new'}
                events.board_signature(self.board)
                return True
            if self.board.event_seq == 2:
                self.board.sessions['s1']['title'] = 'changed again'
                self.board.mark_event_dirty()
                return True
            return False

        with patch.object(events, 'replay_pending_spool'), \
             patch.object(self.board.event_wake, 'wait', side_effect=tick), \
             patch.object(self.board, 'bump_event_seq', wraps=self.board.bump_event_seq) as bump:
            events.watch_board_events(self.board, interval=0, rounds=4)
        self.assertFalse(self.board.event_wake.is_set())
        self.assertEqual(self.board.event_seq, 3)
        self.assertEqual(self.board.event_changes_since(1, 2), ('sids', ('s1',)))
        self.assertEqual(self.board.event_changes_since(2, 3), ('all', ()))
        self.assertTrue(all(call.kwargs['wake_watcher'] is False for call in bump.call_args_list))

    def test_backfill_runs_off_thread_and_skips_unchanged_exhausted_revision(self):
        targets = []
        worker = events._ClaudeEffortBackfill()

        def enqueue(*, target, name, daemon):
            self.assertTrue(daemon)
            return SimpleNamespace(start=lambda: targets.append(target))

        with patch.object(events, 'Thread', side_effect=enqueue), patch.object(events, 'backfill_claude_effort') as backfill:
            worker.start(self.board)
            worker.start(self.board)
            self.assertEqual(len(targets), 1)
            backfill.assert_not_called()
            targets.pop()()
            backfill.assert_called_once_with(self.board, limit=4)
            worker.start(self.board)
            self.assertEqual(targets, [])
            self.board.sessions['s1'] = {'session_id': 's1', 'provider': 'claude'}
            worker.start(self.board)
            self.assertEqual(len(targets), 1)
