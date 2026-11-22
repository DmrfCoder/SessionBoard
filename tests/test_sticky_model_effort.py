"""Board follow-ups re-send the session's last model/effort because each `claude -p` turn forgets them."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import server
import claude_sessions
import cli_continuations
from tatai.hosts.claude import state as claude_state
from tatai.core import board as core_board
from tatai.core import dispatch as core_dispatch


class StickyModelEffortTests(unittest.TestCase):
    def test_claude_reuses_last_model_and_effort_when_not_chosen(self):
        task = {'model': 'claude-opus-5-5', 'effort': 'xhigh'}
        self.assertEqual(core_dispatch.sticky_model_effort('claude', task, None, None), ('claude-opus-5-5', 'xhigh'))

    def test_explicit_choice_wins(self):
        task = {'model': 'claude-opus-5-5', 'effort': 'xhigh'}
        self.assertEqual(core_dispatch.sticky_model_effort('claude', task, 'sonnet', 'low'), ('sonnet', 'low'))

    def test_invalid_or_missing_previous_values_are_dropped(self):
        task = {'model': '<synthetic>', 'effort': 'turbo'}
        self.assertEqual(core_dispatch.sticky_model_effort('claude', task, None, None), (None, None))
        self.assertEqual(core_dispatch.sticky_model_effort('claude', {}, None, None), (None, None))

    def test_antigravity_only_reuses_effort(self):
        task = {'model': 'Gemini 4 Neon', 'effort': 'high'}
        self.assertEqual(core_dispatch.sticky_model_effort('antigravity', task, None, None), (None, 'high'))


class BackfillEffortTests(unittest.TestCase):
    def test_claude_sessions_without_effort_learn_it_from_their_transcript_once(self):
        import threading
        from unittest.mock import patch
        board = type('Board', (), {})()
        board.lock = threading.RLock()
        board.sessions = {
            'a': {'provider': 'claude', 'native_session_id': 'n-a'},
            'b': {'provider': 'claude', 'native_session_id': 'n-b', 'model': 'claude-opus-5-5', 'effort': 'high'},
            'c': {'provider': 'codex', 'native_session_id': 'n-c'},
        }
        with patch.object(claude_sessions, 'find_transcript', return_value=Path('/x.jsonl')) as find, \
                patch.object(claude_sessions, 'turn_stats', return_value={'effort': 'medium'}), \
                patch.object(cli_continuations, 'active_native_id', side_effect=lambda sid, native: native):
            claude_state.backfill_claude_effort(board)
            claude_state.backfill_claude_effort(board)
        self.assertEqual(board.sessions['a']['effort'], 'medium')
        self.assertEqual(board.sessions['b']['effort'], 'high')
        self.assertNotIn('effort', board.sessions['c'])
        self.assertEqual(find.call_count, 1)

    def test_backfill_heals_synthetic_and_missing_model_with_root_fallback_and_persists(self):
        import threading
        from unittest.mock import Mock, patch

        board = type('Board', (), {})()
        board.lock = threading.RLock()
        board.save_observed_sessions = Mock()
        board.sessions = {
            'poisoned': {'provider': 'claude', 'native_session_id': 'root-1', 'model': '<synthetic>', 'effort': 'max'},
            'child-synth': {'provider': 'claude', 'native_session_id': 'root-2', 'effort': 'max'},
            'only-synth': {'provider': 'claude', 'native_session_id': 'root-3', 'model': '<synthetic>', 'effort': 'high'},
        }

        def fake_active(sid, native):
            return 'child-2' if sid == 'child-synth' else native

        def fake_find(native, hint=None):
            return Path(f'/{native}.jsonl')

        def fake_stats(path):
            return {
                Path('/root-1.jsonl'): {'model': 'claude-fable-5-2', 'effort': 'max'},
                Path('/child-2.jsonl'): {},
                Path('/root-2.jsonl'): {'model': 'claude-opus-5-5'},
                Path('/root-3.jsonl'): {},
            }.get(path, {})

        with patch.object(cli_continuations, 'active_native_id', side_effect=fake_active), \
                patch.object(claude_sessions, 'find_transcript', side_effect=fake_find), \
                patch.object(claude_sessions, 'turn_stats', side_effect=fake_stats):
            claude_state.backfill_claude_effort(board, limit=10)

        self.assertEqual(board.sessions['poisoned']['model'], 'claude-fable-5-2')
        self.assertEqual(board.sessions['child-synth']['model'], 'claude-opus-5-5')
        self.assertNotIn('model', board.sessions['only-synth'])
        board.save_observed_sessions.assert_called_once()

    def test_update_followup_ignores_synthetic_model_and_preserves_existing_real_model(self):
        import threading
        from unittest.mock import Mock, patch

        board = type('Board', (), {})()
        board.lock = threading.RLock()
        board.sessions = {
            's1': {'session_id': 's1', 'provider': 'claude', 'native_session_id': 'n1', 'model': 'claude-fable-5-2'},
        }
        board.followups = {'s1': {'status': 'starting', 'provider': 'claude'}}
        board.save_observed_sessions = Mock()

        with patch.object(cli_continuations, 'active_native_id', return_value='n1'), \
                patch.object(claude_sessions, 'find_transcript', return_value=Path('/n1.jsonl')), \
                patch.object(claude_sessions, 'turn_stats', return_value={'last_turn_tokens': 42}):
            core_board.Board.update_followup(board, 's1', status='running', model='<synthetic>')
            self.assertEqual(board.sessions['s1']['model'], 'claude-fable-5-2')
            self.assertNotEqual(board.followups['s1'].get('model'), '<synthetic>')
            core_board.Board.update_followup(board, 's1', status='completed', model='<synthetic>')
            self.assertEqual(board.sessions['s1']['model'], 'claude-fable-5-2')
            self.assertEqual(board.sessions['s1']['last_turn_tokens'], 42)


if __name__ == '__main__':
    unittest.main()
