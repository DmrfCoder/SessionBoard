"""New tasks without a project ("纯聊天") run in the board's own empty folder."""
import time
import unittest
from unittest.mock import patch

import test_claude_followups
import claude_launch
import server
from tatai.web.handlers import codex as codex_handlers
from tatai.hosts.codex import projects as codex_projects
import cli_turn_runner
from tatai.core import workspace
import session_hosts as hosts


class ChatTaskTests(test_claude_followups.ClaudeFollowupTests):
    def chat_root(self):
        return claude_launch.real_path(str(self.root / workspace.CHAT_NAME))

    def test_claude_chat_uses_the_board_folder_and_ensures_trust(self):
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', '你好']) as build_cmd, \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner, \
                patch.object(claude_launch, 'is_trusted', return_value=False), \
                patch.object(claude_launch, 'ensure_trusted_folder') as ensure_trust:
            status, value = self.call('POST', '/api/threads', {'host': 'claude', 'chat': True, 'prompt': '你好'},
                                      local=False)
        self.assertEqual((status, value['threadId']), (201, hosts.canonical('claude', value['launchId'])))
        self.assertEqual(build_cmd.call_args.args[0], self.chat_root())
        self.assertTrue((self.root / workspace.CHAT_NAME).is_dir())
        ensure_trust.assert_called_once_with(self.chat_root())
        runner.return_value.start.assert_called_once()

    def test_claude_chat_in_an_already_trusted_folder_needs_no_trust_write(self):
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', '你好']), \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner, \
                patch.object(claude_launch, 'is_trusted', return_value=True), \
                patch.object(claude_launch, 'ensure_trusted_folder') as ensure_trust:
            self.assertEqual(self.call('POST', '/api/threads', {'host': 'claude', 'chat': True, 'prompt': '你好'})[0], 201)
        ensure_trust.assert_not_called()
        runner.return_value.start.assert_called_once()

    def test_codex_chat_uses_a_chat_project_on_the_board_folder(self):
        thread = '01a1d000-0000-7000-8000-0000000000c3'
        project = '01a1d000-0000-7000-8000-0000000000aa'
        requests = []

        def fake(calls, experimental=False):
            method, params = calls[0]
            requests.append((method, params))
            if method == 'project/list':
                return [{'data': []}]
            if method == 'project/create':
                return [{'project': {'id': project}}]
            return [{'project': {'id': project, 'name': workspace.CHAT_NAME, 'roots': [{'path': self.chat_root()}]}}]

        self.board.save_created_threads = lambda: None
        with patch.object(codex_projects, 'query_app_server', side_effect=fake), patch.object(codex_handlers, 'query_app_server', side_effect=fake), \
                patch.object(codex_handlers, 'AppServerBridge') as bridge:
            bridge.return_value.start_error, bridge.return_value.task_id = None, thread
            status, value = self.call('POST', '/api/threads', {'chat': True, 'prompt': '你好'})
        self.assertEqual((status, value['threadId']), (201, thread))
        self.assertEqual([m for m, _ in requests], ['project/list', 'project/create', 'project/read'])
        self.assertEqual({k: v for k, v in requests[1][1].items() if k != 'idempotencyKey'},
                         {'name': workspace.CHAT_NAME, 'roots': [{'path': self.chat_root()}]})
        self.assertEqual(bridge.call_args.kwargs['start_params'], {'projectId': project, 'cwd': self.chat_root()})
        self.assertEqual(self.board.sessions[thread]['project_name'], workspace.CHAT_NAME)

    def test_codex_without_chat_still_requires_a_project(self):
        self.assertEqual(self.call('POST', '/api/threads', {'prompt': '你好'})[0], 400)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(ChatTaskTests(name) for name in vars(ChatTaskTests) if name.startswith('test_'))


if __name__ == '__main__':
    unittest.main()
