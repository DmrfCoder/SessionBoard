"""Claude desktop metadata polling on idle and unchanged boards."""
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core.board import Board, _EventSessionMap, _EVENT_SESSION_MAPS, _TrackedSessionsMap
from tatai.hosts.claude import metadata


class ClaudeMetadataTests(unittest.TestCase):
    def test_refresh_skips_unchanged_sessions_and_updates_idle_claude_session(self):
        class StopPolling(BaseException):
            pass

        board = Board.__new__(Board)
        board.lock = threading.RLock()
        board.sessions = _TrackedSessionsMap(lock=board.lock)
        for name in _EVENT_SESSION_MAPS:
            setattr(board, name, _EventSessionMap({}, lambda sid: None))

        native = '0b1c2d3e-0000-4000-8000-000000000001'
        scans = []

        def next_poll(_interval):
            scans.append(values.call_count)
            if len(scans) == 2:
                self.assertEqual(desktop.call_count, 0)
                board.sessions[native] = {
                    'provider': 'claude', 'status': 'idle',
                    'native_session_id': native, 'title': 'Original',
                }
            if len(scans) == 5:
                raise StopPolling

        with (
            patch.object(board.sessions, 'values', wraps=board.sessions.values) as values,
            patch.object(metadata.claude_sessions, 'desktop_metadata_with_revision', side_effect=[
                ({native: {'title': 'Original'}}, 1),
                ({native: {'title': 'Original'}}, 1),
                ({native: {'title': 'Renamed'}}, 2),
            ]) as desktop,
            patch.object(metadata, 'persist_observed') as persist,
            patch.object(metadata.time, 'sleep', side_effect=next_poll),
            self.assertRaises(StopPolling),
        ):
            metadata.refresh_claude_metadata(board)

        self.assertEqual(scans, [1, 1, 3, 3, 4])
        self.assertEqual(board.sessions[native]['title'], 'Renamed')
        persist.assert_called_once_with(board)
