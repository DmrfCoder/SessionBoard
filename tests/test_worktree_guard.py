import json
from pathlib import Path
import shlex
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch

scripts_path = str(Path(__file__).resolve().parents[1] / 'scripts')
if scripts_path not in sys.path:
    sys.path.insert(0, scripts_path)

from tatai.core.worktree_guard import (
    _is_shell_syntax_check,
    CANCEL_DEPLOY_CALLBACK_TAG,
    DEPLOY_HANDOFF_TAG,
    MERGE_HANDOFF_TAG,
    MAIN_READONLY_REASON,
    WORKTREE_CONTEXT_MARKER,
    WORKTREE_DEPLOY_CONSTRAINT,
    build_deploy_callback_guidance,
    build_worktree_prompt_context,
    build_worktree_status_block,
    detect_worktree_deploy_intent,
    detect_worktree_post_deploy_continue,
    evaluate_antigravity_tool_call,
    evaluate_main_readonly_guard,
    evaluate_worktree_deploy_command,
    extract_worktree_deploy_handoff,
    inject_worktree_prompt_context,
    parse_worktree_deploy_callback_cancel,
    parse_worktree_deploy_handoff,
    parse_worktree_delivery_decision,
    parse_worktree_merge_handoff,
    strip_worktree_deploy_callback_cancel,
    strip_worktree_deploy_handoff_tag,
    strip_trailing_worktree_deploy_handoff_tag,
    strip_worktree_merge_handoff_tag,
    worktree_deploy_declined,
)


class DeployCallbackGuardTests(unittest.TestCase):
    def test_parses_and_strips_only_the_trailing_control_tag(self):
        tag = CANCEL_DEPLOY_CALLBACK_TAG
        for control, expected in (
            (f'<{tag} />', (None, None, '')),
            (f'<{tag} batch_seq="5" />', (5, None, '')),
            (f'<{tag} batch_id="batch-5" batch_seq="5">人工接手验收</{tag}>', (5, 'batch-5', '人工接手验收')),
        ):
            with self.subTest(control=control):
                reply = f'已收到。\r\n\r\n{control}\r\n'
                seq, batch_id, reason = expected
                self.assertEqual(parse_worktree_deploy_callback_cancel(reply), {
                    'requested': True, 'batch_seq': seq, 'batch_id': batch_id, 'reason': reason,
                })
                self.assertEqual(strip_worktree_deploy_callback_cancel(reply), '已收到。')

    def test_ignores_examples_and_markup_without_stripping_display_text(self):
        name = CANCEL_DEPLOY_CALLBACK_TAG
        tag = f'<{name} batch_seq="5" />'
        for reply in (
            f'示例：\n\n{tag}', f'Example:\n{tag}', f'\x60\x60\x60xml\n{tag}\n\x60\x60\x60',
            f'~~~xml\n{tag}', f'> {tag}', f'    {tag}', f'\x60{tag}\x60',
            f'说明 {tag}', f'{tag}\n继续说明', f'{tag}\n{tag}',
            f'<{name} batch_seq="zero" />', f'<{name} batch_id="" />',
            f'<{name} batch_seq="5" batch_seq="6" />', f'<{name} batch_no="5" />',
        ):
            with self.subTest(reply=reply):
                self.assertEqual(parse_worktree_deploy_callback_cancel(reply), {
                    'requested': False, 'batch_seq': None, 'batch_id': None, 'reason': '',
                })
                self.assertEqual(strip_worktree_deploy_callback_cancel(reply), reply)
        reply = f'示例：\n> {tag}\n\n已收到。\n{tag}'
        self.assertTrue(parse_worktree_deploy_callback_cancel(reply)['requested'])
        self.assertEqual(strip_worktree_deploy_callback_cancel(reply), f'示例：\n> {tag}\n\n已收到。')

    def test_guidance_requires_explicit_intent_and_uses_known_batch_number(self):
        for state, seq in (('armed', None), ('pending', 5)):
            with self.subTest(state=state):
                guidance = '\n'.join(build_deploy_callback_guidance({'state': state, 'batch_seq': seq}))
                self.assertIn('普通追问不会取消回调', guidance)
                self.assertIn('用户本轮明确要求', guidance)
                attr = ' batch_seq="5"' if seq else ''
                self.assertIn(f'<{CANCEL_DEPLOY_CALLBACK_TAG}{attr} />', guidance)
        self.assertEqual(build_deploy_callback_guidance({'state': 'canceled'}), [])


class DeployHandoffDisplayTests(unittest.TestCase):
    def test_strips_only_valid_standalone_trailing_deploy_handoffs(self):
        for attrs in ('', ' continue="true"'):
            with self.subTest(attrs=attrs):
                tag = f'<{DEPLOY_HANDOFF_TAG}{attrs}>部署 `Tower.app` 并核验首页</{DEPLOY_HANDOFF_TAG}>'
                reply = f'已验证。\r\n\r\n{tag}\r\n \t'
                self.assertTrue(parse_worktree_deploy_handoff(reply)['summary'])
                self.assertEqual(strip_trailing_worktree_deploy_handoff_tag(reply), '已验证。')
        self.assertIsNone(strip_trailing_worktree_deploy_handoff_tag(None))

    def test_preserves_rejected_declarations_and_examples(self):
        tag = f'<{DEPLOY_HANDOFF_TAG}>部署到预发</{DEPLOY_HANDOFF_TAG}>'
        for reply in (
            f'{tag}\n后续说明', f'已验证。 {tag}', f'{tag}\n{tag}',
            f'<{DEPLOY_HANDOFF_TAG}>{tag}</{DEPLOY_HANDOFF_TAG}>',
            f'<{DEPLOY_HANDOFF_TAG}>部署要求摘要</{DEPLOY_HANDOFF_TAG}>',
            f'<{DEPLOY_HANDOFF_TAG}>...</{DEPLOY_HANDOFF_TAG}>',
            f'<{DEPLOY_HANDOFF_TAG}>',
            f'<{DEPLOY_HANDOFF_TAG} continue=>部署</{DEPLOY_HANDOFF_TAG}>',
            f'<{DEPLOY_HANDOFF_TAG} continue=yes continue=no>部署</{DEPLOY_HANDOFF_TAG}>',
            f'```xml\n{tag}\n```', f'~~~xml\n{tag}', f'`{tag}`',
            f'> {tag}', f'    {tag}', f'示例：\n\n{tag}', f'Example:\n{tag}', f'例如 {tag}',
        ):
            with self.subTest(reply=reply):
                self.assertEqual(strip_trailing_worktree_deploy_handoff_tag(reply), reply)
        example = f'示例：\n> {tag}\n\n已验证。'
        self.assertEqual(strip_trailing_worktree_deploy_handoff_tag(f'{example}\n{tag}'), example)

    def test_projection_hides_deploy_and_cancel_tails_without_changing_source(self):
        from tatai.core import transcripts

        deploy = f'<{DEPLOY_HANDOFF_TAG} continue="true">部署并核验首页</{DEPLOY_HANDOFF_TAG}>'
        cancel = f'<{CANCEL_DEPLOY_CALLBACK_TAG} batch_seq="1" />'
        texts = [
            f'已验证。\n{deploy}', f'已验证。\n{deploy}\n{cancel}', f'已验证。\n{cancel}\n{deploy}',
            deploy + '\n继续说明', deploy + '\n' + deploy,
            f'<{DEPLOY_HANDOFF_TAG}>部署要求摘要</{DEPLOY_HANDOFF_TAG}>',
            f'<{DEPLOY_HANDOFF_TAG}>', f'示例：\n{deploy}', f'> {deploy}', f'```xml\n{deploy}\n```',
        ]
        messages = [{'role': 'assistant', 'text': text} for text in texts]
        messages.append({'role': 'user', 'text': deploy})
        source = {'messages': messages}
        self.assertTrue(transcripts._has_worktree_control_tag(messages[0]))
        self.assertFalse(transcripts._has_worktree_control_tag(messages[-1]))
        with patch.object(transcripts, '_read_session_transcript', return_value=source), \
                patch.object(transcripts, '_with_worktree_conflict_messages', side_effect=lambda _b, _s, result: result), \
                patch.object(transcripts, 'with_system_trigger_messages', side_effect=lambda _b, _s, result: result):
            projected = transcripts._read_projected_transcript(
                object(), 'session', set(), {}, ledger_only=False,
                include_question_cards=False, copy_result=False, deployments={},
            )
        self.assertEqual([message['text'] for message in projected['messages']],
                         ['已验证。'] * 3 + texts[3:] + [deploy])
        self.assertEqual([message['text'] for message in source['messages']], texts + [deploy])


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

    def evaluate(self, tool, inputs, *, supports_overwrite=False):
        result = evaluate_antigravity_tool_call(
            tool, inputs, repo_root=self.repo, worktree_path=self.worktree, supports_overwrite=supports_overwrite,
        )
        self.assertEqual(set(result) - {'overwrite'}, {'allow', 'reason', 'mapped_path', 'category'})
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
        self.assertIn('取得真实回执后自动唤醒本会话，由你输出最终验收回复', context)
        self.assertIn('请勿宣称已上线', context)
        self.assertIn(f'<{DEPLOY_HANDOFF_TAG} continue="true">', context)
        for rules in (context, WORKTREE_DEPLOY_CONSTRAINT, self.deploy('npm publish')['reason']):
            self.assertIn('源码、配置或构建产物', rules)
            self.assertIn('不依赖当前代码仓合回的独立外部平台操作', rules)
            self.assertIn('经用户本轮明确授权', rules)
            self.assertIn('无需合回主干，也不要添加部署交接标签', rules)
        injected = inject_worktree_prompt_context('修复登录', **scope)
        self.assertEqual(injected, context + '\n\n修复登录')
        self.assertEqual(inject_worktree_prompt_context(injected, **scope), injected)

    def test_context_switches_deploy_authority_without_changing_isolation_rules(self):
        scope = {'repo_root': self.repo, 'worktree_path': self.worktree, 'branch_name': 'tower/test'}
        explicit = inject_worktree_prompt_context('修复登录', **scope, auto_deploy=False)
        automatic = inject_worktree_prompt_context('修复登录', **scope, auto_deploy=True)
        held = inject_worktree_prompt_context('修复登录', **scope, auto_merge=False, auto_deploy=True)
        explicit_guidance = '若用户本轮明确要求基于当前代码仓部署、发包或覆盖安装'
        self.assertIn(explicit_guidance, explicit)
        self.assertIn('自动部署已关闭', explicit)
        self.assertIn('已授权你自主决定何时合回主干与部署', automatic)
        self.assertIn('无需询问是否部署', automatic)
        self.assertNotIn(explicit_guidance, automatic)
        self.assertIn('未开启自动合回', held)
        self.assertNotIn('已授权你自主决定', held)
        self.assertEqual(held, inject_worktree_prompt_context('修复登录', **scope, auto_merge=False))
        for guidance in (explicit, automatic, held):
            self.assertIn('严禁在隔离区内直接覆盖安装', guidance)
            self.assertIn('不依赖当前代码仓合回的独立外部平台操作', guidance)
        for guidance in (explicit, automatic):
            self.assertIn(f'<{MERGE_HANDOFF_TAG} />', guidance)
            self.assertIn('Demo 预览、未验收、等待用户确认或用户要求暂缓', guidance)
            self.assertIn('上线对象是主干最新提交', guidance)
            self.assertIn('隔离分支没有新改动且仅凭自动部署授权时，只有该提交尚未成功部署才会执行', guidance)
            self.assertIn('请求会被拒绝并写明原因', guidance)
            self.assertIn('重新部署同一提交须由用户明确下令', guidance)
            self.assertIn('每个部署交接标签的执行或拒绝结果', guidance)
            self.assertIn('收到拒绝后不要等待部署回执', guidance)
            self.assertIn('请勿宣称已上线', guidance)
            self.assertIn('取得真实回执后自动唤醒本会话', guidance)
            self.assertIn(f'<{DEPLOY_HANDOFF_TAG} continue="true">', guidance)
        self.assertEqual(inject_worktree_prompt_context(automatic, **scope, auto_deploy=True), automatic)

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
            '修复看板筛选并部署到生产', '优化会话看板并发布到线上',
            '帮我部署会话看板', '请再次部署到生产', '验证通过后发包',
            '在风神建表，然后发布会话看板', '在风神建表。请发布到线上',
            'Create the dataset and release the new app to production',
            'Deploy the data sync service to production', '请部署数据同步服务',
        ):
            with self.subTest(prompt=prompt):
                intent = detect_worktree_deploy_intent(prompt)
                self.assertTrue(intent['requested'])
                self.assertTrue(intent['deploy_summary'])

    def test_independent_platform_operations_do_not_trigger_deployment(self):
        for prompt in (
            '在风神建表并上线', '用风神建表，然后发布', '在风神建表。上线后继续验收',
            '请发布这张用户画像数据表', '请上线当前的清洗任务', '上线新建的白名单',
            '发布刚配置好的告警', '上线该数据源', '发布风神看板并上线',
            '发布上述工单', '上线这批数据同步任务', '发布那份多维表格', '发布我们的群通知',
            '上线最新的监控项', '创建实验，然后发布', '发布实验到生产',
            'Publish the new sales dashboard', 'Release our updated sync job',
            'Publish that dataset', 'Deploy a data pipeline', 'Publish the rule and go live',
            'Create a table and publish', 'Configure the new feature flag, then go live',
            'Deploy our updated whitelist', 'Publish the wiki', 'Release the new form',
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(detect_worktree_deploy_intent(prompt), {'requested': False})
                self.assertFalse(detect_worktree_post_deploy_continue(prompt))

    def test_deployment_waits_for_human_approval_but_not_in_turn_checks(self):
        deferred = (
            '满意了再部署到生产', '确认后再部署', '等我拍板再上线', '等用户确认后直接发布到线上',
            'review 后再部署', '看完再部署', '我看完再发', '先出 Demo 给我预览，再部署到生产',
            '先出一个 Demo，给我看看，再发布到线上', '确认后再部署，部署完成后继续验收',
            'After approval, deploy to staging', 'Once confirmed, please deploy to production',
            'Please deploy to production after I approve', 'Deploy when the user approves',
        )
        for prompt in deferred:
            with self.subTest(prompt=prompt):
                self.assertEqual(detect_worktree_deploy_intent(prompt), {'requested': False})
                self.assertFalse(detect_worktree_post_deploy_continue(prompt))
        for prompt in (
            '改完后再部署到生产', '修好后再部署', '测试通过后再发布', '合回主干后再部署',
            'After tests pass, deploy to staging', '等我确认后再上线。请现在部署到预发。',
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(detect_worktree_deploy_intent(prompt)['requested'])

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

    def test_deployment_negation_covers_actions_in_chinese_lists(self):
        for prompt in (
            '严禁重跑V26、启动GrowthGT、修改源码测试冻结输入、触碰主仓现网、提交合并部署',
            '禁止修改主仓、提交推送或部署上线',
            '不得修改源码、发包', '切勿发布到线上', '勿覆盖安装 Tower',
            '请先测试。严禁部署到生产。部署完成后继续验收',
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(worktree_deploy_declined(prompt))
                self.assertEqual(detect_worktree_deploy_intent(prompt), {'requested': False})

    def test_non_deployment_negation_does_not_cross_clause_boundaries(self):
        for prompt in (
            '严禁修改主仓，改完测试通过后帮我部署上线',
            '严禁修改主仓、触碰现网，改完测试通过后帮我部署上线',
            '不得修改主仓、改动配置。请发布到线上',
            '切勿修改主仓、修改部署脚本；请部署到预发',
            '勿修改主仓、触碰现网. Please deploy to staging',
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(worktree_deploy_declined(prompt))
                self.assertTrue(detect_worktree_deploy_intent(prompt)['requested'])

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

    def test_handoff_keeps_operators_and_reads_continue_attribute(self):
        summary = '发布预发，基础健康核验 L2>=80%、耗时<30m、回落<=1次，预发 -> 生产 => 复核 > 2轮'
        for value in ('"true"', "'TrUe'", '1', 'yes', '"false"'):
            with self.subTest(value=value):
                tag = f'<{DEPLOY_HANDOFF_TAG} CoNtInUe={value}>{summary}</{DEPLOY_HANDOFF_TAG}>'
                reply = f'交接格式已修复。\r\n\r\n{tag}\r\n \t'
                result = parse_worktree_deploy_handoff(reply)
                self.assertEqual(result, {
                    'summary': summary, 'continue_after_deploy': value != '"false"',
                    'post_verify': [], 'post_verify_auto_close': False,
                    'post_verify_declared': False, 'explicit_disabled': False,
                    'rejected_reason': '', 'warning': '',
                })
                self.assertEqual(extract_worktree_deploy_handoff(reply), summary)
                self.assertEqual(strip_worktree_deploy_handoff_tag(reply), '交接格式已修复。')

    def test_handoff_diagnoses_rejected_declarations(self):
        opening, closing = f'<{DEPLOY_HANDOFF_TAG}>', f'</{DEPLOY_HANDOFF_TAG}>'
        valid = opening + '部署到预发' + closing
        for text, reason in (
            (opening, 'invalid_tag'),
            (f'<{DEPLOY_HANDOFF_TAG} continue=>部署{closing}', 'invalid_tag'),
            (f'<{DEPLOY_HANDOFF_TAG} continue=yes continue=no>部署{closing}', 'duplicate_continue'),
            (f'{opening}{valid}{closing}', 'multiple_tags'),
            (f'{valid}\n{valid}', 'multiple_tags'),
            (f'{valid}\n已经完成', 'not_trailing'),
            (f'处理完成 {valid}', 'not_trailing'),
            (f'{opening}<部署要求摘要>{closing}', 'placeholder_summary'),
        ):
            with self.subTest(text=text):
                result = parse_worktree_deploy_handoff(text)
                self.assertEqual(result['summary'], '')
                self.assertFalse(result['continue_after_deploy'])
                self.assertEqual(result['rejected_reason'], reason)
                self.assertIn('发布交接未生效', result['warning'])

    def test_handoff_ignores_examples_and_markdown_quotes_without_warning(self):
        malformed = f'<{DEPLOY_HANDOFF_TAG} continue='
        for text in (
            f'例如 {malformed}', f'下面是模板：\n\n{malformed}',
            f'Example:\n{malformed}', f'> {malformed}', f'    {malformed}',
            f'\x60\x60{malformed}\x60\x60',
            f'\x60\x60\x60\x60xml\n\x60\x60\x60\n{malformed}\n\x60\x60\x60\x60',
            f'~~~ xml\n{malformed}', f'{WORKTREE_CONTEXT_MARKER}\n{malformed}',
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_worktree_deploy_handoff(text), {
                    'summary': '', 'continue_after_deploy': False, 'rejected_reason': '', 'warning': '',
                    'post_verify': [], 'post_verify_auto_close': False,
                    'post_verify_declared': False, 'explicit_disabled': False,
                })
        handoff = f'<{DEPLOY_HANDOFF_TAG}>部署 \x60Tower.app\x60</{DEPLOY_HANDOFF_TAG}>'
        reply = f'示例：\n> {malformed}\n\n已完成修改。\n{handoff}'
        self.assertEqual(extract_worktree_deploy_handoff(reply), '部署 \x60Tower.app\x60')
        self.assertIn(f'> {malformed}', strip_worktree_deploy_handoff_tag(reply))

    def test_merge_handoff_only_strips_a_valid_standalone_tail(self):
        opening, closing = f'<{MERGE_HANDOFF_TAG}>', f'</{MERGE_HANDOFF_TAG}>'
        empty_tag = f'<{MERGE_HANDOFF_TAG} />'
        for tag, summary in ((empty_tag, ''), (opening + closing, ''), (opening + '核验 `A` 通过' + closing, '核验 `A` 通过')):
            with self.subTest(tag=tag):
                text = '已验证。\r\n\r\n' + tag + '\r\n'
                self.assertEqual(parse_worktree_merge_handoff(text), {
                    'requested': True, 'summary': summary, 'rejected_reason': '', 'warning': '',
                })
                self.assertEqual(strip_worktree_merge_handoff_tag(text), '已验证。')
        for text, reason in (
            (opening, 'invalid_tag'), (f'<{MERGE_HANDOFF_TAG} mode="force" />', 'invalid_tag'),
            (f'{empty_tag}\n{empty_tag}', 'multiple_tags'), (opening + empty_tag + closing, 'multiple_tags'),
            (f'附在同一行 {empty_tag}', 'not_trailing'), (f'{empty_tag}\n后续正文', 'not_trailing'),
            (f'示例：\n{empty_tag}', ''), (f'> {empty_tag}', ''), (f'    {empty_tag}', ''),
            (f'`{empty_tag}`', ''), (f'```xml\n{empty_tag}\n```', ''),
        ):
            with self.subTest(text=text):
                parsed = parse_worktree_merge_handoff(text)
                self.assertFalse(parsed['requested'])
                self.assertEqual(parsed['rejected_reason'], reason)
                self.assertEqual(bool(parsed['warning']), bool(reason))
                self.assertEqual(strip_worktree_merge_handoff_tag(text), text)
        explanation = f'示例：\n{empty_tag}\n\n修改已经验证。'
        self.assertEqual(strip_worktree_merge_handoff_tag(f'{explanation}\n{empty_tag}'), explanation)

    def test_delivery_decision_rejects_conflicting_tags_and_preserves_reasons(self):
        merge = f'<{MERGE_HANDOFF_TAG} />'
        deploy = f'<{DEPLOY_HANDOFF_TAG} continue="true">预发并核验首页</{DEPLOY_HANDOFF_TAG}>'
        for text in (f'{merge}\n{deploy}', f'{deploy}\n{merge}'):
            with self.subTest(text=text):
                decision = parse_worktree_delivery_decision(text)
                self.assertEqual((decision['action'], decision['rejected_reason']), ('hold', 'conflicting_tags'))
                self.assertEqual(decision['warning'], '交付交接未生效：不能同时输出合回标签与部署交接标签。')
        for example in (f'`{merge}`', f'示例：\n{merge}', f'> {merge}'):
            decision = parse_worktree_delivery_decision(f'{example}\n\n交付已就绪。\n{deploy}')
            self.assertEqual((decision['action'], decision['summary'], decision['continue_after_deploy']),
                             ('deploy', '预发并核验首页', True))
        self.assertEqual(parse_worktree_delivery_decision(f'Example:\n{deploy}\n\n验证通过。\n{merge}')['action'], 'merge')
        self.assertEqual(parse_worktree_delivery_decision('请先确认预览')['action'], 'hold')
        for tag in (f'<{MERGE_HANDOFF_TAG}>', f'<{DEPLOY_HANDOFF_TAG}>'):
            decision = parse_worktree_delivery_decision(tag)
            self.assertEqual((decision['action'], decision['rejected_reason']), ('hold', 'invalid_tag'))
            self.assertTrue(decision['warning'])
            self.assertIn('deploy_parsed', decision)
            self.assertIn('merge_parsed', decision)

    def test_delivery_decision_accepts_only_a_valid_trailing_callback_cancel(self):
        merge = f'<{MERGE_HANDOFF_TAG} />'
        deploy = f'<{DEPLOY_HANDOFF_TAG} continue="true">部署并核验首页</{DEPLOY_HANDOFF_TAG}>'
        cancel = '<tower-cancel-deploy-callback batch_seq="1" />'
        for action, tag in (('merge', merge), ('deploy', deploy)):
            for tags in ((tag, cancel), (cancel, tag)):
                with self.subTest(action=action, tags=tags):
                    reply = '\n'.join(('已验收。', *tags))
                    self.assertEqual(parse_worktree_delivery_decision(reply), parse_worktree_delivery_decision(tag))
        for tail in (cancel.replace('"1"', '"0"'), f'> {cancel}', f'`{cancel}`'):
            decision = parse_worktree_delivery_decision(f'{merge}\n{tail}')
            self.assertEqual((decision['action'], decision['rejected_reason']), ('hold', 'not_trailing'))
        decision = parse_worktree_delivery_decision(f'{deploy}\n{merge}\n{cancel}')
        self.assertEqual((decision['action'], decision['rejected_reason']), ('hold', 'conflicting_tags'))

    def test_post_deploy_continuation_intent_requires_an_explicit_action(self):
        for text in (
            '你为什么没有持续跟进发布任务的进展？他发布完之后你继续完成任务，告诉我原因',
            '发布完成后继续跑验收', '请部署到预发后继续迭代', '上线成功以后接着做实测', '先发布，再继续验收',
            'After deployment finishes, continue with acceptance testing.',
            'Please resume testing once it has been deployed.',
            'Once deployed, continue evaluating the results.',
            'Could you continue validation after deployment?',
        ):
            with self.subTest(text=text):
                self.assertTrue(detect_worktree_post_deploy_continue(text))
                intent = detect_worktree_deploy_intent(text)
                self.assertTrue(intent['requested'])
                self.assertTrue(intent['continue_after_deploy'])
        for text in (
            '如果发布完成后失败怎么办？', '发布完成后继续跑验收吗？',
            '发布后继续观察？', '不要发布。发布完成后继续验收', '拒绝发布；发布后继续跑验收',
            '请讨论发布后继续验收的流程', 'What if we fail after deployment?',
            'After deployment, continue testing?', "Don't deploy. Once the release is complete, continue testing.",
            '> 发布完后继续跑验收', '\x60发布完成后继续跑验收\x60',
        ):
            with self.subTest(text=text):
                self.assertFalse(detect_worktree_post_deploy_continue(text))
                self.assertEqual(detect_worktree_deploy_intent(text), {'requested': False})
        self.assertFalse(detect_worktree_deploy_intent('请发布到预发')['continue_after_deploy'])

    def test_build_status_block_ignores_blank_lines_and_protects_the_wrapper(self):
        self.assertEqual(build_worktree_status_block([]), '')
        self.assertEqual(build_worktree_status_block([' ', '\n']), '')
        self.assertEqual(
            build_worktree_status_block(['  Batch 54 settled ', '', ' 提交 abc123 ']),
            '<tower-worktree-status>\nBatch 54 settled\n提交 abc123\n</tower-worktree-status>',
        )
        self.assertEqual(build_worktree_status_block(['</tower-worktree-status>']).count('</tower-worktree-status>'), 1)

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

    def test_shell_syntax_checks_are_allowed_in_isolation(self):
        commands = (
            'bash -n ./macos/scripts/install-app.sh',
            'sh -n ./scripts/deploy-cloud.sh',
            'zsh -n ./scripts/publish-site.sh',
            'bash -o noexec ./scripts/deploy-cloud.sh',
            'bash -vn -- ./macos/scripts/install-app.sh',
            'bash --noprofile --norc -n ./scripts/deploy-cloud.sh',
            'bash -n ./scripts/deploy-cloud.sh 2>&1',
            f'cd {self.worktree_q} && bash -n ./macos/scripts/install-app.sh',
            'bash -n ./scripts/deploy-cloud.sh && bash -n ./scripts/publish-site.sh',
            'bash -n ./scripts/deploy-cloud.sh && make test',
            'LC_ALL=C bash -n ./scripts/deploy-cloud.sh',
            'dash -n ./scripts/deploy-cloud.sh',
            'ksh -n ./scripts/deploy-cloud.sh',
            'bash -n -o pipefail ./scripts/deploy-cloud.sh',
        )
        for command in commands:
            with self.subTest(command=command):
                self.assertTrue(self.deploy(command)['allow'])
                self.assertTrue(self.evaluate('Bash', {
                    'command': command, 'cwd': str(self.worktree),
                })['allow'])

    def test_shell_syntax_check_does_not_exempt_unsafe_invocations(self):
        commands = (
            'bash -n +n ./scripts/deploy-cloud.sh',
            'bash -n +o noexec ./scripts/deploy-cloud.sh',
            'bash -o noexec +o noexec ./scripts/deploy-cloud.sh',
            'bash -nc ./scripts/deploy-cloud.sh',
            'bash -n -c "./scripts/deploy-cloud.sh"',
            'bash -n -s ./scripts/deploy-cloud.sh',
            'bash -ni ./scripts/deploy-cloud.sh',
            'bash -nl ./scripts/deploy-cloud.sh',
            'bash --login -n ./scripts/deploy-cloud.sh',
            'bash --rcfile init.sh -n ./scripts/deploy-cloud.sh',
            'bash --init-file init.sh -n ./scripts/deploy-cloud.sh',
            'bash --emulate sh -n ./scripts/deploy-cloud.sh',
            'BASH_ENV=init.sh bash -n ./scripts/deploy-cloud.sh',
            'ENV=init.sh sh -n ./scripts/deploy-cloud.sh',
            'ZDOTDIR=/tmp/z zsh -n ./scripts/deploy-cloud.sh',
            'SHELLOPTS=xtrace bash -n ./scripts/deploy-cloud.sh',
            'BASHOPTS=extdebug bash -n ./scripts/deploy-cloud.sh',
            'GIT_CONFIG_COUNT=1 bash -n ./scripts/deploy-cloud.sh',
            'LD_PRELOAD=x bash -n ./scripts/deploy-cloud.sh',
            'DYLD_INSERT_LIBRARIES=x bash -n ./scripts/deploy-cloud.sh',
            'env bash -n ./scripts/deploy-cloud.sh',
            'sudo bash -n ./scripts/deploy-cloud.sh',
            'exec bash -n ./scripts/deploy-cloud.sh',
            'nohup bash -n ./scripts/deploy-cloud.sh',
            'command bash -n ./scripts/deploy-cloud.sh',
            'builtin bash -n ./scripts/deploy-cloud.sh',
            'bash -n ./scripts/deploy-cloud.sh > out.log',
            'bash -n ./scripts/deploy-cloud.sh > /Applications/Tower.app/x',
            'bash -n ./scripts/deploy-cloud.sh "$(make deploy)"',
            'bash -n "$(make deploy)"',
            'bash -n ./scripts/deploy-cloud.sh extra',
            'bash -n ./scripts/deploy-cloud.sh && ./scripts/deploy-cloud.sh',
            'bash -n ./macos/scripts/build-release-dmg.sh --output-dir /Applications',
            'source ./scripts/deploy-cloud.sh',
            '. ./scripts/deploy-cloud.sh',
            'bash -nf ./scripts/deploy-cloud.sh',
            'bash --unknown -n ./scripts/deploy-cloud.sh',
            'bash -no xtrace ./scripts/deploy-cloud.sh extra',
            'bash -on noexec ./scripts/deploy-cloud.sh',
        )
        for command in commands:
            with self.subTest(command=command):
                self.assertFalse(self.deploy(command)['allow'])
                self.assertFalse(evaluate_antigravity_tool_call('Bash', {
                    'command': command, 'cwd': str(self.worktree),
                }, repo_root=self.repo, worktree_path=self.worktree)['allow'])
        command = 'bash -n ' + shlex.quote(str(self.repo / 'scripts/deploy-cloud.sh'))
        self.assertFalse(self.deploy(command)['allow'])
        self.assertFalse(evaluate_antigravity_tool_call('Bash', {
            'command': command, 'cwd': str(self.worktree),
        }, repo_root=self.repo, worktree_path=self.worktree)['allow'])

    def test_shell_syntax_parser_requires_one_safe_script(self):
        for args in (
            [], ['-n'], ['-n', ''], ['-n', '-'], ['-n', '/dev/stdin'],
            ['-n', '/dev/fd/0'], ['-n', 'script.sh', 'extra'],
            ['-n', '-o'], ['-n', '-o', 'unknown', 'script.sh'],
            ['-nr', 'script.sh'], ['-nO', 'script.sh'],
        ):
            with self.subTest(args=args):
                self.assertFalse(_is_shell_syntax_check('bash', args, str(self.worktree)))
        for program in ('source', '.', 'python'):
            self.assertFalse(_is_shell_syntax_check(program, ['-n', 'script.sh'], str(self.worktree)))
        alias = self.worktree / 'stdin-alias'
        alias.symlink_to('/dev/stdin')
        self.assertFalse(_is_shell_syntax_check('bash', ['-n', str(alias)], str(self.worktree)))
        main_alias = self.worktree / 'main-alias'
        main_alias.symlink_to(self.repo, target_is_directory=True)
        self.assertFalse(_is_shell_syntax_check(
            'bash', ['-n', str(main_alias / 'scripts/deploy.sh')], str(self.worktree),
            repo_root=self.repo, worktree_path=self.worktree,
        ))
        for args in (['-n', 'script.sh'], ['-o', 'noexec', 'script.sh'],
                     ['-n', '-o', 'xtrace', 'script.sh'], ['--posix', '-n', 'script.sh']):
            self.assertTrue(_is_shell_syntax_check('bash', args, str(self.worktree)))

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

    def test_unanchored_writes_reads_and_builds_are_automatically_anchored(self):
        for command in ('rm file.py', 'git status', 'pytest -q', 'make test', 'cat file.py', 'cp a b',
                        'sed -i "" s/foo/bar/ a', 'touch a', 'echo x >> out', 'python -c "print(1)"'):
            with self.subTest(command=command):
                result = self.evaluate('run_command', {'CommandLine': command}, supports_overwrite=True)
                self.assertEqual(result['category'], 'command')
                self.assertTrue(result['allow'], result)
                self.assertEqual(result['overwrite'], {'CommandLine': f'cd "{self.worktree}" && {command}'})

    def test_desktop_archive_registration_is_anchored_once(self):
        command = ('/opt/python/bin/python3.12 /opt/archive/service/onboarding_route.py '
                   '55e9c97a-70b7-4234-9235-fd8d9707a564 antigravity-test archive')
        args = {'CommandLine': command, 'WaitMsBeforeAsync': 5000, 'toolSummary': 'Register session archive route'}
        result = self.evaluate('run_command', args, supports_overwrite=True)
        self.assertTrue(result['allow'], result)
        self.assertEqual(result['overwrite'], {'CommandLine': f'cd "{self.worktree}" && {command}'})
        again = self.evaluate('run_command', {**args, **result['overwrite']}, supports_overwrite=True)
        self.assertTrue(again['allow'], again)
        self.assertNotIn('overwrite', again)

    def test_worktree_with_shell_metacharacters_is_a_literal_directory(self):
        self.worktree = self.root / 'Application Support "quoted" $TOWER_TEST'
        self.worktree.mkdir()
        result = self.evaluate('run_command', {'cOmMaNdLiNe': 'printf "%s" "$PWD"'}, supports_overwrite=True)
        self.assertTrue(result['allow'], result)
        rewritten = result['overwrite']['cOmMaNdLiNe']
        self.assertIn(r'Application Support \"quoted\" \$TOWER_TEST', rewritten)
        self.assertEqual(
            subprocess.check_output(['/bin/sh', '-c', rewritten], cwd=self.repo, text=True),
            str(self.worktree),
        )
        again = self.evaluate('run_command', result['overwrite'], supports_overwrite=True)
        self.assertTrue(again['allow'], again)
        self.assertNotIn('overwrite', again)

    def test_overwrite_requires_supported_host_and_plain_top_level_command(self):
        for args, supported in (
            ({'CommandLine': 'make test'}, False),
            ({'CommandLine': json.dumps('make test')}, True),
            (json.dumps({'CommandLine': 'make test'}), True),
            ({'CommandLine': ['make test']}, True),
            ({'outer': {'CommandLine': 'make test'}}, True),
            ({'CommandLine': 'make test', 'Cwd': str(self.repo)}, True),
        ):
            with self.subTest(args=args, supported=supported):
                result = self.evaluate('run_command', args, supports_overwrite=supported)
                self.assertFalse(result['allow'], result)
                self.assertNotIn('overwrite', result)

    def test_unsupported_host_suggests_a_retry_the_guard_can_allow(self):
        result = self.evaluate('run_command', {'CommandLine': 'make test'})
        retry = f'cd "{self.worktree}" && make test'
        self.assertFalse(result['allow'], result)
        self.assertIn(retry, result['reason'])
        self.assertNotIn('overwrite', result)
        self.assertTrue(self.evaluate('run_command', {'CommandLine': retry})['allow'])

    def test_unsupported_host_omits_retry_if_any_guard_would_deny_it(self):
        for command in ('env pwd', f'cd {self.worktree_q}; make test', 'echo $(pwd)', 'make deploy'):
            with self.subTest(command=command):
                result = self.evaluate('run_command', {'CommandLine': command})
                self.assertFalse(result['allow'], result)
                self.assertIn('简单命令', result['reason'])
                self.assertNotIn('重试', result['reason'])
                self.assertNotIn('overwrite', result)

    def test_rewritten_deploy_command_is_denied_without_overwrite(self):
        result = evaluate_antigravity_tool_call(
            'run_command', {'CommandLine': 'make deploy'}, repo_root=self.repo, worktree_path=self.worktree,
            supports_overwrite=True,
        )
        self.assertEqual(result['category'], 'deploy')
        self.assertFalse(result['allow'], result)
        self.assertNotIn('overwrite', result)

    def test_overwrite_preserves_structural_and_path_denials(self):
        for command in (
            f'cat {shlex.quote(self.repo_file)}', f'cd {self.worktree_q}; make test',
            f'cat {shlex.quote("../" + self.repo.name + "/src/file.py")}',
            'echo $(pwd)', 'if true; then pwd; fi', 'env pwd', 'exec pwd', 'BASH_ENV=init.sh bash -c pwd',
            'bash -c ""', 'sh -s ./script.sh', 'sh -', 'sh < ./script.sh', 'sh 0< ./script.sh', 'sh /dev/stdin',
        ):
            with self.subTest(command=command):
                result = self.evaluate('run_command', {'CommandLine': command}, supports_overwrite=True)
                self.assertFalse(result['allow'], result)
                self.assertNotIn('overwrite', result)
                self.assertNotIn('重试', result['reason'])
        result = self.evaluate('send_command_input', {'Input': 'make test'}, supports_overwrite=True)
        self.assertFalse(result['allow'], result)
        self.assertNotIn('overwrite', result)

    def test_control_plane_scripts_can_run_with_worktree_anchor(self):
        for script, command in {
            'onboarding_route.py': (
                '/opt/python/bin/python3.12 /opt/archive/service/onboarding_route.py session antigravity-test archive'
            ),
            'topic_context.py': 'python3 /opt/archive/skills/topic-context/scripts/topic_context.py status',
            'workflow_transfer.py': (
                'python3 -I -B /opt/archive/service/workflow_transfer.py --session-id session '
                '--review-doc https://example.test/docx/report plan'
            ),
            'tower_schedule.py': (
                '/bin/sh "/opt/Tower Plugin/scripts/run-python.sh" -B '
                '"/opt/Tower Plugin/scripts/tower_schedule.py" list --format json'
            ),
            'read_session.py': (
                '/bin/sh "/opt/Tower Plugin/scripts/run-python.sh" -B "/opt/Tower Plugin/scripts/read_session.py" session'
            ),
        }.items():
            with self.subTest(script=script):
                result = self.evaluate('run_command', {'CommandLine': command}, supports_overwrite=True)
                self.assertTrue(result['allow'], result)
                self.assertEqual(result['overwrite'], {'CommandLine': f'cd "{self.worktree}" && {command}'})
                self.assertTrue(self.evaluate('run_command', result['overwrite'])['allow'])

    def test_anchored_shell_script_with_redirect_keeps_path_and_deploy_checks(self):
        allowed = f'cd {self.worktree_q} && bash ./check.sh > check.log'
        self.assertTrue(self.evaluate('run_command', {'CommandLine': allowed})['allow'])
        denied = f'cd {self.worktree_q} && bash ./macos/scripts/install-app.sh > check.log'
        result = evaluate_antigravity_tool_call(
            'run_command', {'CommandLine': denied}, repo_root=self.repo, worktree_path=self.worktree,
        )
        self.assertFalse(result['allow'], result)
        self.assertEqual(result['category'], 'deploy')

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
                result = self.evaluate('run_command', {'CommandLine': probe}, supports_overwrite=True)
                self.assertTrue(result['allow'], result)
                self.assertNotIn('overwrite', result)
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


class WorktreeCommandAuditTests(unittest.TestCase):
    def test_preview_redacts_before_truncating(self):
        from tatai.core.worktree_guard import sanitize_audit_command_preview
        command = ('TOKEN=one SECRET="two words" PASSWORD=three API_KEY=four COOKIE=five\n'
                   "curl --token six --api-key=seven -H 'Authorization: Bearer eight' "
                   "-H 'Cookie: session=nine; other=ten'")
        preview = sanitize_audit_command_preview({'CommandLine': command})
        self.assertLessEqual(len(preview), 160)
        self.assertNotIn('\n', preview)
        for secret in ('one', 'two words', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten'):
            self.assertNotIn(secret, preview)
        self.assertIn('[REDACTED]', preview)
        self.assertEqual(sanitize_audit_command_preview({'command': 'TOKEN=longsecret'}, max_chars=12), 'TOKEN=[REDAC')
        self.assertEqual(sanitize_audit_command_preview({'command': 'echo   x\n y'}, max_chars=100), 'echo x y')
        self.assertEqual(sanitize_audit_command_preview({'path': 'TOKEN=secret'}), '')
        self.assertEqual(sanitize_audit_command_preview({'command': 'pwd'}, max_chars=0), '')
        self.assertEqual(sanitize_audit_command_preview(json.dumps({'cmd': 'pwd'})), 'pwd')

    def test_syntax_check_matches_only_safe_deploy_script(self):
        from tatai.core.worktree_guard import is_deploy_script_syntax_check_command
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
            repo, worktree = Path(root) / 'main', Path(root) / 'isolation'
            repo.mkdir()
            worktree.mkdir()
            for command, expected in (
                ('bash -n .tower/deploy.sh', True), ('bash -o noexec scripts/deploy-cloud.sh', True),
                (f'cd "{worktree}" && bash -n .tower/deploy.sh', True),
                (f'cd "{worktree}" && bash -n .tower/deploy.sh && echo hi', False),
                (f'cd "{worktree}" ; bash -n .tower/deploy.sh', False),
                (f'cd "{worktree}" || bash -n .tower/deploy.sh', False),
                (f'cd "{worktree}" | bash -n .tower/deploy.sh', False),
                (f'cd "{worktree}" > log && bash -n .tower/deploy.sh', False),
                (f'cd "{worktree}" < input && bash -n .tower/deploy.sh', False),
                ('cd "$(pwd)" && bash -n .tower/deploy.sh', False),
                ('ls', False), ('bash -n script.sh', False),
                ('bash -n -c "./scripts/deploy.sh"', False),
                ('bash -n .tower/deploy.sh && ./scripts/deploy.sh', False),
                ('bash -n .tower/deploy.sh > /tmp/log', False),
                ('bash -n "$(echo .tower/deploy.sh)"', False),
                ('env bash -n .tower/deploy.sh', False),
                (f'bash -n {repo}/deploy.sh', False),
            ):
                with self.subTest(command=command):
                    self.assertEqual(is_deploy_script_syntax_check_command(
                        'run_command', {'CommandLine': command}, repo_root=str(repo), worktree_path=str(worktree)), expected)
            self.assertFalse(is_deploy_script_syntax_check_command(
                'read_file', {'command': 'bash -n .tower/deploy.sh'}, repo_root=str(repo), worktree_path=str(worktree)))

    def test_shared_guard_logs_denial_and_syntax_allow_only(self):
        from tatai.web.handlers import worktree as handler
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
            repo, isolated = Path(root) / 'main', Path(root) / 'isolation'
            repo.mkdir()
            isolated.mkdir()
            record = {'managed_by_tower': True, 'repo_root': str(repo), 'worktree_path': str(isolated),
                      'branch_name': 'test', 'meta': {}, 'session_id': 's'}
            for command, source, result, main_denial in (
                ('TOKEN=secret ./scripts/deploy.sh', 'worktree_deploy_guard', 'deny', None),
                ('bash -n .tower/deploy.sh', 'worktree_deploy_guard', 'allow_syntax_check', None),
                ('TOKEN=secret touch x', 'main_readonly_guard', 'deny', {'reason': 'readonly\n' + 'x' * 200}),
            ):
                with self.subTest(command=command), \
                     patch.object(handler, 'is_operator_worktree_exempt', return_value=False), \
                     patch.object(handler, 'check_main_readonly_guard', return_value=main_denial), \
                     patch.object(handler, 'bound_worktree', return_value=record), \
                     patch.object(handler, '_record_sid', return_value='parent'), \
                     patch.object(handler.teams, 'root_for_worker_session', return_value='parent'), \
                     self.assertLogs(handler.__name__, level='WARNING') as logs:
                    verdict = handler.check_worktree_deploy_guard(object(), 's', 'run_command', {'CommandLine': command})
                self.assertEqual(len(logs.records), 1)
                message = logs.records[0].getMessage()
                self.assertTrue(message.startswith('worktree_guard_audit '))
                audit = json.loads(message.split(' ', 1)[1])
                self.assertEqual(set(audit), {'session_id', 'guard_source', 'tool_name', 'result', 'deny_reason', 'command_preview'})
                self.assertEqual(audit['guard_source'], source)
                self.assertEqual(audit['result'], result)
                self.assertEqual(audit['session_id'], 's')
                self.assertLessEqual(len(audit['deny_reason']), 160)
                self.assertNotIn('\n', audit['deny_reason'])
                self.assertNotIn('secret', audit['command_preview'])
                self.assertEqual(verdict is None, result == 'allow_syntax_check')
            with patch.object(handler, 'is_operator_worktree_exempt', return_value=False), \
                 patch.object(handler, 'check_main_readonly_guard', return_value=None), \
                 patch.object(handler, 'bound_worktree', return_value=record), \
                 patch.object(handler._LOG, 'warning') as warning:
                self.assertIsNone(handler.check_worktree_deploy_guard(object(), 's', 'run_command', {'command': 'ls'}))
                warning.assert_not_called()
