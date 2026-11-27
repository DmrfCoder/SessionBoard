"""Claude Desktop lifecycle edge cases: zero-rewake Stop, StopFailure, subagent isolation, and App->CLI->App->CLI ping-pong."""
import json
import unittest
from unittest.mock import patch

import test_claude_followups
import server


class ClaudeDesktopLifecycleTests(test_claude_followups.ClaudeFollowupTests):
    def test_stop_and_session_start_never_open_rewake_or_standby_tickets(self):
        self.start_session()
        stop_res = self.hook('Stop', board_async_rewake=True, last_assistant_message='完成')
        self.assertIsNone(stop_res['output'])
        self.assertIsNone(stop_res['wait'])
        self.assertEqual(self.board.sessions[self.sid]['status'], 'completed')

        start_res = self.hook('SessionStart', board_async_rewake=True)
        self.assertIsNone(start_res['output'])
        self.assertIsNone(start_res['wait'])

    def test_subagent_hooks_never_alter_parent_session_state(self):
        self.start_session()
        result = self.hook('Stop', board_async_rewake=True, agent_id='child-1')
        self.assertIsNone(result['wait'])
        self.assertEqual(self.board.sessions[self.sid]['status'], 'running')

    def test_stop_failure_records_error_without_blocking_and_clears_on_clean_stop(self):
        self.start_session()
        result = self.hook('StopFailure', board_async_rewake=True, error='rate_limit_exceeded')
        self.assertIsNone(result['wait'])
        task = self.board.sessions[self.sid]
        self.assertEqual(task['status'], 'completed')
        self.assertEqual(task['last_event'], 'StopFailure')
        self.assertIn('rate_limit_exceeded', task['last_error'])

        self.start_session()
        self.hook('Stop')
        self.assertIsNone(self.board.sessions[self.sid].get('last_error'))

    def test_app_cli_app_cli_ping_pong_splices_transcripts_without_duplicate_fork_history(self):
        proj_dir = self.root / 'projects' / 'demo'
        proj_dir.mkdir(parents=True, exist_ok=True)
        app_path = proj_dir / f'{test_claude_followups.NATIVE}.jsonl'
        app_path.write_text(
            json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'App 第一问'}}) + '\n'
            + json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'App 第一答'}]}}) + '\n',
            encoding='utf-8',
        )
        self.hook('UserPromptSubmit', prompt='App 第一问', prompt_id='p1', transcript_path=str(app_path))
        self.hook('Stop', prompt_id='p1', transcript_path=str(app_path))

        fork_ids = []

        def fake_build(cwd, prompt, **kw):
            fork_ids.append((kw['mode'], kw['source_native_id'], kw['target_native_id']))
            child_id = kw['target_native_id']
            child_path = proj_dir / f'{child_id}.jsonl'
            # Simulate `claude --fork-session`: child transcript copies all parent messages then appends new CLI turn!
            copied = app_path.read_text(encoding='utf-8')
            turn_num = len(fork_ids)
            child_path.write_text(
                copied
                + json.dumps({'type': 'user', 'message': {'role': 'user', 'content': prompt}}) + '\n'
                + json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': f'CLI 第{turn_num}答'}]}}) + '\n',
                encoding='utf-8',
            )
            return ['/bin/claude', '-p', '--', prompt]

        class InstantRunner:
            def __init__(self, provider, **kw):
                self.provider = provider
                self.root_session_id = kw['root_session_id']
                self.native_session_id = kw['target_native_id']
                self.read_only = False
                self.latest_text = f'CLI 第{len(fork_ids)}答'
                self._on_change = kw['on_change']
                self._on_complete = kw['on_complete']
                self.turn_id = kw['turn_id']

            def start(self):
                self._on_change(self.root_session_id, status='running', turn_id=self.turn_id)
                self._on_complete(self)
                self._on_change(self.root_session_id, status='completed', turn_id=self.turn_id)

        # Round 1: Board follow-up forks child 1
        with patch.object(server.cli_turn_runner, 'build_claude_command', side_effect=fake_build), \
                patch.object(server.cli_turn_runner, 'CliTurnRunner', InstantRunner):
            self.assertEqual(self.followup(prompt='CLI 第一追问', request_id='req-pp-001')[0], 202)

        # Round 2: User returns to Claude App -> gets additionalContext -> App transcript grows
        inject = self.hook('UserPromptSubmit', prompt='App 第二问', prompt_id='p2', transcript_path=str(app_path))
        self.assertIn('CLI 第一追问', inject['output']['hookSpecificOutput']['additionalContext'])
        with app_path.open('a', encoding='utf-8') as out:
            out.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'App 第二问'}}) + '\n')
            out.write(json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'App 第二答'}]}}) + '\n')
        self.hook('Stop', prompt_id='p2', transcript_path=str(app_path))

        # Round 3: User follows up on board again -> automatically forks a fresh child 2 from latest App transcript!
        with patch.object(server.cli_turn_runner, 'build_claude_command', side_effect=fake_build), \
                patch.object(server.cli_turn_runner, 'CliTurnRunner', InstantRunner):
            self.assertEqual(self.followup(prompt='CLI 第二追问', request_id='req-pp-002')[0], 202)

        self.assertEqual(len(fork_ids), 2)
        self.assertNotEqual(fork_ids[0][2], fork_ids[1][2])

        # Verify merged transcript order has ZERO duplicate forked history and marks CLI turns with via_cli=True!
        _, msg_res = self.call('GET', f'/api/sessions/{self.sid}/messages')
        texts = [(m['role'], m['text'], bool(m.get('via_cli'))) for m in msg_res['messages']]
        self.assertEqual(texts, [
            ('user', 'App 第一问', False),
            ('assistant', 'App 第一答', False),
            ('user', 'CLI 第一追问', True),
            ('assistant', 'CLI 第1答', True),
            ('user', 'App 第二问', False),
            ('assistant', 'App 第二答', False),
            ('user', 'CLI 第二追问', True),
            ('assistant', 'CLI 第2答', True),
        ])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(
        ClaudeDesktopLifecycleTests(name)
        for name in vars(ClaudeDesktopLifecycleTests)
        if name.startswith('test_')
    )


if __name__ == '__main__':
    unittest.main()
