"""New tasks in any folder under home: browse, create a subfolder, trust it for Claude."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_claude_followups
import claude_launch
import folder_picker
import server
from tatai.hosts.codex import projects as codex_projects
import cli_turn_runner


class Result:
    def __init__(self, code=0):
        self.returncode, self.stdout, self.stderr = code, '', ''


class FolderPickerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(claude_launch.real_path(temporary.name))
        (self.home / 'work' / 'app').mkdir(parents=True)
        (self.home / '.hidden').mkdir()
        (self.home / 'note.txt').write_text('x')
        patcher = patch.object(folder_picker, 'HOME', self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_lists_only_visible_subfolders_inside_home(self):
        listing = folder_picker.list_folders()
        self.assertEqual(([f['name'] for f in listing['folders']], listing['parent']), (['work'], None))
        inner = folder_picker.list_folders(str(self.home / 'work'))
        self.assertEqual((inner['parent'], [f['name'] for f in inner['folders']]), (str(self.home), ['app']))
        for outside in ('/etc', str(self.home.parent), 'relative', str(self.home / 'missing')):
            with self.assertRaises(ValueError):
                folder_picker.list_folders(outside)

    def test_home_symlink_into_external_volume_is_accepted_as_home_path(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        volumes = Path(claude_launch.real_path(outside.name))
        (volumes / 'Drive' / 'Projects' / 'eat' / 'apps').mkdir(parents=True)
        (volumes / 'Drive' / '.secret').mkdir()
        elsewhere = volumes.parent / (volumes.name + '-not-a-volume')
        elsewhere.mkdir()
        self.addCleanup(elsewhere.rmdir)
        (self.home / 'work' / 'eat').symlink_to(volumes / 'Drive' / 'Projects' / 'eat')
        (self.home / 'work' / 'hidden-link').symlink_to(volumes / 'Drive' / '.secret')
        (self.home / 'work' / 'etc-link').symlink_to(elsewhere)
        (self.home / 'work' / 'ssh-link').symlink_to(self.home / '.hidden')
        with patch.object(folder_picker, 'EXTERNAL_VOLUME_ROOTS', (str(volumes),)):
            linked = str(self.home / 'work' / 'eat')
            self.assertEqual(folder_picker.inside_home(linked), linked)
            self.assertEqual(folder_picker.inside_home(linked + '/apps'), linked + '/apps')
            self.assertEqual(folder_picker.target_folder(linked), linked)
            self.assertEqual(folder_picker.target_folder(linked, 'new-app'), linked + '/new-app')
            self.assertTrue((volumes / 'Drive' / 'Projects' / 'eat' / 'new-app').is_dir())
            for refused in ('hidden-link', 'etc-link', 'ssh-link'):
                with self.subTest(refused=refused):
                    self.assertIsNone(folder_picker.inside_home(str(self.home / 'work' / refused)))
            # The volume path itself is still outside home.
            self.assertIsNone(folder_picker.inside_home(str(volumes / 'Drive' / 'Projects' / 'eat')))
            listing = folder_picker.list_folders(str(self.home / 'work'))
            self.assertEqual([f['name'] for f in listing['folders']], ['app', 'eat'])
            inner = folder_picker.list_folders(linked)
            self.assertEqual((inner['path'], inner['parent']), (linked, str(self.home / 'work')))
        # Without the external-volume allowance the same link is refused as before.
        self.assertIsNone(folder_picker.inside_home(str(self.home / 'work' / 'eat')))

    def test_auto_trust_only_covers_folders_the_board_may_open(self):
        config = self.home / 'claude.json'
        work = str(self.home / 'work')
        self.assertEqual(claude_launch.auto_trust_folder(work, config_path=config), work)
        self.assertTrue(claude_launch.is_trusted(work, config_path=config))
        # Already trusted: no rewrite needed, same answer.
        self.assertEqual(claude_launch.auto_trust_folder(work, config_path=config), work)
        for refused in ('/etc', str(self.home / '.hidden'), str(self.home / 'missing'), '', None):
            with self.subTest(refused=refused):
                self.assertIsNone(claude_launch.auto_trust_folder(refused, config_path=config))
        self.assertFalse(claude_launch.is_trusted('/etc', config_path=config))

    def test_target_folder_creates_one_safe_subfolder(self):
        made = folder_picker.target_folder(str(self.home / 'work'), ' 新项目 ')
        self.assertEqual(made, str(self.home / 'work' / '新项目'))
        self.assertTrue(os.path.isdir(made))
        for bad in ('../escape', '.secret', 'a/b', '   '):
            with self.assertRaises(ValueError):
                folder_picker.target_folder(str(self.home / 'work'), bad)
        with self.assertRaises(ValueError):
            folder_picker.target_folder('/etc')

    def test_trust_prompt_is_answered_only_when_it_appears(self):
        logs = self.home / 'logs'
        logs.mkdir()
        native = '0b1c2d3e-0000-4000-8000-00000000000a'
        sent, clock = [], [0.0]

        def tick(seconds):
            clock[0] += seconds
            if clock[0] >= 2:  # the prompt shows up two seconds after launch
                (logs / (native + '.log')).write_bytes('❯\x1b[3GNo,\x1b[7Gexit\r\nYes,\x1b[7GI\x1b[9Gtrust\x1b[15Gthis\x1b[20Gfolder\r\n'.encode())

        answered = claude_launch.answer_trust_prompt(native, logs, run=lambda c, **k: sent.append(c) or Result(),
                                                     sleep=tick, clock=lambda: clock[0])
        self.assertTrue(answered)
        self.assertEqual(sent, [['/usr/bin/screen', '-S', 'sb-claude-0b1c2d3e', '-p', '0', '-X', 'stuff', '\033[B\015']])
        clock[0] = 0
        self.assertFalse(claude_launch.answer_trust_prompt('0b1c2d3e-0000-4000-8000-00000000000b', logs,
                                                           run=lambda c, **k: self.fail('no prompt, no keys'),
                                                           sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                                                           clock=lambda: clock[0], wait=3))


class FolderHttpTests(test_claude_followups.ClaudeFollowupTests):
    def setUp(self):
        super().setUp()
        self.home = Path(claude_launch.real_path(str(self.root)))
        (self.home / 'work').mkdir()
        patcher = patch.object(folder_picker, 'HOME', self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.trusted = set()
        patcher = patch.object(claude_launch, 'is_trusted', side_effect=lambda path, *a: claude_launch.real_path(path) in self.trusted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def create(self, local=True, **fields):
        return self.call('POST', '/api/threads', {'prompt': '修复登录', **fields}, local=local)

    def test_folder_listing_reports_claude_trust_and_local_browser(self):
        status, value = self.call('GET', '/api/folders?path=' + str(self.home / 'work'))
        self.assertEqual((status, value['path'], value['claudeTrusted'], value['local']),
                         (200, str(self.home / 'work'), False, True))
        self.assertEqual(self.call('GET', '/api/folders?path=/etc')[0], 400)

    def test_claude_in_an_untrusted_home_folder_is_trusted_automatically(self):
        folder = str(self.home / 'work')
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', '修复登录']) as build_cmd, \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner, \
                patch.object(claude_launch, 'ensure_trusted_folder') as ensure_trust:
            # No "trust this folder" tick is needed any more, locally or remotely.
            status, _ = self.create(host='claude', folderPath=folder)
            self.assertEqual(status, 201)
            ensure_trust.assert_called_once_with(folder)
            status, _ = self.create(local=False, host='claude', folderPath=folder, newFolder='新项目')
            self.assertEqual(status, 201)
            expected_root = str(self.home / 'work' / '新项目')
            self.assertEqual(build_cmd.call_args.args[0], expected_root)
            ensure_trust.assert_called_with(expected_root)
            self.assertEqual(runner.return_value.start.call_count, 2)
            # Folders outside home are still refused.
            self.assertEqual(self.create(host='claude', folderPath='/etc')[0], 400)

    def test_claude_in_an_already_trusted_folder_works_remotely_without_answering(self):
        folder = str(self.home / 'work')
        self.trusted.add(folder)
        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', '修复登录']), \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner, \
                patch.object(claude_launch, 'ensure_trusted_folder') as ensure_trust:
            self.assertEqual(self.create(local=False, host='claude', folderPath=folder)[0], 201)
        ensure_trust.assert_not_called()
        runner.return_value.start.assert_called_once()

    def test_codex_folder_reuses_or_creates_a_project(self):
        folder = str(self.home / 'work')
        calls = []

        def fake(requests, experimental=False):
            method, params = requests[0]
            calls.append(method)
            if method == 'project/list':
                return [{'data': [{'id': 'p-existing', 'roots': [{'path': '/elsewhere'}]}]}]
            if method == 'project/create':
                self.assertEqual({k: v for k, v in params.items() if k != 'idempotencyKey'},
                                 {'name': 'work', 'roots': [{'path': folder}]})
                self.assertTrue(params['idempotencyKey'])
                return [{'project': {'id': 'p-new'}}]
            raise AssertionError(method)

        with patch.object(codex_projects, 'query_app_server', side_effect=fake):
            self.assertEqual(codex_projects.codex_project_for(folder), 'p-new')
        self.assertEqual(calls, ['project/list', 'project/create'])
        with patch.object(codex_projects, 'query_app_server',
                          return_value=[{'data': [{'id': 'p-same', 'roots': [{'path': folder}]}]}]):
            self.assertEqual(codex_projects.codex_project_for(folder), 'p-same')


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite(loader.loadTestsFromTestCase(FolderPickerTests))
    suite.addTests(FolderHttpTests(name) for name in vars(FolderHttpTests) if name.startswith('test_'))
    return suite


if __name__ == '__main__':
    unittest.main()
