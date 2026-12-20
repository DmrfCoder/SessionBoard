"""Follow-ups and new tasks accept up to 20000 characters, CJK included."""
import unittest
from unittest.mock import patch

import test_claude_followups
import claude_launch
import server
import cli_turn_runner
from tatai import paths
from tatai.core import prompts
from tatai.web import limits, static


class PromptLimitTests(test_claude_followups.ClaudeFollowupTests):
    def test_follow_up_of_20000_cjk_characters_is_accepted_and_one_more_is_not(self):
        self.start_session()
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', 'x']), \
                patch.object(cli_turn_runner, 'CliTurnRunner'):
            status, value = self.followup('字' * limits.MAX_PROMPT_CHARS)
            self.assertIn(status, (200, 202), value)
        status, value = self.call('POST', f'/api/sessions/{self.sid}/followup',
                                  {'prompt': '字' * (limits.MAX_PROMPT_CHARS + 1), 'client_request_id': 'req-00000009'})
        self.assertEqual((status, value['error']), (400, '请输入不超过 20000 字的追问'))

    def test_new_claude_session_of_20000_cjk_characters_fits_the_request_body(self):
        root = str(self.root)
        with patch.object(claude_launch, 'trusted_projects', return_value=[{'projectId': root, 'rootPath': root, 'name': 'demo'}]), \
                patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', 'x']) as build_cmd, \
                patch.object(cli_turn_runner, 'CliTurnRunner'):
            status, value = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': root, 'prompt': '字' * 20000})
            self.assertEqual(status, 201, value)
            self.assertEqual(prompts.presented_prompt(build_cmd.call_args.args[1])[0], '字' * 20000)
            status, value = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': root, 'prompt': '字' * 20001})
        self.assertEqual((status, value['error']), (400, '请输入不超过 20000 字的任务内容'))

    def test_page_and_gateway_allow_the_same_length(self):
        self.assertIn('id="prompt" maxlength="20000"', static.PAGE)
        self.assertGreaterEqual(limits.MAX_PROMPT_BODY, len(('{"prompt":"' + '字' * 34000 + '"}').encode()))
        gateway = (paths.ASSETS_DIR.parent / 'scripts' / 'remote_gateway.py').read_text()
        self.assertIn('8 * 1024 * 1024 if uploading else 256 * 1024', gateway)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(PromptLimitTests(name) for name in vars(PromptLimitTests) if name.startswith('test_'))


if __name__ == '__main__':
    unittest.main()
