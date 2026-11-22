"""Incremental conversation reads and board-only archiving."""
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import server
from tatai.core import transcripts as core_transcripts
from tatai.core import board as core_board
from tatai import paths, storage


def conversation():
    return {'messages': [{'role': 'user', 'text': 'a'}, {'role': 'assistant', 'text': 'b'},
                         {'role': 'user', 'text': 'c'}, {'role': 'assistant', 'text': 'd'},
                         {'role': 'assistant', 'text': 'e'}], 'revision': 5}


class TranscriptSinceTests(unittest.TestCase):
    def test_reply_restarts_at_the_last_turn_the_browser_holds(self):
        data = core_transcripts.transcript_since(conversation(), '4')
        self.assertEqual(data['start'], 2)
        self.assertEqual([m['text'] for m in data['messages']], ['c', 'd', 'e'])
        self.assertEqual((data['total'], data['revision']), (5, 5))

    def test_first_read_reset_or_bad_value_returns_everything(self):
        for since in ['', '0', '-3', 'x', '9', None]:
            data = core_transcripts.transcript_since(conversation(), since)
            self.assertNotIn('start', data)
            self.assertEqual(len(data['messages']), 5)

    def test_turn_without_user_message_starts_at_zero(self):
        data = core_transcripts.transcript_since({'messages': [{'role': 'assistant', 'text': 'x'}] * 3, 'revision': 3}, '2')
        self.assertEqual(data['start'], 0)


class ArchiveTests(unittest.TestCase):
    def test_archive_hides_until_newer_activity(self):
        self.assertTrue(core_board.board_archived({'status': 'completed', 'last_activity_at': 100}, 150))
        self.assertFalse(core_board.board_archived({'status': 'completed', 'last_activity_at': 200}, 150))
        self.assertTrue(core_board.board_archived({'status': 'running', 'last_activity_at': 100}, 150),
                        'a running (or stuck) session can be archived')
        self.assertTrue(core_board.board_archived({'status': 'running', 'last_activity_at': 200}, 150),
                        'it stays hidden while it keeps working')
        self.assertFalse(core_board.board_archived({'status': 'completed', 'last_activity_at': 100}, None))

    def test_set_archived_persists_and_clears(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'archived-sessions.json'
            board = SimpleNamespace(lock=threading.RLock(), sessions={'s1': {}})
            with patch.object(paths, 'ARCHIVED_FILE', path):
                self.assertTrue(core_board.Board.set_archived(board, 's1', True))
                self.assertIn('s1', storage.load_archived_sessions(Path(root)))
                self.assertFalse(core_board.Board.set_archived(board, 'unknown', True))
                self.assertTrue(core_board.Board.set_archived(board, 's1', False))
                self.assertEqual(storage.load_archived_sessions(Path(root)), {})


if __name__ == '__main__':
    unittest.main()
