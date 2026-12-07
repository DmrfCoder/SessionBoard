import json
from pathlib import Path
import shlex
import tempfile
import unittest

from tatai.core.worktree_guard import (
    DEPLOY_HANDOFF_TAG,
    MAIN_READONLY_REASON,
    WORKTREE_CONTEXT_MARKER,
    build_worktree_prompt_context,
    detect_worktree_deploy_intent,
    evaluate_antigravity_tool_call,
    evaluate_main_readonly_guard,
    evaluate_worktree_deploy_command,
    extract_worktree_deploy_handoff,
    inject_worktree_prompt_context,
    strip_worktree_deploy_handoff_tag,
)


class MainReadonlyGuardTests(unittest.TestCase):
    def test_allows_only_recognized_reads(self):
        for tool, payload in (
            ('Read', {'file_path': '/repo/file'}), ('view_file', {}), ('Grep', {}), ('Glob', {}),
            ('Bash', {'command': 'git status --short'}), ('run_command', '{"CommandLine":"git log -2"}'),
            ('Bash', {'command': 'git -C "/Main Repo" diff --name-only'}),
            ('Bash', {'command': 'git show HEAD:README.md'}), ('Bash', {'command': 'git branch --list "feat/*"'}),
            ('Bash', {'command': 'ls -la'}), ('Bash', {'command': 'cat "with spaces.txt"'}),
            ('Bash', {'command': 'rg -n "a|b" src'}), ('Bash', {'command': 'grep -n abc file'}),
            ('Bash', {'command': 'head -n 5 file'}), ('Bash', {'command': 'tail -n 5 file'}),
            ('Bash', {'command': 'find . -name "*.py" -print'}), ('Bash', {'command': "sed -n '1,3p' file"}),
        ):
            with self.subTest(tool=tool, payload=payload):
                self.assertTrue(evaluate_main_readonly_guard(tool, payload, repo_root='/repo')['allow'])

    def test_fails_closed_for_unknown_tools_and_possible_shell_writes(self):
        for tool in ('Write', 'Edit', 'MultiEdit', 'NotebookEdit', 'Patch', 'Create', 'Delete',
                     'mcp__unknown__tool', 'Agent', 'send_command_input'):
            with self.subTest(tool=tool):
                self.assertEqual(evaluate_main_readonly_guard(tool, {}, repo_root='/repo')['reason'],
                                 MAIN_READONLY_REASON)
        for command in (
            'cat file > output', 'ls 2>&1', 'ls && cat a', 'cat a | head', 'ls\ncat a', 'ls; touch a',
            'ls "$(touch a)"', 'ls `touch a`', 'cat <(touch a)', 'ls &', 'echo nope >file',
            'sed -i "" "s/a/b/" file', 'sed -n "1w outfile" file', 'perl -pi -e s/a/b/ file',
            'rm a', 'mv a b', 'cp a b', 'mkdir a', 'touch a', 'find . -delete', 'find . -exec touch a {} +',
            'find . -fprint a', 'rg --pre=./script x', 'rg -nz x', 'make test', 'python -m unittest',
            'git branch new', 'git branch --list -D new', 'git branch -avM renamed',
            'git diff --output=result', 'git diff --outp=result', 'git diff --ext-diff',
            'git grep -O./script pattern', 'git grep --open-files-in-pager=./script pattern',
            'git -c alias.read=checkout read foo', 'env PATH=/tmp git status',
            *(f'git {verb} main' for verb in ('commit', 'checkout', 'reset', 'merge', 'rebase', 'stash',
                                             'clean', 'apply', 'cherry-pick', 'add', 'push')),
        ):
            with self.subTest(command=command):
                self.assertEqual(evaluate_main_readonly_guard('Bash', {'command': command},
                                                               repo_root='/repo')['reason'], MAIN_READONLY_REASON)
        self.assertFalse(evaluate_main_readonly_guard('Bash', {'command': 'ls', 'cmd': 'touch a'},
                                                      repo_root='/repo')['allow'])
        self.assertFalse(evaluate_main_readonly_guard('Bash', {'command': 'ls', 'env': {'PATH': '/repo'}},
                                                      repo_root='/repo')['allow'])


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
        self.assertIn('严禁在隔离区内直接覆盖安装', context)
        self.assertIn('待系统合回主干后再基于主干目录执行部署', context)
        injected = inject_worktree_prompt_context('修复登录', **scope)
        self.assertEqual(injected, context + '\n\n修复登录')
        self.assertEqual(inject_worktree_prompt_context(injected, **scope), injected)

    def deploy(self, command, tool='Bash'):
        return evaluate_worktree_deploy_command(
            tool, {'CommandLine': command, 'cwd': str(self.worktree)}, repo_root=self.repo,
            worktree_path=self.worktree, branch_name='tower/test', target_branch='main',
        )

    def test_recognizes_explicit_deployment_requests(self):
        for prompt in (
            '部署', '请发布到线上', '把这个版本部署到生产环境', '测试通过后部署',
            '修复登录并部署到生产环境', '改完以后基于主分支直接部署',
            '请在本机安装 Tower', '覆盖安装最新版', '先合并再发布',
            'Please deploy to production.', 'Fix the bug and deploy to staging',
            'Could you reinstall the desktop app?', 'Publish the new version to npm',
        ):
            with self.subTest(prompt=prompt):
                intent = detect_worktree_deploy_intent(prompt)
                self.assertTrue(intent['requested'])
                self.assertTrue(intent['deploy_summary'])

    def test_discussion_source_edits_and_negated_deployments_are_not_requests(self):
        for prompt in (
            '不要部署', '暂不发布', '先别上线', '禁止本轮部署', '改完后部署，等我确认',
            '先部署，再补测。不要实际部署', '排查部署失败', '修复部署脚本', '部署流程设计',
            '希望部署时基于主干执行', '我想知道怎么合回并发布', '部署成功了吗',
            '请设计一个部署流程：\n1. 合回主干。\n2. 部署到生产。', '发布部署流程文档', '发布公告',
            '安装依赖', '部署并发问题', '上线状态', 'Release notes', 'Publish the deployment guide',
            'Investigate deployment failures', 'Fix the deployment script',
            'Design a workflow to merge and deploy', 'Should we deploy after merging?',
            "Don't deploy, just build.", 'Do not deploy to production', 'Skip deployment',
            'Please verify the deployment', 'Run a local build', '> Please deploy to production',
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(detect_worktree_deploy_intent(prompt), {'requested': False})

    def test_handoff_requires_a_standalone_declaration_and_ignores_templates(self):
        summary = '合回后将当前版本部署到生产'
        tag = f'<{DEPLOY_HANDOFF_TAG}>{summary}</{DEPLOY_HANDOFF_TAG}>'
        reply = f'测试通过。\n\n{tag}'
        self.assertEqual(extract_worktree_deploy_handoff(reply), summary)
        self.assertEqual(strip_worktree_deploy_handoff_tag(reply), '测试通过。')
        for text in (
            build_worktree_prompt_context(self.worktree, self.repo),
            f'<{DEPLOY_HANDOFF_TAG}>部署要求摘要</{DEPLOY_HANDOFF_TAG}>',
            f'```xml\n{tag}\n```', f'`{tag}`', f'> {tag}', f'例如 {tag}', f'示例：\n{tag}',
            f'{tag}\n下一段说明', f'{tag}\n{tag}', f'<{DEPLOY_HANDOFF_TAG}>   </{DEPLOY_HANDOFF_TAG}>',
        ):
            with self.subTest(text=text):
                self.assertEqual(extract_worktree_deploy_handoff(text), '')

    def test_common_production_deployment_commands_block_without_blocking_builds(self):
        for command in (
            'npm publish', 'pnpm run deploy', 'yarn run release', 'bun run publish',
            'twine upload dist/*', 'cargo publish', 'gem push build.gem', 'poetry publish', 'uv publish',
            'vercel deploy --prod', 'netlify deploy --prod', 'wrangler deploy', 'fly deploy', 'flyctl deploy',
            'firebase --project demo deploy', 'serverless deploy', 'sls deploy', 'npx cdk deploy',
            'terraform -chdir=infra apply', 'pulumi up', 'helm install app ./chart', 'helm upgrade app ./chart',
            'kubectl --context prod apply -f app.yml', 'kubectl rollout restart deployment/app',
            'kubectl set image deployment/app app=image:latest', 'docker push prod/app',
            'gh release create v1', 'fastlane deploy', 'fastlane release', 'fastlane beta',
        ):
            with self.subTest(command=command):
                self.assertFalse(self.deploy(command)['allow'])
        for command in (
            'make build', 'npm run build', 'pnpm test', 'pytest', 'cargo build', 'docker build .',
            'vercel build', 'netlify deploy', 'terraform plan', 'helm template app ./chart',
            'kubectl rollout status deployment/app', 'gh release list', 'npm run test -- deploy',
        ):
            with self.subTest(command=command):
                self.assertTrue(self.deploy(command)['allow'])

    def test_deployment_commands_are_denied(self):
        for command in (
            './macos/scripts/install-app.sh --wait-idle',
            'bash ./install-app.sh --detach',
            'sudo env VERSION=1 make -C . macos-install',
            'make -j install-app',
            'make deploy publish release',
            './scripts/deploy-cloud.sh',
            'zsh ./scripts/publish-site.sh',
            'cp -R dist/Tower.app "/Applications/Tower.app"',
            'cp -R dist/Tower.app /Applications/',
            'mv /Applications/Tower.app /tmp/Tower.old.app',
            'rm -rf /Applications/Tower.app/Contents',
            'cd /Applications && rm -rf Tower.app',
            'bash macos/scripts/build-release-dmg.sh --keep-app --output-dir /Applications',
            'ditto dist/Tower.app /Applications/Tower.app',
            'rsync -a dist/Tower.app/ /Applications/Tower.app/',
            'printf x > /Applications/Tower.app/Contents/file',
            'launchctl kickstart -k gui/501/net.jofun.tower',
            'launchctl unload ~/Library/LaunchAgents/net.jofun.tower.plist',
            'rsync -az build/shell/ root@47.113.223.247:/srv/tower/root/tower/ > /tmp/log',
            'scp build/index.html jofun.net:/var/www/index.html',
            'scp build/index.html scp://root@jofun.net:2222/var/www/index.html',
            'rsync -a build/shell/ production:/srv/tower/root/tower/',
            'git status && bash --noprofile -lc "echo ready; zsh -c \'make deploy\'"',
            'sh -c "git status; make publish"',
            '(git status; make de\\\nploy) || true',
        ):
            with self.subTest(command=command):
                result = self.deploy(command, 'run_command')
                self.assertEqual(set(result), {'allow', 'reason', 'blocked_command', 'category'})
                self.assertFalse(result['allow'], result)
                self.assertEqual(result['category'], 'deploy')
                self.assertTrue(result['blocked_command'])
                self.assertIn('`main`', result['reason'])
                self.assertIn(str(self.repo), result['reason'])

    def test_development_and_read_only_commands_remain_allowed(self):
        for command in (
            'python -B -m unittest tests.test_worktree_core', 'pytest -q', 'node --check web/build.mjs',
            'make test', 'make test-js', 'make build', 'make build-check',
            'node web/build.mjs --shell --out /tmp/tower-test',
            'macos/scripts/build-release-dmg.sh --output-dir /tmp/pkg --keep-app',
            'git add . && git commit -m "make deploy" && git merge main',
            'make --directory deploy test', 'make test # ; make deploy',
            '(cd /Applications; true); cp dist/Tower.app local/',
            "cat <<'EOF'\nmake deploy\nEOF\nmake test",
            'cp /Applications/Tower.app/Contents/Info.plist /tmp/check.plist',
            'launchctl print gui/501/net.jofun.tower',
            'scp root@jofun.net:/srv/tower/root/tower/index.html /tmp/index.html',
            'rsync -a build/ staging:/tmp/tower-validation/',
        ):
            with self.subTest(command=command):
                self.assertTrue(self.deploy(command, 'shell')['allow'])
        self.assertTrue(self.deploy('make deploy', 'read_file')['allow'])

    def test_transfer_target_is_resolved_after_options_and_option_values(self):
        for command in (
            'rsync -az build/shell-tower/ root@47.113.223.247:/srv/tower/root/tower/ --delete',
            'rsync -a dist/Tower.app/ /Applications/Tower.app/ --delete',
            'rsync -aze ssh --exclude "*.map" build/ jofun.net:/srv/tower/ --filter "merge /tmp/filter"',
            'rsync -a build/ jofun.net:/srv/tower/ --exclude=*.map',
            'scp -i /tmp/key build/index.html jofun.net:/srv/tower/index.html -P 2222',
            'cp -R dist/Tower.app /Applications/ -f',
            'mv dist/Tower.app /Applications/Tower.app -f',
            'ditto dist/Tower.app /Applications/Tower.app --arch arm64 --norsrc',
            'rsync --exclude "*.map" -- -build/ jofun.net:/srv/tower/',
        ):
            with self.subTest(command=command):
                self.assertFalse(self.deploy(command)['allow'])
        for command in (
            'scp -P 2222 root@jofun.net:/srv/tower/index.html /tmp/index.html -i /tmp/key',
            'scp -P2222 root@jofun.net:/srv/tower/index.html /tmp/index.html',
            'rsync -azvP root@jofun.net:/srv/tower/ /tmp/snapshot --exclude /srv/tower',
            'rsync -aze"ssh -p 2222" root@jofun.net:/srv/tower/ /tmp/snapshot --delete',
            'cp /Applications/Tower.app/Contents/Info.plist /tmp/check.plist -f',
            'ditto build/ /tmp/snapshot --bom /Applications/Tower.app/Contents/files.bom',
            'rsync --exclude "*.map" -- root@jofun.net:/srv/tower/ -snapshot',
        ):
            with self.subTest(command=command):
                self.assertTrue(self.deploy(command)['allow'])

    def test_shell_options_source_and_release_output_are_checked(self):
        for command in (
            'bash -euo pipefail -c "make macos-install"',
            'bash -oc pipefail "make macos-install"',
            'zsh -o pipefail -c "./macos/scripts/install-app.sh"',
            'bash -o errexit ./macos/scripts/install-app.sh',
            'sh +o xtrace -- ./macos/scripts/install-app.sh',
            'source ./macos/scripts/install-app.sh',
            '. ./macos/scripts/install-app.sh',
            'source -- ./macos/scripts/install-app.sh',
            './macos/scripts/build-release-dmg.sh --output-dir=/Applications',
            'zsh -o pipefail ./macos/scripts/build-release-dmg.sh --keep-app --output-dir=/Applications',
        ):
            with self.subTest(command=command):
                self.assertFalse(self.deploy(command)['allow'])
        for command in (
            'bash -euo pipefail -c "make test"',
            'bash -o errexit ./scripts/test.sh',
            'bash -s ./macos/scripts/install-app.sh < ./scripts/test.sh',
            'source ./scripts/setup.sh',
            'bash ./macos/scripts/build-release-dmg.sh --output-dir=/tmp/pkg --keep-app',
        ):
            with self.subTest(command=command):
                self.assertTrue(self.deploy(command)['allow'])

    def test_executed_command_substitutions_are_checked(self):
        for command in (
            'echo "$(make macos-install)"',
            'echo "\x60make macos-install\x60"',
            'VERSION="$(make deploy)" printf "%s\\n" ready',
            'echo $(make macos-install)',
            'echo "\x60make macos-install\x60" > /tmp/result',
            'echo "$(bash -euo pipefail -c "make macos-install")"',
            'echo "$(printf "%s" "$(source ./macos/scripts/install-app.sh)")"',
            r'bash -c "echo \"\$(make macos-install)\""',
            'cat <<"$(echo END)"\nbody\n$(echo END)\nmake macos-install',
        ):
            with self.subTest(command=command):
                self.assertFalse(self.deploy(command)['allow'])
        for command in (
            'echo "$(git status --short)"',
            'echo "\x60git rev-parse HEAD\x60"',
            "echo '$(make deploy) \x60make deploy\x60'",
            'echo "\\$(make deploy) \\\x60make deploy\\\x60"',
            'echo "$(printf \'%s\' \'$(make deploy)\')"',
            "cat <<'EOF'\n$(make deploy)\nEOF\nmake test",
            'make test # "$(make deploy)"',
        ):
            with self.subTest(command=command):
                self.assertTrue(self.deploy(command)['allow'])

    def test_antigravity_checks_deployment_after_worktree_path_validation(self):
        result = evaluate_antigravity_tool_call(
            'run_command', {'command': 'make test && bash -c "make deploy"', 'cwd': str(self.worktree)},
            repo_root=self.repo, worktree_path=self.worktree, branch_name='tower/test', target_branch='main',
        )
        self.assertEqual(result, self.deploy('make deploy'))
        result = self.evaluate('Bash', {'command': 'make deploy', 'cwd': str(self.repo)})
        self.assertEqual(result['category'], 'command')
        self.assertFalse(result['allow'])
        self.assertTrue(self.evaluate('Bash', {'command': 'make test', 'cwd': str(self.worktree)})['allow'])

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
