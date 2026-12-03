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
        self.assertTrue(core_board.board_archived({'status': 'running', 'prompt_at': 100, 'last_activity_at': 200}, 150),
                        'archiving a running turn keeps that same turn hidden while it keeps working')
        self.assertFalse(core_board.board_archived({'status': 'running', 'prompt_at': 200, 'last_activity_at': 205}, 150),
                         'a brand-new turn started after archived_at must stay visible while running')
        self.assertFalse(core_board.board_archived({'status': 'running', 'prompt_at': 100, 'turn_started_at': 200, 'last_activity_at': 205}, 150),
                         'a brand-new turn_started_at after archived_at must stay visible while running')
        self.assertFalse(core_board.board_archived({'status': 'completed', 'last_activity_at': 100}, None))

    def test_followup_clears_stale_archive_and_advances_prompt_at(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'archived-sessions.json'
            board = SimpleNamespace(
                lock=threading.RLock(),
                sessions={'s1': {'session_id': 's1', 'provider': 'claude', 'status': 'completed', 'prompt_at': 100.0, 'last_activity_at': 120.0}},
                followups={'s1': {'status': 'starting', 'submitted_at': 200.0}},
                archived_sessions={'s1': 150.0},
            )
            with patch.object(paths, 'ARCHIVED_FILE', path), patch.object(paths, 'DATA_DIR', Path(root)):
                storage.set_archived_session(Path(root), 's1', 150.0)
                core_board.Board.update_followup(board, 's1', status='running')
                self.assertGreaterEqual(board.sessions['s1']['prompt_at'], 200.0)
                self.assertFalse(core_board.board_archived(board.sessions['s1'], board.archived_sessions.get('s1')))
                self.assertNotIn('s1', board.archived_sessions)
                self.assertEqual(storage.load_archived_sessions(Path(root)), {})

    def test_completed_followup_clears_expired_archive(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'archived-sessions.json'
            board = SimpleNamespace(
                lock=threading.RLock(),
                sessions={'s1': {'session_id': 's1', 'provider': 'codex', 'status': 'running', 'prompt_at': 100.0, 'last_activity_at': 120.0}},
                followups={'s1': {'status': 'running', 'submitted_at': 100.0}},
                archived_sessions={'s1': 150.0},
            )
            with patch.object(paths, 'ARCHIVED_FILE', path), patch.object(paths, 'DATA_DIR', Path(root)):
                storage.set_archived_session(Path(root), 's1', 150.0)
                core_board.Board.update_followup(board, 's1', status='completed')
                self.assertNotIn('s1', board.archived_sessions)
                self.assertEqual(storage.load_archived_sessions(Path(root)), {})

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

    def test_archive_storage_failure_keeps_the_previous_board_state(self):
        board = SimpleNamespace(lock=threading.RLock(), sessions={'s1': {}}, archived_sessions={})
        with patch.object(storage, 'set_archived_session', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                core_board.Board.set_archived(board, 's1', True)
            self.assertEqual(board.archived_sessions, {})
            board.archived_sessions['s1'] = 123.0
            with self.assertRaises(OSError):
                core_board.Board.set_archived(board, 's1', False)
            self.assertEqual(board.archived_sessions, {'s1': 123.0})


if __name__ == '__main__':
    unittest.main()
