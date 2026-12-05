import json
from pathlib import Path
import shlex
import tempfile
import unittest

from tatai.core.worktree_guard import (
    WORKTREE_CONTEXT_MARKER,
    build_worktree_prompt_context,
    evaluate_antigravity_tool_call,
    inject_worktree_prompt_context,
)


class WorktreeGuardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.repo = self.root / 'Main Repo'
        self.worktree = self.root / 'Isolated Worktree'
        self.repo.mkdir()
        self.worktree.mkdir()
        self.worktree_q = shlex.quote(str(self.worktree))
        self.repo_file = str(self.repo / 'src' / 'file.py')
        self.worktree_file = str(self.worktree / 'src' / 'file.py')

    def evaluate(self, tool, inputs):
        result = evaluate_antigravity_tool_call(tool, inputs, repo_root=self.repo, worktree_path=self.worktree)
        self.assertEqual(set(result), {'allow', 'reason', 'mapped_path', 'category'})
        return result

    def assert_denied(self, tool, inputs, mapped):
        result = self.evaluate(tool, inputs)
        self.assertFalse(result['allow'], result)
        self.assertEqual(result['mapped_path'], str(mapped))
        self.assertIn(str(mapped), result['reason'])
        return result

    def test_context_contains_both_paths_and_branch_and_is_idempotent(self):
        scope = {'repo_root': self.repo, 'worktree_path': self.worktree, 'branch_name': 'tower/test'}
        context = build_worktree_prompt_context(self.worktree, self.repo, 'tower/test')
        self.assertTrue(context.startswith(WORKTREE_CONTEXT_MARKER))
        self.assertIn(str(self.repo), context)
        self.assertIn(str(self.worktree), context)
        self.assertIn('tower/test', context)
        injected = inject_worktree_prompt_context('修复登录', **scope)
        self.assertEqual(injected, context + '\n\n修复登录')
        self.assertEqual(inject_worktree_prompt_context(injected, **scope), injected)

    def test_file_tools_map_main_checkout_paths(self):
        for tool, inputs in (
            ('view_file', {'Path': self.repo_file}),
            ('write_to_file', {'TargetFile': self.repo_file}),
            ('multi_replace_file_content', {'changes': [{'file_path': self.worktree_file},
                                                        {'AbsolutePath': self.repo_file}]}),
            ('grep_search', {'SearchPath': self.repo_file}),
            ('list_dir', {'options': json.dumps({'DirectoryPath': str(self.repo)})}),
            ('find_by_name', {'TargetDirectory': str(self.repo)}),
        ):
            with self.subTest(tool=tool):
                mapped = self.worktree if tool in {'list_dir', 'find_by_name'} else self.worktree_file
                self.assertEqual(self.assert_denied(tool, inputs, mapped)['category'], 'file')

    def test_file_tools_require_explicit_absolute_paths(self):
        self.assert_denied('edit_file', {'target_file': 'src/file.py'}, self.worktree_file)
        self.assert_denied('grep_search', {'directory': '.'}, self.worktree)
        self.assert_denied('find_by_name', {'pattern': '*.py'}, self.worktree)
        self.assertTrue(self.evaluate('read_file', {'AbsolutePath': self.worktree_file})['allow'])
        self.assertTrue(self.evaluate('read_file', {'Path': str(self.root / 'attachment.png')})['allow'])
        self.assertTrue(self.evaluate('ask_question', {'prompt': self.repo_file})['allow'])

    def test_symlinks_and_parent_traversal_are_resolved(self):
        (self.worktree / 'main-link').symlink_to(self.repo, target_is_directory=True)
        (self.root / 'worktree-alias').symlink_to(self.worktree, target_is_directory=True)
        self.assert_denied('view_file', {'Path': str(self.worktree / 'main-link' / 'src' / 'file.py')},
                           self.worktree_file)
        self.assert_denied('view_file', {'Path': str(self.worktree / '..' / self.repo.name / 'src' / 'file.py')},
                           self.worktree_file)
        self.assert_denied('view_file', {'Path': '../unrelated/new.txt'}, self.worktree)
        self.assert_denied('view_file', {'Path': str(self.worktree / '..' / 'elsewhere')}, self.worktree)
        self.assertTrue(self.evaluate('view_file', {'Path': str(self.root / 'worktree-alias' / 'file.py')})['allow'])
        self.assert_denied('Bash', {'command': 'rm main-link/src/file.py', 'cwd': str(self.worktree)},
                           self.worktree_file)

    def test_case_aliases_for_new_files_on_case_insensitive_volumes(self):
        wrong_case = self.root / self.repo.name.lower()
        if not wrong_case.exists():
            self.skipTest('case-sensitive temporary volume')
        self.assert_denied('write_to_file', {'Path': str(wrong_case / 'src' / 'file.py')}, self.worktree_file)
        alias_target = self.root / self.worktree.name.lower() / 'src' / 'file.py'
        self.assertTrue(self.evaluate('view_file', {'Path': str(alias_target)})['allow'])

    def test_worktree_nested_in_main_checkout_is_allowed(self):
        nested = self.repo / '.tower-worktree'
        self.assertTrue(evaluate_antigravity_tool_call(
            'read_file', {'Path': str(nested / 'file.py')}, repo_root=self.repo, worktree_path=nested,
        )['allow'])

    def test_unanchored_writes_reads_and_builds_are_denied(self):
        for command in ('rm file.py', 'git status', 'pytest -q', 'make test', 'cat file.py', 'cp a b',
                        'sed -i "" s/foo/bar/ a', 'touch a', 'echo x >> out', 'python -c "print(1)"'):
            with self.subTest(command=command):
                result = self.assert_denied('run_command', {'CommandLine': command}, self.worktree)
                self.assertEqual(result['category'], 'command')
                self.assertIn(f'cd "{self.worktree}" && {command}', result['reason'])

    def test_explicit_cwd_cd_and_git_c_are_valid_anchors(self):
        for tool, inputs in (
            ('run_command', {'CommandLine': 'echo yes > ran', 'Cwd': str(self.worktree)}),
            ('run_command', {'CommandLine': 'pytest > ran 2>&1', 'Cwd': str(self.worktree)}),
            ('Bash', {'command': 'make test && git status', 'working_directory': str(self.worktree)}),
            ('shell', {'cmd': f'cd {self.worktree_q} && git status && pytest -q'}),
            ('shell', {'cmd': f'cd {self.worktree_q} && ls | wc -l'}),
            ('shell', {'cmd': f'git -C {self.worktree_q} status'}),
            ('shell', {'cmd': f'cd {self.worktree_q} && echo "&&" > log'}),
            ('shell', {'cmd': json.dumps(f'cd {self.worktree_q} && pytest')}),
        ):
            with self.subTest(inputs=inputs):
                self.assertTrue(self.evaluate(tool, inputs)['allow'])

    def test_only_explicit_environment_probes_may_run_unanchored(self):
        for probe in ('which python3', 'uname -a', 'git --version', 'python3 --version'):
            with self.subTest(probe=probe):
                self.assertTrue(self.evaluate('Bash', {'command': probe})['allow'])
        for command in ('which python3 > out', './test --version', 'uname -a && make'):
            self.assert_denied('Bash', {'command': command}, self.worktree)

    def test_combination_with_any_direct_main_repo_reference_is_denied(self):
        main_file = shlex.quote(self.repo_file)
        for command in (
            f'cd {self.worktree_q} && git status && rm {main_file}',
            f'echo ready; cp file.py {main_file}',
            f'cd {self.worktree_q} && echo modified > {main_file}',
            f'cd {self.worktree_q} && node script.js --output={main_file}',
            f'cd {self.worktree_q} && python -c "open({main_file}, \'w\')"',
            f'cd {self.worktree_q} && make -C {main_file}',
        ):
            with self.subTest(command=command):
                self.assert_denied('run_command', {'CommandLine': command}, self.worktree_file)

    def test_shell_control_flow_cannot_fake_cd_or_reuse_git_c(self):
        for command in (
            f'echo "&&" cd {self.worktree_q} "&&" make',
            f'cd {self.worktree_q} || make',
            f'cd {self.worktree_q}; make',
            f'git -C {self.worktree_q} status > log',
            f'git -C {self.worktree_q} status && make',
            f'echo $(cd {self.worktree_q} && make)',
        ):
            with self.subTest(command=command):
                self.assert_denied('shell', {'cmd': command}, self.worktree)
        repo_traversal = shlex.quote(f'../{self.repo.name}/src/file.py')
        self.assert_denied('shell', {'cmd': f'cd {self.worktree_q} && touch {repo_traversal}'}, self.worktree_file)

    def test_checkout_anchor_rejects_shell_directory_changes_and_environment_overrides(self):
        root_q = shlex.quote(str(self.root))
        main_name_q = shlex.quote(self.repo.name)
        for command in (
            'cd - && pwd',
            'cd -P && pwd',
            'X=1 cd && pwd',
            f'CDPATH={root_q} cd {main_name_q} && pwd',
            f'export CDPATH={root_q} && cd {main_name_q} && pwd',
            'X=1 eval "pwd"',
            "alias cd='pwd'",
            'unset CDPATH',
            'source setup.sh',
            '. setup.sh',
            *(f'X=1 {name}=checkout git status' for name in (
                'CDPATH', 'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE', 'PWD', 'OLDPWD',
            )),
        ):
            with self.subTest(command=command):
                result = self.evaluate('shell', {'cmd': f'cd {self.worktree_q} && {command}'})
                self.assertFalse(result['allow'], result)
        result = self.evaluate('shell', {'cmd': f'echo x | cd {self.worktree_q} && git status'})
        self.assertFalse(result['allow'], result)

    def test_attached_short_options_are_checked_as_paths(self):
        repo_relative = shlex.quote(f'../{self.repo.name}')
        for command in (
            f'git -C{repo_relative} status',
            f'git -C{shlex.quote(str(self.repo))} status',
            f'make -f{repo_relative}/Makefile',
            f'make -f{shlex.quote(str(self.repo / "Makefile"))}',
        ):
            with self.subTest(command=command):
                result = self.evaluate('shell', {'cmd': f'cd {self.worktree_q} && {command}'})
                self.assertFalse(result['allow'], result)
        self.assertTrue(self.evaluate('shell', {'cmd': f'git -C{self.worktree_q} status'})['allow'])

    def test_nested_shells_validate_their_script_against_the_anchored_directory(self):
        repo_relative = shlex.quote(f'../{self.repo.name}')
        script = shlex.quote(f'cd {repo_relative} && pwd')
        for shell in ('sh', '/bin/bash', 'zsh', 'dash', 'ksh'):
            for flags in ('-c', '-ec', '-lc'):
                with self.subTest(shell=shell, flags=flags):
                    result = self.evaluate('shell', {'cmd': f'cd {self.worktree_q} && {shell} {flags} {script}'})
                    self.assertFalse(result['allow'], result)

        for script in (
            f'cd .. && cd {shlex.quote(self.repo.name)} && pwd',
            "sh -ec 'cd .. && pwd'",
            "echo $(pwd)",
            "cd - && pwd",
            '',
        ):
            with self.subTest(script=script):
                result = self.evaluate('shell', {'cmd': f'cd {self.worktree_q} && bash -lc {shlex.quote(script)}'})
                self.assertFalse(result['allow'], result)

        (self.worktree / 'src').mkdir()
        for command in (
            'X=1 Y=2 git status',
            'X=1 command cd ./src && git status',
            'make -f./Makefile',
            'bash -lc "cd ./src && git status"',
            "bash -ec \"sh -c 'git status'\"",
        ):
            with self.subTest(command=command):
                result = self.evaluate('shell', {'cmd': f'cd {self.worktree_q} && {command}'})
                self.assertTrue(result['allow'], result)

    def test_existing_terminal_can_be_polled_without_sending_input(self):
        self.assert_denied('send_command_input', {'CommandId': '1', 'Input': 'make'}, self.worktree)
        self.assert_denied('write_stdin', {'command_id': '1', 'input': 'make'}, self.worktree)
        self.assertTrue(self.evaluate('command_status', {'CommandId': '1'})['allow'])


if __name__ == '__main__':
    unittest.main()
