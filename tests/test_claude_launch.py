"""Board "new task" for Claude: a fresh interactive session in a trusted folder."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from urllib import request
from unittest.mock import patch

import test_claude_followups
import server
import cli_turn_runner
import claude_launch
import session_hosts as hosts
from tatai import paths
from tatai.core import prompts


class Result:
    def __init__(self, code=0, stderr=''):
        self.returncode, self.stderr, self.stdout = code, stderr, ''


class LaunchUnitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / 'work' / 'demo'
        self.project.mkdir(parents=True)
        self.config = self.root / 'claude.json'

    def write_config(self, projects):
        self.config.write_text(json.dumps({'projects': projects}))

    def test_only_trusted_existing_non_temporary_folders_are_offered(self):
        untrusted = self.root / 'work' / 'other'
        untrusted.mkdir()
        self.write_config({str(self.project): {'hasTrustDialogAccepted': True},
                           str(untrusted): {'hasTrustDialogAccepted': False},
                           str(self.root / 'missing'): {'hasTrustDialogAccepted': True},
                           '/private/tmp/scratch': {'hasTrustDialogAccepted': True},
                           'relative/path': {'hasTrustDialogAccepted': True}})
        with patch.object(claude_launch, 'TEMPORARY_ROOTS', ('/private/tmp/',)):
            offered = claude_launch.trusted_projects(self.config)
        self.assertEqual([p['rootPath'] for p in offered], [str(self.project)])
        self.assertEqual(claude_launch.trusted_projects(self.root / 'absent.json'), [])

    def test_trust_is_checked_on_the_real_on_disk_path(self):
        folder = self.root / 'work' / 'CaseDir'
        folder.mkdir()
        lower = str(folder.parent / 'casedir')
        self.write_config({lower: {'hasTrustDialogAccepted': True}})
        with patch.object(claude_launch, 'TEMPORARY_ROOTS', ('/private/tmp/',)):
            self.assertEqual(claude_launch.trusted_projects(self.config), [])
            if os.path.isdir(lower):  # case-insensitive volume: the folder exists under both spellings
                self.assertEqual(claude_launch.needs_trust(self.config), [claude_launch.real_path(str(folder))])
            self.write_config({claude_launch.real_path(str(folder)): {'hasTrustDialogAccepted': True}})
            self.assertEqual([p['rootPath'] for p in claude_launch.trusted_projects(self.config)],
                             [claude_launch.real_path(str(folder))])
            self.assertEqual(claude_launch.needs_trust(self.config), [])

    def test_real_path_resolves_without_opening_directory_descriptors(self):
        folder = self.root / 'work' / 'TccSafeCase'
        folder.mkdir()
        link = self.root / 'work' / 'TccLink'
        link.symlink_to(folder)
        with patch.object(claude_launch.os, 'open', side_effect=AssertionError('os.open must not be called in real_path')):
            expected = claude_launch.real_path(str(folder))
            self.assertIsNotNone(expected)
            self.assertTrue(expected.endswith('/TccSafeCase'))
            self.assertEqual(claude_launch.real_path(str(link)), expected)
            self.assertIsNone(claude_launch.real_path(str(self.root / 'work' / 'missing')))
            if os.path.isdir(str(folder.parent / 'tccsafecase')):
                self.assertEqual(claude_launch.real_path(str(folder.parent / 'tccsafecase')), expected)

    def test_launch_runs_an_interactive_session_in_screen_with_a_known_id(self):
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            return Result()

        env = {'PATH': '/usr/bin', 'CLAUDE_CODE_ENTRYPOINT': 'claude-desktop', 'CLAUDECODE': '1',
               'CLAUDE_AGENT_SDK_VERSION': '1', 'HOME': str(self.root)}
        with patch.dict(os.environ, env, clear=True), patch.object(claude_launch.os, 'access', return_value=True):
            native = claude_launch.launch(str(self.project), '  -修复登录\n细节  ', run=run, claude='/bin/claude',
                                          config_path=self.config)
        command, kwargs = calls[0]
        self.assertEqual(command[:3], ['/usr/bin/screen', '-dmS', 'sb-claude-' + native[:8]])
        self.assertEqual(command[3:], ['/bin/claude', '--session-id', native, '--name', '-修复登录', '--', '-修复登录\n细节'])
        self.assertNotIn('-p', command)
        self.assertEqual(kwargs['cwd'], str(self.project))
        self.assertFalse(any(key.startswith('CLAUDE') for key in kwargs['env']))

    def test_launch_can_use_a_chosen_id_and_readable_image_folder(self):
        calls = []
        with patch.object(claude_launch.os, 'access', return_value=True):
            native = claude_launch.launch(str(self.project), '看图', run=lambda c, **k: calls.append(c) or Result(),
                                          claude='/bin/claude', config_path=self.config,
                                          native='7a7a7a7a-0000-4000-8000-000000000003', readable=['/data/uploads/s1/a.png'])
            # Still with screen present: the folder must be rejected, not the missing terminal.
            with self.assertRaises(ValueError):
                claude_launch.launch(str(self.project), '看图', run=lambda c, **k: Result(), claude='/bin/claude',
                                     config_path=self.config, readable=['relative.png'])
        self.assertEqual(native, '7a7a7a7a-0000-4000-8000-000000000003')
        command = calls[0]
        # An added directory would stop the background terminal on a trust question; a Read rule does not.
        self.assertNotIn('--add-dir', command)
        settings = json.loads(command[command.index('--settings') + 1])
        self.assertEqual(settings['permissions'], {'allow': ['Read(//data/uploads/s1/a.png)']})
        self.assertLess(command.index('--settings'), command.index('--'))

    def test_launch_exempts_board_image_folders_from_read_block(self):
        calls = []
        with patch.object(claude_launch.os, 'access', return_value=True):
            claude_launch.launch(str(self.project), '看图', run=lambda c, **k: calls.append(c) or Result(),
                                 claude='/bin/claude', config_path=self.config,
                                 readable=['/data/uploads/s1/a.png'], upload_dirs=['/data/uploads/s1'])
            # Still with screen present: the folder must be rejected, not the missing terminal.
            with self.assertRaises(ValueError):
                claude_launch.launch(str(self.project), '看图', run=lambda c, **k: Result(), claude='/bin/claude',
                                     config_path=self.config, upload_dirs=['uploads/s1'])
        command = calls[0]
        settings = json.loads(command[command.index('--settings') + 1])
        self.assertEqual(settings['permissions']['allow'], ['Read(//data/uploads/s1/a.png)'])
        self.assertEqual(settings['permissions']['blockReadsExemptPaths'], ['/data/uploads/s1'])

    def test_launch_passes_chosen_model_and_effort(self):
        calls = []
        with patch.object(claude_launch.os, 'access', return_value=True):
            claude_launch.launch(str(self.project), '做事', run=lambda c, **k: calls.append(c) or Result(),
                                 claude='/bin/claude', config_path=self.config, model='opus', effort='xhigh')
            with self.assertRaises(ValueError):
                claude_launch.launch(str(self.project), '做事', run=lambda c, **k: Result(), claude='/bin/claude',
                                     config_path=self.config, model='gpt-5')
        command = calls[0]
        self.assertEqual(command[command.index('--model') + 1], 'opus')
        self.assertEqual(command[command.index('--effort') + 1], 'xhigh')
        self.assertLess(command.index('--effort'), command.index('--'))

    def test_undecided_project_mcp_servers_are_skipped_without_changing_config(self):
        (self.root / 'work' / '.mcp.json').write_text(json.dumps({'mcpServers': {'relay': {}, 'allowed': {}, 'rejected': {}}}))
        self.write_config({str(self.project): {'enabledMcpjsonServers': ['allowed'], 'disabledMcpjsonServers': ['rejected']}})
        before = self.config.read_text()
        self.assertEqual(claude_launch.undecided_mcp_servers(str(self.project), self.config), ['relay'])
        calls = []
        with patch.object(claude_launch.os, 'access', return_value=True):
            claude_launch.launch(str(self.project), '修复', claude='/bin/claude', config_path=self.config,
                                 log_dir=self.root / 'logs', run=lambda c, **k: calls.append(c) or Result())
        command = calls[0]
        self.assertEqual(command[command.index('--settings') + 1], json.dumps({'disabledMcpjsonServers': ['relay']}))
        self.assertEqual(self.config.read_text(), before)
        self.assertEqual(command[1:4], ['-c', command[2], '-L'])
        self.assertIn('logfile ' + str(self.root / 'logs'), Path(command[2]).read_text())
        self.write_config({str(self.project): {'enableAllProjectMcpServers': True}})
        self.assertEqual(claude_launch.undecided_mcp_servers(str(self.project), self.config), [])

    def test_startup_screen_is_readable_text(self):
        logs = self.root / 'logs'
        logs.mkdir()
        native = '0b1c2d3e-0000-4000-8000-000000000009'
        (logs / (native + '.log')).write_bytes('\x1b[2J\x1b[1mNew\x1b[1CMCP\x1b[1Cserver found\x1b[0m\r\n\x1b]11;?\x07❯ No,\x1b[Cexit\r\nQuick\x1b[8Gsafety\x1b[15Gcheck\r\n'.encode())
        self.assertEqual(claude_launch.startup_screen(native, logs), 'New MCP server found\n❯ No, exit\nQuick safety check')
        self.assertEqual(claude_launch.startup_screen('missing', logs), '')

    def test_only_question_and_approval_dialogs_count_as_waiting(self):
        native = '6e6e6e6e-0000-4000-8000-000000000005'
        log = self.root / (native + '.log')
        log.write_text('Teach auto mode about your environment?\n❯ 1. Yes  2. Not now\nEnter to confirm · Esc to cancel\n')
        self.assertIsNone(claude_launch.terminal_wait_kind(native, self.root))
        log.write_text('☐ 登录方式\n❯ 1. 我来登录\nEnter to select · ↑/↓ to navigate · Esc to cancel\n')
        self.assertEqual(claude_launch.terminal_wait_kind(native, self.root), 'question')
        log.write_text('Bash command\n  rm -rf build\nDo you want to proceed?\n❯ 1. Yes\n')
        self.assertEqual(claude_launch.terminal_wait_kind(native, self.root), 'approval')

    def test_launch_failures_are_reported(self):
        with patch.object(claude_launch.os, 'access', return_value=True):
            with self.assertRaises(RuntimeError):
                claude_launch.launch(str(self.project), 'x', run=lambda *a, **k: Result(1, 'boom'), claude='/bin/claude')
            with self.assertRaises(ValueError):
                claude_launch.launch(str(self.project), '   ', run=lambda *a, **k: Result(), claude='/bin/claude')


class LaunchHttpTests(test_claude_followups.ClaudeFollowupTests):
    def setUp(self):
        super().setUp()
        self.project = str(self.root)
        patcher = patch.object(claude_launch, 'trusted_projects', return_value=[
            {'projectId': self.project, 'name': 'demo', 'rootPath': self.project, 'isGitRepository': False}])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_projects_for_claude_come_from_trusted_folders(self):
        status, value = self.call('GET', '/api/projects?host=claude')
        self.assertEqual((status, [p['rootPath'] for p in value['projects']]), (200, [self.project]))

    def test_create_starts_a_cli_turn_runner_session_immediately(self):
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', '修复登录']) as build_cmd, \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner:
            status, value = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': self.project, 'prompt': '修复登录'})
        native = value['launchId']
        sid = hosts.canonical('claude', native)
        self.assertEqual(status, 201)
        self.assertEqual(
            {k: v for k, v in value.items() if k != 'session'},
            {'threadId': sid, 'hostId': 'claude', 'pending': False, 'launchId': native},
        )
        self.assertEqual(value['session']['session_id'], sid)
        self.assertEqual(value['session']['provider'], 'claude')
        self.assertEqual(build_cmd.call_args.args, (self.project, prompts.with_reply_style(
            prompts.with_visual_guidance('修复登录', host='claude'),
        )))
        runner.return_value.start.assert_called_once()
        self.assertEqual(self.board.sessions[sid]['status'], 'running')
        self.assertTrue(self.board.sessions[sid]['created_by_board'])

    def test_create_rejects_untrusted_folders_and_empty_prompts(self):
        with patch.object(cli_turn_runner, 'CliTurnRunner') as runner:
            self.assertEqual(self.call('POST', '/api/threads', {'host': 'claude', 'projectId': '/etc', 'prompt': 'x'})[0], 400)
            self.assertEqual(self.call('POST', '/api/threads', {'host': 'claude', 'projectId': self.project, 'prompt': ' '})[0], 400)
        runner.assert_not_called()

    def test_create_defaults_to_bypass_permissions_in_non_interactive_cli(self):
        with patch.object(claude_launch, 'resolve_claude', return_value='/bin/claude'), \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner:
            status, _ = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': self.project, 'prompt': '修复登录'})
        self.assertEqual(status, 201)
        command = runner.call_args.kwargs['command']
        self.assertIn('-p', command)
        position = command.index('--permission-mode')
        self.assertEqual(command[position + 1], 'bypassPermissions')
        # Turbo keeps the stdio control channel so AskUserQuestion stays available as a board question
        # card; the prompt then goes over stdin instead of after `--`.
        self.assertEqual(command[command.index('--permission-prompt-tool') + 1], 'stdio')
        self.assertNotIn('--', command)
        self.assertEqual(prompts.presented_prompt(runner.call_args.kwargs['prompt'])[0], '修复登录')

    def upload_draft_image(self, draft_id, body=b'\x89PNG\r\n\x1a\n' + b'0' * 32):
        req = request.Request(f'http://127.0.0.1:{self.board.server_port}/api/drafts/{draft_id}/uploads', body,
                              {'Host': '127.0.0.1', 'Origin': test_claude_followups.LOCAL, 'Content-Type': 'image/png',
                               'User-Agent': 'Mozilla/5.0'}, method='POST')
        with request.urlopen(req, timeout=5) as response:
            return json.loads(response.read())['image_id']

    def test_new_session_draft_carries_pasted_images_into_the_first_message(self):
        uploads = self.root / 'uploads'
        for name, value in [('UPLOADS_DIR', uploads), ('DRAFTS_DIR', uploads / '.drafts')]:
            patcher = patch.object(paths, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        draft = '5d5d5d5d-0000-4000-8000-000000000002'
        image_id = self.upload_draft_image(draft)
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', 'x']) as build_cmd, \
                patch.object(cli_turn_runner, 'CliTurnRunner'):
            status, value = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': self.project, 'prompt': '',
                                                               'draftId': draft, 'image_ids': [image_id]})
        self.assertEqual(status, 201)
        prompt = build_cmd.call_args.args[1]
        self.assertIn('<codex-board-images>', prompt)
        self.assertIn('Read', prompt)
        moved = uploads / value['threadId'] / image_id
        self.assertTrue(moved.is_file(), 'the image now belongs to the new session, where the board serves it')
        self.assertIn(str(moved), prompt)
        self.assertFalse((uploads / '.drafts' / draft).exists())
        self.assertEqual(build_cmd.call_args.kwargs['title'], '查看图片')
        self.assertEqual(build_cmd.call_args.kwargs['readable'], [moved], 'reading its own images needs no approval')
        self.assertEqual(build_cmd.call_args.kwargs['upload_dirs'], [uploads / value['threadId']],
                         'follow-up images land in this folder later; the read block must not stop on them')
        # A stale or foreign image id never launches anything.
        with patch.object(cli_turn_runner, 'CliTurnRunner') as runner:
            status, value = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': self.project, 'prompt': 'x',
                                                               'draftId': draft, 'image_ids': [image_id]})
        self.assertEqual(status, 400)
        runner.assert_not_called()

    def test_create_forwards_model_and_effort_and_rejects_unknown_ones(self):
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', '修复']) as build_cmd, \
                patch.object(cli_turn_runner, 'CliTurnRunner'):
            status, _ = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': self.project, 'prompt': '修复',
                                                           'model': 'sonnet', 'effort': 'high'})
            self.assertEqual(status, 201)
            self.assertEqual((build_cmd.call_args.kwargs['model'], build_cmd.call_args.kwargs['effort']), ('sonnet', 'high'))
            status, _ = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': self.project, 'prompt': '修复'})
            self.assertEqual((build_cmd.call_args.kwargs['model'], build_cmd.call_args.kwargs['effort']), (None, None))
            build_cmd.reset_mock()
            for bad in ({'model': 'gpt-5'}, {'effort': 'extreme'}):
                status, _ = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': self.project, 'prompt': 'x', **bad})
                self.assertEqual(status, 400)
            build_cmd.assert_not_called()

    def test_launch_error_is_a_clear_failure(self):
        with patch.object(cli_turn_runner, 'build_claude_command', side_effect=RuntimeError('未找到 Claude 命令行')):
            status, value = self.call('POST', '/api/threads', {'host': 'claude', 'projectId': self.project, 'prompt': '修复'})
        self.assertEqual((status, value['error']), (503, '未找到 Claude 命令行'))


def load_tests(loader, tests, pattern):
    """Run only this file's cases; the inherited follow-up suite runs in its own module."""
    suite = unittest.TestSuite(loader.loadTestsFromTestCase(LaunchUnitTests))
    suite.addTests(LaunchHttpTests(name) for name in vars(LaunchHttpTests) if name.startswith('test_'))
    return suite

if __name__ == '__main__':
    unittest.main()
