"""A waiting Claude Hook rides out a board restart instead of leaving the question in an unseen terminal."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_hook

QUESTION = {'hook_event_name': 'PreToolUse', 'tool_name': 'AskUserQuestion', 'session_id': 's'}
ANSWER = {'hookSpecificOutput': {'permissionDecision': 'allow'}}


class WaitTests(unittest.TestCase):
    def run_wait(self, replies, payload=QUESTION):
        calls = []

        def post(path, body, token, timeout=5):
            calls.append((path, body.get('ticket'), token))
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        with tempfile.TemporaryDirectory() as root, \
                patch.object(claude_hook, 'DATA_DIR', Path(root)), \
                patch.object(claude_hook, 'post', side_effect=post), \
                patch.object(claude_hook.time, 'sleep'):
            (Path(root) / 'token').write_text('new-token')
            output = claude_hook.wait_for('t1', 'old-token', os.getppid(), payload=payload)
        return output, calls

    def test_lost_question_is_registered_again_and_answered(self):
        output, calls = self.run_wait([{'done': True, 'output': None, 'lost': True}, {'wait': {'ticket': 't2', 'kind': 'question'}},
                                       {'done': False}, {'done': True, 'output': ANSWER}])
        self.assertEqual(output, ANSWER)
        self.assertEqual([c[0] for c in calls], ['/internal/claude-hooks/wait', '/internal/claude-hooks',
                                                 '/internal/claude-hooks/wait', '/internal/claude-hooks/wait'])
        self.assertEqual(calls[-1][1], 't2')

    def test_restart_with_a_new_token_does_not_end_the_wait(self):
        output, calls = self.run_wait([RuntimeError('board answered HTTP 403'), {'done': True, 'output': ANSWER}])
        self.assertEqual(output, ANSWER)
        self.assertEqual(calls[-1][2], 'new-token')

    def test_lost_wait_of_other_events_is_not_replayed(self):
        output, calls = self.run_wait([{'done': True, 'output': None, 'lost': True}], payload={'hook_event_name': 'Stop'})
        self.assertIsNone(output)
        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
