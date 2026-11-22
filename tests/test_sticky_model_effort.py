"""Board follow-ups re-send the session's last model/effort because each `claude -p` turn forgets them."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import server


class StickyModelEffortTests(unittest.TestCase):
    def test_claude_reuses_last_model_and_effort_when_not_chosen(self):
        task = {'model': 'claude-opus-5-5', 'effort': 'xhigh'}
        self.assertEqual(server.sticky_model_effort('claude', task, None, None), ('claude-opus-5-5', 'xhigh'))

    def test_explicit_choice_wins(self):
        task = {'model': 'claude-opus-5-5', 'effort': 'xhigh'}
        self.assertEqual(server.sticky_model_effort('claude', task, 'sonnet', 'low'), ('sonnet', 'low'))

    def test_invalid_or_missing_previous_values_are_dropped(self):
        task = {'model': '<synthetic>', 'effort': 'turbo'}
        self.assertEqual(server.sticky_model_effort('claude', task, None, None), (None, None))
        self.assertEqual(server.sticky_model_effort('claude', {}, None, None), (None, None))

    def test_antigravity_only_reuses_effort(self):
        task = {'model': 'Gemini 4 Neon', 'effort': 'high'}
        self.assertEqual(server.sticky_model_effort('antigravity', task, None, None), (None, 'high'))


class BackfillEffortTests(unittest.TestCase):
    def test_claude_sessions_without_effort_learn_it_from_their_transcript_once(self):
        import threading
        from unittest.mock import patch
        board = type('Board', (), {})()
        board.lock = threading.RLock()
        board.sessions = {
            'a': {'provider': 'claude', 'native_session_id': 'n-a'},
            'b': {'provider': 'claude', 'native_session_id': 'n-b', 'effort': 'high'},
            'c': {'provider': 'codex', 'native_session_id': 'n-c'},
        }
        with patch.object(server.claude_sessions, 'find_transcript', return_value=Path('/x.jsonl')) as find, \
                patch.object(server.claude_sessions, 'turn_stats', return_value={'effort': 'medium'}), \
                patch.object(server.cli_continuations, 'active_native_id', side_effect=lambda sid, native: native):
            server.backfill_claude_effort(board)
            server.backfill_claude_effort(board)
        self.assertEqual(board.sessions['a']['effort'], 'medium')
        self.assertEqual(board.sessions['b']['effort'], 'high')
        self.assertNotIn('effort', board.sessions['c'])
        self.assertEqual(find.call_count, 1)


if __name__ == '__main__':
    unittest.main()
