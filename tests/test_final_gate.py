"""Cold gate routing, isolation, and structured verdict contract."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import final_gate, teams


def passing_verdict():
    return dict(verdict='PASS', summary='各项通过', hard_issues=[], item_updates=[])


class FinalGateTests(unittest.TestCase):
    def setUp(self):
        self.cfg = teams.daily_dev_preset()

    def test_managed_worktree_defers_deployment_but_still_requires_evidence(self):
        context = {'branch': 'tower/feature', 'worktree_path': '/tmp/feature', 'target_branch': 'main',
                   'repo_root': '/tmp/repo'}
        kwargs = dict(user_goal='修复后部署', items=[], receipts=[], workspace_status=[], draft='已验证，等待合回')
        prompt = final_gate._build_prompt(**kwargs, worktree_deploy_deferred=True, worktree_context=context)
        self.assertIn('严禁仅因本轮未在隔离区完成部署', prompt)
        self.assertIn('若回复谎称已完成上线部署或隐瞒真实失败，仍须驳回', prompt)
        self.assertIn('关键测试、构建和独立审查证据', prompt)
        self.assertEqual(json.loads(prompt.split('\n\n')[-1])['worktree_context'], context)
        self.assertNotIn('托管 Worktree 隔离区收口规则', final_gate._build_prompt(**kwargs))

    def test_explain_gate_mode_fails_up_before_fast_track_and_prior_tree(self):
        small = dict(
            changed_files=['core.py'], changed_file_count=1, changed_lines=2,
            has_passing_verification=True,
        )
        prior = dict(prior_tree_verified=True, pure_query=True)
        for flag, reason in (
            ('has_skip_or_warning_signal', 'fail_up_skip_or_warning'),
            ('has_unbacked_heavy_claim', 'fail_up_unbacked_heavy_claim'),
            ('heavy_delivery', 'fail_up_heavy_delivery'),
            ('has_failure_signal', 'fail_up_failure'),
            ('previous_rejection', 'fail_up_previous_rejection'),
            ('explicit_full_verification', 'fail_up_explicit_full_verification'),
        ):
            for base in (small, {**prior, 'pure_query': flag != 'heavy_delivery'}):
                with self.subTest(flag=flag, base=base):
                    ctx = {**base, flag: True}
                    self.assertEqual(final_gate.explain_gate_mode(self.cfg, ctx), ('full', reason))
                    self.assertEqual(final_gate.explain_gate_mode(self.cfg, {**ctx, 'turn_read_only': True}),
                                     ('skip', 'read_only'))
                    self.assertEqual(final_gate.explain_gate_mode({'final_gate': {'enabled': False}}, ctx),
                                     ('skip', 'disabled'))
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, dict(prior, heavy_delivery=True)),
                         ('skip', 'pure_query'))

    def test_gate_trigger(self):
        run = final_gate.should_run_final_gate
        pending = [{'required': True, 'status': 'pending'}]
        self.assertFalse(run(self.cfg, {}))
        self.assertFalse(run(self.cfg, {'acceptance_items': pending}))
        self.assertTrue(run(self.cfg, {'acceptance_items': pending, 'claims_completion': True}))
        self.assertTrue(run(self.cfg, {'acceptance_items': pending, 'explicit_closing_request': True}))
        self.assertFalse(run(self.cfg, {'pure_query': True, 'acceptance_items': pending}))
        self.assertFalse(run(self.cfg, {'pure_query': True, 'claims_completion': True, 'acceptance_items': pending}))
        self.assertFalse(run(self.cfg, {
            'pure_query': True, 'claims_completion': True, 'explicit_closing_request': True, 'acceptance_items': pending,
        }))
        self.assertTrue(run(self.cfg, {
            'pure_query': True, 'heavy_delivery': True, 'claims_completion': True, 'acceptance_items': pending,
        }))
        self.assertTrue(run(self.cfg, {'executed_roles': ['ops']}))
        self.assertTrue(run(self.cfg, {'workspace_changed': True}))
        self.assertTrue(run(self.cfg, {'changed_files': ['main.py']}))
        self.assertFalse(run(self.cfg, {'turn_read_only': True, 'executed_roles': ['ops']}))
        self.cfg['final_gate']['enabled'] = False
        self.assertFalse(run(self.cfg, {'executed_roles': ['ops']}))

    def test_heavy_delivery_signal(self):
        cases = [
            ({'turn_user_prompt': '帮我把最新版安装到本机并重启服务'}, True),
            ({'turn_user_prompt': '请在本机覆盖升级'}, True),
            ({'turn_user_prompt': '修复后请部署到线上'}, True),
            ({'turn_user_prompt': '请把新版发布到线上'}, True),
            ({'turn_user_prompt': '请打包构建新版本'}, True),
            ({'turn_user_prompt': '请跑浏览器端到端验证'}, True),
            ({'turn_user_prompt': '请用真机/浏览器跑端到端验证'}, True),
            ({'turn_user_prompt': '需要真机实测'}, True),
            ({'turn_user_prompt': '请在独立无头浏览器中完成登录验证'}, True),
            ({'turn_user_prompt': '请在真机上完成登录验证'}, True),
            ({'turn_user_prompt': '请在本机升级'}, True),
            ({'turn_user_prompt': '请云端发布'}, True),
            ({'turn_user_prompt': '先不要部署到云端，只安装到本机'}, True),
            ({'turn_user_prompt': '继续', 'user_goal': '请部署到云端'}, True),
            ({'draft': '我已完成本机覆盖安装和服务重启，健康检查通过。'}, True),
            ({'draft': '我已完成**本机覆盖安装**。'}, True),
            ({'draft': '本机安装和服务重启均已完成。'}, True),
            ({'draft': '已将新版部署到线上；重启未执行。'}, True),
            ({'draft': '尚未部署，但本机构建完成。'}, True),
            ({'draft': '浏览器端到端验证已通过。'}, True),
            ({'draft': '已在浏览器完成端到端验证。'}, True),
            ({'draft': '真机端到端测试已完成。'}, True),
            ({'draft': '在真机上完成登录验证。'}, True),
            ({'draft': '已用无头浏览器完成登录验证。'}, True),
            ({'draft': '在独立无头浏览器中完成登录验证。'}, True),
            ({'draft': '独立无头浏览器登录验证通过。'}, True),
            ({'draft': '覆盖安装 `/Applications/Tower.app` 成功。'}, True),
            ({'draft': '升级桌面客户端完成。'}, True),
            ({'draft': '升级后端服务成功。'}, True),
            ({'draft': '云端发布新版成功。'}, True),
            ({'draft': '安装完成，健康检查通过。'}, True),
            ({'turn_user_prompt': '是否包含修复？', 'pure_query': True, 'draft': '已覆盖升级新版。'}, True),
            ({'turn_user_prompt': '如何安装？', 'pure_query': True, 'draft': '可以先下载安装包。'}, False),
            ({'turn_user_prompt': '部署这个版本会影响使用吗？', 'pure_query': True}, False),
            ({'turn_user_prompt': '如何安装？', 'user_goal': '请部署到云端'}, False),
            ({'turn_user_prompt': '只修复两处源码并运行定向单测', 'user_goal': '请部署到云端'}, False),
            ({'turn_user_prompt': '先不要部署或重启', 'draft': '已修复安装脚本，定向单测通过。'}, False),
            ({'turn_user_prompt': '修复打包构建脚本', 'draft': '打包构建脚本修改完成。'}, False),
            ({'turn_user_prompt': '请升级脚本', 'draft': '已升级文档。'}, False),
            ({'turn_user_prompt': '请升级配置', 'draft': '升级源码完成。'}, False),
            ({'turn_user_prompt': '请构建复现用例', 'draft': '已构建复现用例并修复 bug，定向单测通过。'}, False),
            ({'turn_user_prompt': '请构建测试用例', 'draft': '已构建测试用例。'}, False),
            ({'turn_user_prompt': '请构建请求结构', 'draft': '已构建上下文。'}, False),
            ({'draft': '云端发布方案编写完成。'}, False),
            ({'draft': '安装包下载完成。'}, False),
            ({'draft': '覆盖安装 `/Applications/Tower.app` 未成功。'}, False),
            ({'draft': '未安装、尚未部署、未重启，也无法截图。'}, False),
            ({'draft': '服务还没重启完成。'}, False),
            ({'draft': '已重启服务失败。'}, False),
            ({'draft': '已尝试部署，尚未完成。'}, False),
            ({'draft': '已完成上线部署脚本的修复。'}, False),
            ({'draft': '上轮已部署，本轮只检查健康状态。'}, False),
            ({'draft': '需要真机解锁，浏览器端到端测试尚未完成。'}, False),
            ({'turn_user_prompt': 'Please deploy the latest release', 'draft': 'Not deployed yet.'}, True),
            ({'draft': 'The service was restarted successfully.'}, True),
            ({'draft': 'The service was not restarted.'}, False),
            ({'turn_user_prompt': 'Build unit tests for the fix', 'draft': 'Built the unit tests.'}, False),
        ]
        for inputs, expected in cases:
            with self.subTest(**inputs):
                self.assertEqual(final_gate.has_heavy_delivery_signal(**inputs), expected)

    def test_installation_instructions_do_not_claim_completion(self):
        for condition in ('后', '以后', '之后', '时', '之前', '前', '即可', '就会', '才会', '会', '将', '再', '才'):
            with self.subTest(condition=condition):
                self.assertFalse(final_gate.has_heavy_delivery_signal(
                    turn_user_prompt='如何安装？', pure_query=True,
                    draft=f'安装完成{condition}体验新版。',
                ))
        self.assertFalse(final_gate.has_heavy_delivery_signal(
            turn_user_prompt='如何安装？', pure_query=True, draft='安装完成后即可验证成功。',
        ))
        self.assertFalse(final_gate.has_heavy_delivery_signal(
            turn_user_prompt='如何安装？', pure_query=True, draft='安装新版前需完成备份。',
        ))
        self.assertFalse(final_gate.has_heavy_delivery_signal(
            turn_user_prompt='如何在真机验证？', pure_query=True, draft='在真机上完成登录验证后即可体验新版。',
        ))

    def test_classify_gate_mode_prioritizes_heavy_delivery_over_fast_track(self):
        def classify(*, turn_user_prompt='', draft='', pure_query=False, **context):
            context['pure_query'] = pure_query
            context['heavy_delivery'] = final_gate.has_heavy_delivery_signal(
                turn_user_prompt=turn_user_prompt, draft=draft, pure_query=pure_query,
            )
            return final_gate.classify_gate_mode(self.cfg, context)

        self.assertEqual(classify(draft='服务重启完成。'), 'full')
        self.assertEqual(classify(turn_user_prompt='请安装到本机'), 'full')
        self.assertEqual(classify(
            turn_user_prompt='这次包含修复吗？', pure_query=True, draft='本机已安装新版。',
            executed_roles=['ops'], changed_file_count=0, changed_lines=0,
            has_passing_verification=True, acceptance_items=[{'required': True, 'status': 'passed'}],
        ), 'full')
        self.assertEqual(classify(
            turn_user_prompt='部署这个版本会影响使用吗？', pure_query=True, draft='可以先查看安装说明。',
        ), 'skip')
        self.assertEqual(classify(
            turn_user_prompt='如何体验新版？', pure_query=True, draft='安装完成后即可体验新版。',
        ), 'skip')
        self.assertEqual(classify(
            turn_user_prompt='如何体验新版？', pure_query=True, draft='安装完成，健康检查通过。',
            acceptance_items=[{'item_key': 'k1', 'required': True, 'status': 'pending'}],
        ), 'full')
        for draft in (
            '结合当前仓库实际状态（V2.5 底座已上线）说明如下。',
            '该能力此前已完成，且云端已部署。',
            '历史分析显示镜像打包偷偷依赖了本地目录。',
            '云端当前运行的是 16:04 发布的上一版本。',
            '该配置此前已经部署生效到本地。',
        ):
            with self.subTest(draft=draft):
                self.assertEqual(classify(
                    turn_user_prompt='现在线上和本地是什么状态？',
                    pure_query=True,
                    draft=draft,
                ), 'skip')
        self.assertEqual(classify(
            turn_user_prompt='请修复安装脚本的空指针并跑定向单测', draft='已修复安装逻辑，定向单测通过。',
            executed_roles=['coder'], changed_files=['installer.py', 'test_installer.py'],
            changed_file_count=2, changed_lines=21, has_passing_verification=True,
        ), 'skip')
        self.assertEqual(classify(
            turn_user_prompt='请修复 bug 并跑定向单测', draft='已构建复现用例并修复 bug，定向单测通过。',
            executed_roles=['coder'], changed_files=['main.py', 'test_main.py'],
            changed_file_count=2, changed_lines=21, has_passing_verification=True,
        ), 'skip')
        self.assertEqual(classify(
            turn_user_prompt='之前改了什么？', pure_query=True, draft='之前已完成修复并通过测试。',
            claims_completion=True,
            acceptance_items=[{'item_key': 'k1', 'required': True, 'status': 'pending'}],
        ), 'skip')
        self.assertEqual(classify(
            turn_user_prompt='请检查部署情况？', pure_query=True, draft='已完成本机安装并重启服务。',
            claims_completion=True,
            acceptance_items=[{'item_key': 'k1', 'required': True, 'status': 'pending'}],
        ), 'full')

    def test_small_change_to_sensitive_path_never_skips_gate(self):
        def classify(files, lines=15):
            return final_gate.classify_gate_mode(self.cfg, {
                'executed_roles': ['2-2'], 'changed_files': files,
                'changed_file_count': len(files), 'changed_lines': lines, 'has_passing_verification': True,
            })

        for files in (
            ['src/auth/session_guard.py'], ['app/services/AuthService.kt'], ['api/paymentApi.ts'],
            ['server/permissions.py', 'tests/test_permissions.py'], ['db/migrations/0042_add_col.sql'],
            ['.github/workflows/release.yml'], ['src/order_state_machine.ts'], ['config/secrets.example.env'],
        ):
            with self.subTest(files=files):
                self.assertTrue(final_gate.has_sensitive_changes(files))
                self.assertEqual(classify(files), 'full')
        for files in (['authn/identity.py'], ['api/signin.py'], ['src/privileges.py']):
            with self.subTest(files=files):
                self.assertTrue(final_gate.has_sensitive_changes(files))
                self.assertFalse(final_gate.has_high_risk_changed_files(files))
                self.assertEqual(classify(files), 'light')
        for files in (['docs/author.md'], ['src/ui/Button.tsx'], ['installer.py', 'test_installer.py'],
                      ['web/src/orderly_list.js']):
            with self.subTest(files=files):
                self.assertFalse(final_gate.has_sensitive_changes(files))
                self.assertEqual(classify(files), 'skip')
        self.assertTrue(final_gate.has_sensitive_changes(['src/auth.py (已删除/还原)']))

    def test_normalize_config(self):
        self.assertEqual(teams.DEFAULT_FINAL_GATE['effort'], 'medium')
        self.assertEqual(teams.normalize_final_gate(None), teams.DEFAULT_FINAL_GATE)
        self.assertEqual(teams.normalize_final_gate({'effort': 'medium'})['effort'], 'medium')
        self.assertEqual(teams.normalize_final_gate({'effort': 'high'})['effort'], 'high')
        self.assertEqual(teams.normalize_final_gate({'effort': 'xhigh'})['effort'], 'xhigh')
        self.assertEqual(teams.normalize_final_gate({
            'enabled': 'false', 'host': 'unknown', 'harness': 'app', 'model': 'm' * 140,
            'effort': 'bogus', 'max_rejections': True,
        }), dict(teams.DEFAULT_FINAL_GATE, model='m' * 120))
        self.assertEqual(teams.normalize_final_gate({'max_rejections': 9})['max_rejections'], 3)
        self.assertEqual(teams.normalize_final_gate({'max_rejections': -1})['max_rejections'], 0)

    def test_high_risk_change_requires_independent_gate_even_when_small(self):
        cfg = teams.tiered_dev_preset()
        paths = (
            'tatai/core/hook_bridge.py', 'auth/login.py', 'payment/checkout.py', 'macos/scripts/install-app.sh',
            'tatai/core/team_orchestrator.py', 'tatai/core/final_gate.py', '.GitHub/Workflows/ci.yml',
            'src/PaymentService.ts', r'src\permissions\update.ts', 'migrations/001.py (已删除/还原)',
        )
        for path in paths:
            for executed_roles in ([], ['2-2']):
                with self.subTest(path=path, executed_roles=executed_roles):
                    context = dict(
                        executed_roles=executed_roles, changed_files=[path], changed_file_count=1,
                        changed_lines=5, has_passing_verification=True,
                    )
                    self.assertEqual(final_gate.classify_gate_mode(cfg, context), 'full')
                    reviewed = dict(context, has_independent_review=True)
                    self.assertEqual(final_gate.classify_gate_mode(cfg, reviewed), 'light')
                    for reason in ('has_passing_verification', 'has_failure_signal', 'previous_rejection',
                                   'explicit_full_verification'):
                        self.assertEqual(final_gate.classify_gate_mode(
                            cfg, dict(reviewed, **{reason: reason != 'has_passing_verification'}),
                        ), 'full')

    def test_small_business_documentation_and_test_changes_can_skip_gate(self):
        paths = ('src/payload.py', 'docs/auth.md', 'docs/order.rst', 'tests/test_auth.py',
                 'tests/auth/fixture.py', 'src/auth/test_login.py', 'auth/login_test.ts',
                 'auth/login.test.tsx', 'auth/login.spec.ts')
        self.assertFalse(final_gate.has_high_risk_changed_files(paths))
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(final_gate.classify_gate_mode(self.cfg, dict(
                    executed_roles=['2-2'], changed_files=[path], changed_file_count=1,
                    changed_lines=10, has_passing_verification=True,
                )), 'skip')

    def test_pure_low_risk_asset_fast_track_and_guardrails(self):
        pure_assets = [
            'README.md', 'docs/guide.mdx', 'web/styles/theme.scss',
            'web/i18n/zh-CN.json', 'src/locales/en.yaml', 'tests/test_ui.py',
        ]
        self.assertTrue(final_gate._is_pure_low_risk_asset_changes(pure_assets))
        self.assertTrue(final_gate._is_pure_low_risk_asset_changes([
            '__tests__/widget.ts', 'pkg/foo_test.go', 'crates/bar_test.rs',
            'src/ButtonTest.java', 'src/PanelTest.kt', 'ios/AppTests.swift',
            'web/panel.less', 'docs/notes.txt (已删除/还原)',
        ]))
        self.assertFalse(final_gate._is_pure_low_risk_asset_changes([]))
        self.assertFalse(final_gate._is_pure_low_risk_asset_changes(None))

        ctx = {
            'executed_roles': ['2-2', '1-2'],
            'changed_files': pure_assets,
            'changed_file_count': 6,
            'changed_lines': 250,
            'has_passing_verification': True,
        }
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, ctx), ('skip', 'fast_track_low_risk_assets'))

        # Even 1 production source file, high-risk path, or sensitive path must disable the fast-track.
        for mixed in (
            ['docs/guide.mdx', 'web/app.css', 'src/main.py'],
            ['styles/auth.css'],
            ['locales/secrets.json'],
            ['.github/workflows/ci.md'],
            ['tests/test_ui.py', 'tatai/core/final_gate.py'],
        ):
            with self.subTest(mixed=mixed):
                self.assertFalse(final_gate._is_pure_low_risk_asset_changes(mixed))
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {
                'executed_roles': ['2-2', '1-2'],
                'changed_files': ['docs/guide.mdx', 'web/app.css', 'src/main.py'],
                'changed_file_count': 3,
                'changed_lines': 60,
                'has_passing_verification': True,
            }),
            ('light', 'localized_changes'),
        )
        # Unverified test/style edits or fail-up flags / size over budget must not skip.
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {
                'executed_roles': ['2-2', '1-2'],
                'changed_files': ['web/styles/theme.css', 'tests/test_ui.py', 'web/i18n/zh.json'],
                'changed_file_count': 3,
                'changed_lines': 60,
                'has_passing_verification': False,
            }),
            ('light', 'localized_changes'),
        )
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {**ctx, 'has_skip_or_warning_signal': True}),
            ('full', 'fail_up_skip_or_warning'),
        )
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {**ctx, 'changed_lines': 251}),
            ('full', 'delivery_scope'),
        )

    def test_resolve_gate_target_clean_full_offloads_to_aiden_when_allowed(self):
        import app_server_bridge
        cfg = {**self.cfg, 'final_gate': {'enabled': True, 'host': 'codex', 'model': '', 'effort': 'medium'}}
        healthy_route = {
            'model': 'aiden_gw/gpt-6.1-sol', 'wire_model': 'gpt-6.1-sol',
            'provider': 'aiden_gw', 'tier': 'aiden_primary', 'fallback_from': None,
            'reason': 'aiden_primary_available',
        }
        with patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value=healthy_route) as mock_route:
            default_full = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='full')
            self.assertEqual(default_full['model'], 'gpt-6.2-sol')
            self.assertNotIn('model_provider', default_full)
            mock_route.assert_not_called()

            clean_full = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='full', allow_aiden_full=True)
            self.assertEqual(clean_full['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(clean_full['model_provider'], 'aiden_gw')
            self.assertEqual(clean_full['aiden_route_tier'], 'aiden_primary')
            self.assertEqual(clean_full['effort'], 'medium')
            mock_route.assert_called_once_with(official_model='gpt-6.2-sol')

        unavailable_route = {
            'model': 'gpt-6.2-sol', 'wire_model': 'gpt-6.2-sol',
            'provider': None, 'tier': 'official', 'fallback_from': None,
            'reason': 'aiden_gw_unavailable',
        }
        with patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value=unavailable_route):
            fallback_target = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='full', allow_aiden_full=True)
            self.assertEqual(fallback_target['model'], 'gpt-6.2-sol')
            self.assertEqual(fallback_target['aiden_unavailable_reason'], 'aiden_gw_unavailable')
            self.assertNotIn('model_provider', fallback_target)

        no_aiden_route = {
            'model': 'gpt-6.2-sol', 'wire_model': 'gpt-6.2-sol',
            'provider': None, 'tier': 'official', 'fallback_from': None,
            'reason': 'no_aiden_gw',
        }
        with patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value=no_aiden_route):
            no_aiden_target = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='full', allow_aiden_full=True)
            self.assertEqual(no_aiden_target['model'], 'gpt-6.2-sol')
            self.assertNotIn('aiden_unavailable_reason', no_aiden_target)

    def test_heterogeneous_routing_and_untrusted_claude(self):
        self.assertEqual(final_gate.resolve_gate_target(self.cfg, '/workspace')['model'], 'gpt-6.2-sol')
        self.cfg['roles'][0]['host'] = 'codex'
        with patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude') as claude, \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=False) as trusted, \
             patch.object(final_gate.claude_launch, 'ensure_trusted_folder') as trust:
            actual = final_gate.resolve_gate_target(self.cfg, '/workspace')
            self.assertEqual(actual['host'], 'codex')
            self.assertTrue(actual['same_family_fallback'])
            trusted.assert_called_once_with('/workspace')
            trust.assert_not_called()
            trusted.return_value = True
            self.assertEqual(final_gate.resolve_gate_target(self.cfg, '/workspace')['host'], 'claude')
            claude.return_value = None
            trusted.reset_mock()
            target = final_gate.resolve_gate_target(self.cfg, '/workspace')
            self.assertEqual((target['host'], target['harness']), ('codex', 'cli'))
            self.assertTrue(target['same_family_fallback'])
            trusted.assert_not_called()
        self.cfg['final_gate'].update(host='claude', model='sonnet', effort='high')
        actual = final_gate.resolve_gate_target(self.cfg, '/workspace')
        self.assertEqual((actual['host'], actual['model'], actual['effort']), ('claude', 'sonnet', 'high'))

    def test_codex_reads_structured_output_with_isolated_environment(self):
        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        found = []

        def execute(cmd, *, cwd, env, prompt, **kwargs):
            self.assertIn('--ephemeral', cmd)
            self.assertEqual(cmd[cmd.index('-s') + 1], 'read-only')
            self.assertIn('model_reasoning_effort="medium"', cmd)
            self.assertIn('"current_turn_user_request"', prompt)
            self.assertIn('"original_role_receipts"', prompt)
            self.assertIn('"coordinator_draft"', prompt)
            payload = json.loads(prompt.split('\n\n', 1)[1])
            self.assertEqual(payload['current_turn_user_request'], '本轮提问')
            self.assertEqual(payload['prior_verified_anchors'][0]['summary'], '定向验证 16/16 通过')
            self.assertEqual(env['TOWER_IGNORE_SESSION'], '1')
            self.assertEqual(env['SESSION_BOARD_IGNORE'], '1')
            self.assertFalse(set(env) & set(parent))
            schema = Path(cmd[cmd.index('--output-schema') + 1])
            out = Path(cmd[cmd.index('-o') + 1])
            self.assertEqual(json.loads(schema.read_text()), final_gate.OUTPUT_SCHEMA)
            self.assertEqual(schema.parent, Path(cwd))
            found.extend([out, schema])
            out.write_text(json.dumps(passing_verdict()))
            return ''

        parent = {
            'ANTIGRAVITY_CONVERSATION_ID': 'parent', 'CLAUDE_CODE_ENTRYPOINT': 'parent',
            'SESSION_BOARD_ROOT_SESSION': 'root', 'SESSION_BOARD_CLI_RUNNER': '1',
            'SESSION_BOARD_AGY_LAUNCH_ID': 'launch', 'CLAUDE_AGENT_SDK_TEST': 'parent',
            'CLAUDE_PID': '123',
        }
        with patch.dict(final_gate.os.environ, parent), \
             patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(final_gate.app_server_bridge, 'resolve_model_provider', return_value=None), \
             patch.object(final_gate, '_run_process', side_effect=execute):
            result = final_gate.evaluate(target, '', user_goal='测试', items=[], receipts=[],
                                         workspace_status=[], draft='报告', turn_user_prompt='本轮提问',
                                         prior_gate_anchors=[{'round': 1, 'verdict': 'REJECT',
                                                              'summary': '定向验证 16/16 通过'}])
        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(len(found), 2)
        self.assertTrue(all(not path.exists() for path in found))

    def test_codex_gate_probes_features_once_and_runs_in_empty_temp_directory(self):
        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / 'codex'
            binary.touch()
            binary.chmod(0o700)
            temp = root / 'isolated'
            temp.mkdir()
            probe_result = subprocess.CompletedProcess([], 0, (
                'hooks stable true\n'
                'unbounded_connection_retries experimental true\n'
                'workspace_dependencies stable false\n'
                'unrelated_feature stable true\n'
            ))
            with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value=str(binary)), \
                    patch.object(final_gate.app_server_bridge, 'resolve_model_provider', return_value=None), \
                    patch.object(final_gate.subprocess, 'run', return_value=probe_result) as probe:
                command, _, _ = final_gate._gate_command(target, '/business-repo', temp, '审核')
                final_gate._gate_command(target, '/another-repo', temp, '审核')
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0], [str(binary), 'features', 'list'])
            self.assertEqual(probe.call_args.kwargs['timeout'], 3)
            self.assertEqual(probe.call_args.kwargs['cwd'], temp)
            self.assertEqual(command[command.index('-C') + 1], str(temp))
            self.assertEqual(set(path.name for path in temp.iterdir()), {'verdict-schema.json'})
            self.assertNotIn('/business-repo', command)
            self.assertIn('--ignore-rules', command)
            self.assertIn('--ignore-user-config', command)
            self.assertEqual([command[i + 1] for i, flag in enumerate(command) if flag == '--disable'],
                             ['hooks', 'unbounded_connection_retries', 'workspace_dependencies'])

    def test_consistent_pass_with_pending_item_is_respected(self):
        item = {'item_key': 'latency', 'required': True, 'status': 'pending', 'text': '耗时必须小于30秒'}
        result = final_gate._normalize_result(passing_verdict(), [item])
        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(result['hard_issues'], [])
        self.assertEqual(result['item_updates'], [])

    def test_unbacked_pass_stripped_and_contradiction_or_invalid_rejected(self):
        item = {'item_key': 'latency', 'required': True, 'status': 'pending', 'text': '耗时必须小于30秒'}
        unbacked = {
            'verdict': 'PASS',
            'summary': '已核对讨论内容',
            'hard_issues': [],
            'item_updates': [{'item_key': 'latency', 'status': 'passed', 'evidence': '   '}],
        }
        sanitized = final_gate._normalize_result(unbacked, [item])
        self.assertEqual(sanitized['verdict'], 'PASS')
        self.assertEqual(sanitized['item_updates'], [])

        contradictory_failed = {
            'verdict': 'PASS',
            'summary': '通过',
            'hard_issues': [],
            'item_updates': [{'item_key': 'latency', 'status': 'failed', 'evidence': '实测耗时 45 秒'}],
        }
        rejected = final_gate._normalize_result(contradictory_failed, [item])
        self.assertEqual(rejected['verdict'], 'REJECT')
        self.assertEqual(rejected['hard_issues'][0]['item_key'], 'latency')
        self.assertEqual(rejected['hard_issues'][0]['reason'], '实测耗时 45 秒')

        contradictory_issues = {
            'verdict': 'PASS',
            'summary': '表面通过',
            'hard_issues': [{'category': 'hidden_failure', 'item_key': '', 'reason': '隐藏了测试报错', 'action_required': 'needs_execution'}],
            'item_updates': [],
        }
        rejected_issues = final_gate._normalize_result(contradictory_issues, [item])
        self.assertEqual(rejected_issues['verdict'], 'REJECT')
        self.assertEqual(rejected_issues['hard_issues'][0]['category'], 'hidden_failure')

        with self.assertRaises(ValueError):
            final_gate._normalize_result({'verdict': 'PASS'}, [])
        with self.assertRaises(ValueError):
            final_gate._normalize_result({'verdict': 'REJECT', 'summary': '坏了', 'hard_issues': [], 'item_updates': []}, [])
        with self.assertRaises(ValueError):
            final_gate._normalize_result({
                'verdict': 'PASS',
                'summary': '通过',
                'hard_issues': [],
                'item_updates': [
                    {'item_key': 'latency', 'status': 'passed', 'evidence': 'a'},
                    {'item_key': 'latency', 'status': 'passed', 'evidence': 'b'},
                ],
            }, [item])

    def test_error_and_timeout_are_reported(self):
        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        args = dict(user_goal='', items=[], receipts=[], workspace_status=[], draft='草稿')
        with patch.object(final_gate, '_gate_command', return_value=(['cli'], None, None)), \
             patch.object(final_gate, '_run_process', return_value='not json') as execute:
            self.assertEqual(final_gate.evaluate(target, '', **args)['verdict'], 'ERROR')
            execute.side_effect = subprocess.TimeoutExpired('cli', 1)
            self.assertEqual(final_gate.evaluate(target, '', timeout=1, **args), {
                'verdict': 'ERROR', 'error': '审查命令超过 1 秒',
            })
        with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli',
                          side_effect=final_gate.app_server_bridge.BridgeError('找不到 Codex CLI')):
            self.assertEqual(final_gate.evaluate(target, '', **args), {
                'verdict': 'ERROR', 'error': '找不到 Codex CLI',
            })

    def test_evaluate_timeout_falls_back_to_compact_cross_family_codex(self):
        args = dict(user_goal='修复接口', items=[], receipts=[], workspace_status=[], draft='完成修改')
        target = dict(final_gate.resolve_gate_target(self.cfg, '/unused'), effort='high')
        verdict_json = json.dumps({'structured_output': passing_verdict()})
        initial = final_gate.GateTimeoutError('cli', 240, stderr_tail='首次超时的 stderr')
        retry = final_gate.GateTimeoutError('cli', 90, stdout_tail='兜底的 stdout', stderr_tail='兜底的 stderr')
        for terminal in (verdict_json, retry):
            with self.subTest(terminal=terminal):
                diagnostics = {}
                with patch.object(final_gate, '_gate_command',
                                  side_effect=lambda target, cwd, temp, prompt: (['cli'], prompt, None)) as command, \
                        patch.object(final_gate, '_run_process', side_effect=[initial, terminal]) as execute:
                    result = final_gate.evaluate(target, '', coordinator_host='antigravity',
                                                 diagnostics=diagnostics, **args)
                fallback = command.call_args.args[0]
                self.assertEqual((fallback['host'], fallback['effort'], fallback['gate_tier']),
                                 ('codex', 'low', 'light'))
                self.assertTrue(fallback['compact_fallback'])
                prompts = [call.kwargs['prompt'] for call in execute.call_args_list]
                self.assertLess(len(prompts[1]), len(prompts[0]))
                self.assertEqual([call.kwargs['timeout'] for call in execute.call_args_list], [240, 90])
                self.assertEqual(diagnostics['prompt_chars'], len(prompts[0]))
                self.assertEqual(diagnostics['gate_tier'], 'full')
                self.assertEqual(diagnostics['attempt_count'], 2)
                self.assertTrue(diagnostics['fallback_used'])
                self.assertEqual(diagnostics['fallback_target'], fallback)
                self.assertTrue(diagnostics['timed_out'])
                self.assertIn('首次超时的 stderr', diagnostics['error_detail_tail'])
                for key in ('duration_ms', 'guidance_chars', 'ledger_chars', 'active_rule_packs'):
                    self.assertIn(key, diagnostics)
                if terminal == retry:
                    self.assertEqual(result, {'verdict': 'ERROR', 'error': '审查命令超过 90 秒'})
                    self.assertIn('兜底的 stdout', diagnostics['error_detail_tail'])
                    self.assertIn('兜底的 stderr', diagnostics['error_detail_tail'])
                else:
                    self.assertEqual(result, passing_verdict())

    def test_evaluate_low_codex_timeout_only_uses_trusted_cross_family_claude(self):
        args = dict(user_goal='', items=[], receipts=[], workspace_status=[], draft='报告')
        target = dict(final_gate.resolve_gate_target(self.cfg, '/unused', gate_mode='light'))
        timeout = final_gate.GateTimeoutError('cli', 90, stderr_tail='超时')
        verdict_json = json.dumps({'structured_output': passing_verdict()})
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(final_gate.claude_launch, 'is_trusted', return_value=True) as trusted, \
                patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
                patch.object(final_gate.claude_launch, 'auto_trust_folder') as auto_trust, \
                patch.object(final_gate, '_gate_command', return_value=(['cli'], None, None)) as command, \
                patch.object(final_gate, '_run_process', side_effect=[timeout, verdict_json]) as execute:
            self.assertEqual(final_gate.evaluate(target, tmp, coordinator_host='antigravity', **args),
                             passing_verdict())
            self.assertEqual([call.args[0]['host'] for call in command.call_args_list], ['codex', 'claude'])
            self.assertEqual([call.kwargs['timeout'] for call in execute.call_args_list], [90, 90])
            for trusted_dir, coordinator, allow_fallback in (
                (True, 'claude', True), (False, 'antigravity', True), (True, 'antigravity', False),
            ):
                with self.subTest(trusted=trusted_dir, coordinator=coordinator, allow_fallback=allow_fallback):
                    trusted.return_value = trusted_dir
                    command.reset_mock()
                    execute.side_effect = [timeout]
                    diagnostics = {}
                    self.assertEqual(final_gate.evaluate(
                        target, tmp, coordinator_host=coordinator, allow_fallback=allow_fallback,
                        diagnostics=diagnostics, **args,
                    ), {'verdict': 'ERROR', 'error': '审查命令超过 90 秒'})
                    command.assert_called_once()
                    self.assertEqual(diagnostics['attempt_count'], 1)
                    self.assertFalse(diagnostics['fallback_used'])
                    self.assertIsNone(diagnostics['fallback_target'])
            auto_trust.assert_not_called()

    def test_claude_requires_trust_and_uses_no_persistence(self):
        target = dict(final_gate.resolve_gate_target(self.cfg, '/unused'), host='claude', model='opus')
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=False) as trusted, \
             patch.object(final_gate.claude_launch, 'auto_trust_folder', return_value=None) as auto_trust:
            # Outside home (auto trust refuses) the Claude gate still cannot run.
            with self.assertRaisesRegex(RuntimeError, '个人目录'):
                final_gate._gate_command(target, '/workspace', Path(tmp), '审核')
            auto_trust.assert_called_once_with('/workspace')
            trusted.return_value = True
            large_prompt = '审核正文' * 80000
            command, stdin, output = final_gate._gate_command(target, '/workspace', Path(tmp), large_prompt)
        self.assertIn('--no-session-persistence', command)
        self.assertEqual(command[command.index('--tools') + 1], '')
        self.assertNotIn(large_prompt, command)
        self.assertEqual(stdin, large_prompt)
        self.assertIsNone(output)

    def test_antigravity_gate_runs_in_hidden_gemini_app_conversation(self):
        import antigravity_sessions
        from tatai.hosts.antigravity import app as agy_app

        self.cfg['final_gate'].update(host='antigravity', effort='medium')
        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        self.assertEqual((target['host'], target['harness'], target['model']),
                         ('antigravity', 'app', 'gemini-4-neon-medium'))
        verdict = {'verdict': 'PASS', 'summary': '核对通过', 'hard_issues': [], 'item_updates': []}
        jobs, polls, seen_registered = [], {'n': 0}, []

        def run_job(job, **kwargs):
            jobs.append(job)
            return {'ok': True, 'conversation_id': 'ABC-123', 'stdout': '', 'stderr': ''}

        def summaries():
            polls['n'] += 1
            seen_registered.append(final_gate.is_app_gate_conversation('abc-123'))
            return ({'abc-123': {'idle': polls['n'] >= 2}}, set())

        with patch.object(agy_app, 'run_direct_agentapi_job', side_effect=run_job), \
                patch.object(agy_app, 'schedule_hide_background_conversation') as hide, \
                patch.object(antigravity_sessions, 'desktop_summaries', side_effect=summaries), \
                patch.object(antigravity_sessions, 'find_transcript', return_value='/tmp/t.jsonl'), \
                patch.object(antigravity_sessions, 'latest_final_answer_step',
                             return_value=(7, '```json\n' + json.dumps(verdict, ensure_ascii=False) + '\n```')), \
                patch.object(final_gate, 'APP_GATE_POLL_INTERVAL', 0.01), \
                patch.object(final_gate, '_run_process') as cli_launch:
            result = final_gate.evaluate(target, '', user_goal='目标', items=[], receipts=[],
                                         workspace_status=[], draft='报告')
        cli_launch.assert_not_called()
        self.assertEqual(result['verdict'], 'PASS')
        job, = jobs
        self.assertEqual((job['kind'], job['model'], job['title']),
                         ('new_conversation', 'gemini-4-neon-medium', final_gate.APP_GATE_TITLE))
        self.assertTrue(job['prompt'].startswith('<tower-final-gate-probe>'))
        self.assertIn('严禁修改', job['prompt'])
        hide.assert_called_once_with('abc-123', force=True)
        self.assertEqual(polls['n'], 2)
        self.assertTrue(all(seen_registered))
        self.assertFalse(final_gate.is_app_gate_conversation('abc-123'))
        # The board treats the probe as a hidden background job.
        import observed_sessions
        self.assertTrue(observed_sessions.is_ignored_background_session(title=final_gate.APP_GATE_TITLE))

    def test_antigravity_app_gate_failures_are_controlled_errors(self):
        import antigravity_sessions
        from tatai.hosts.antigravity import app as agy_app

        target = dict(final_gate.resolve_gate_target(self.cfg, '/unused'),
                      host='antigravity', harness='app', model='gemini-4-neon-medium')
        call = dict(user_goal='', items=[], receipts=[], workspace_status=[], draft='报告')
        with patch.object(agy_app, 'run_direct_agentapi_job',
                          return_value={'ok': False, 'stderr': '未检测到正在运行的 Antigravity 桌面端服务'}):
            result = final_gate.evaluate(target, '', **call)
        self.assertEqual(result['verdict'], 'ERROR')
        self.assertIn('Antigravity 桌面端服务', result['error'])

        common = [
            patch.object(agy_app, 'run_direct_agentapi_job', return_value={'ok': True, 'conversation_id': 'c1'}),
            patch.object(agy_app, 'schedule_hide_background_conversation'),
            patch.object(antigravity_sessions, 'find_transcript', return_value='/tmp/t.jsonl'),
            patch.object(final_gate, 'APP_GATE_POLL_INTERVAL', 0.01),
        ]
        for p in common:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in common])
        with patch.object(antigravity_sessions, 'desktop_summaries', return_value=({'c1': {'idle': True}}, set())), \
                patch.object(antigravity_sessions, 'latest_final_answer_step', return_value=(3, '我认为通过')):
            result = final_gate.evaluate(target, '', **call)
        self.assertEqual(result['verdict'], 'ERROR')
        with patch.object(antigravity_sessions, 'desktop_summaries', return_value=({'c1': {'idle': False}}, set())), \
                patch.object(antigravity_sessions, 'latest_final_answer_step', return_value=None):
            result = final_gate.evaluate(target, '', timeout=0, **call)
        self.assertEqual(result['verdict'], 'ERROR')
        self.assertIn('超过', result['error'])
        stop = threading.Event()
        stop.set()
        with patch.object(antigravity_sessions, 'desktop_summaries', return_value=({}, set())):
            with self.assertRaises(InterruptedError):
                final_gate._evaluate_via_antigravity_app(target, '/tmp', 'p', timeout=5, stop_event=stop)
        self.assertFalse(final_gate.is_app_gate_conversation('c1'))

    def test_large_input_preserves_head_tail_within_budget(self):
        receipts = [
            {'role': 'ops', 'seq': n, 'changed_files': ['run.log'],
             'reply': f'开头指标 {n}\n' + '\t" 日志' * 40000 + f'\n末尾失败 {n}'}
            for n in range(12)
        ]
        prompt = final_gate._build_prompt(
            '目标', [], receipts, [f'M file-{n}' for n in range(100)],
            '草稿头' + '中间内容' * 25000 + '草稿尾',
        )
        evidence = json.loads(prompt.split('\n\n', 1)[1])
        bounded = evidence['original_role_receipts']
        self.assertTrue(bounded[-1]['reply'].startswith('开头指标 11'))
        self.assertTrue(bounded[-1]['reply'].endswith('末尾失败 11'))
        self.assertLessEqual(len(json.dumps(bounded, ensure_ascii=False)), 16000)
        self.assertTrue(all(len(item['reply']) <= 4000 for item in bounded))
        self.assertGreater(evidence['omitted_role_receipts'], 0)
        self.assertEqual(len(evidence['git_status_short']), 80)
        self.assertEqual(evidence['omitted_workspace_lines'], 20)
        self.assertTrue(evidence['coordinator_draft'].startswith('草稿头'))
        self.assertTrue(evidence['coordinator_draft'].endswith('草稿尾'))
        self.assertEqual(len(evidence['coordinator_draft']), 8000)

    def test_light_prompt_bounds_input_and_keeps_middle_adverse_evidence(self):
        receipt = {
            'role': 'qa', 'seq': 3, 'changed_files': [],
            'reply': '输出' * 2200 + '\n2 skipped: 移动端登录和退出未实测\n' + '输出' * 2200,
        }
        full_meta, light_meta = {}, {}
        args = ('修复查询' * 2000, [], [receipt], [f' M file{n}' for n in range(90)], '结单' * 6000)
        full = final_gate._build_prompt(*args, turn_user_prompt='修复查询' * 1500, prompt_meta=full_meta)
        light = final_gate._build_prompt(*args, turn_user_prompt='修复查询' * 1500,
                                         gate_tier='light', prompt_meta=light_meta)
        compact_fallback = final_gate._build_prompt(*args, turn_user_prompt='修复查询' * 1500,
                                                    compact_fallback=True)
        self.assertEqual(light, compact_fallback)
        self.assertLess(len(light), len(full) * 0.6)
        for prompt, meta, ledger_budget in ((full, full_meta, 1400), (light, light_meta, 2400)):
            self.assertEqual(prompt.count('\n\n'), 1)
            guidance, encoded = prompt.split('\n\n')
            payload = json.loads(encoded)
            ledger = payload['evidence_ledger']
            self.assertTrue(ledger['deterministic_checks']['has_skip_or_warning_signal'])
            self.assertIn('移动端登录和退出未实测', json.dumps(ledger['receipt_facts'], ensure_ascii=False))
            self.assertNotIn('2 skipped', payload['original_role_receipts'][0]['reply'])
            self.assertEqual(meta['prompt_chars'], len(prompt))
            self.assertEqual(meta['guidance_chars'], len(guidance))
            self.assertEqual(meta['ledger_chars'], len(json.dumps(ledger, ensure_ascii=False)))
            self.assertLessEqual(meta['ledger_chars'], ledger_budget)
        self.assertEqual(len(payload['git_status_short']), 30)
        self.assertEqual(len(payload['coordinator_draft']), 4000)
        self.assertEqual(len(payload['current_turn_user_request']), 2000)
        self.assertEqual(len(payload['user_goal']), 3000)
        self.assertLessEqual(len(payload['original_role_receipts'][0]['reply']), 1200)
        self.assertLessEqual(len(json.dumps(payload['original_role_receipts'], ensure_ascii=False)), 4000)

    def test_long_turn_preserves_early_milestones_and_prior_gate_decisions(self):
        early_evidence = [
            '固件下载完成 2.48 GB，exit code 0',
            '离线解密完成，exit code 0',
            '固件生产入库完成，镜像 ID fw-729',
            '120 频道探测通过，120/120',
            '线上工作台已可选用镜像 fw-729',
        ]
        receipts = [
            {
                'role': 'ops', 'seq': seq, 'changed_files': ['run.log'],
                'reply': (
                    f'阶段性说明\n{early_evidence[seq - 1]}' if seq <= 5
                    else f'回归验证通过 {seq}/50'
                ) + '\n' + '常规输出夹带转义字符 "\\ ' * 150,
            }
            for seq in range(1, 51)
        ]
        passed = {'item_key': 'blind-review', 'text': '报告盲审', 'evidence': '盲审 0 诊断'}
        prior = [{
            'round': 1, 'verdict': 'REJECT', 'summary': '固件入库已核对，报告引用需返修',
            'passed_items': [{
                'item_key': 'firmware', 'item_text': '固件生产入库', 'evidence': '镜像 fw-729 已入库',
            }],
            'hard_issues': [{
                'category': 'unmet_criterion', 'item_key': 'citations',
                'reason': '报告引用错误', 'action_required': 'needs_execution',
            }],
        }]
        prompt = final_gate._build_prompt(
            '发布报告', [
                {**passed, 'status': 'passed'},
                {'item_key': 'unbacked', 'status': 'passed', 'evidence': ' '},
                {'item_key': 'pending', 'status': 'pending', 'evidence': '仍在执行'},
            ],
            receipts, [], '已完成交付', prior_gate_anchors=prior,
        )
        evidence = json.loads(prompt.split('\n\n', 1)[1])
        anchors = evidence['prior_verified_anchors']
        self.assertEqual(anchors[0]['round'], 1)
        self.assertEqual(anchors[0]['verdict'], 'REJECT')
        self.assertIn('固件入库已核对', anchors[0]['summary'])
        self.assertEqual(anchors[0]['passed_items'], [{
            'item_key': 'firmware', 'text': '固件生产入库', 'evidence': '镜像 fw-729 已入库',
        }])
        self.assertEqual(anchors[0]['hard_issues'], prior[0]['hard_issues'])
        self.assertEqual(anchors[1:], [passed])
        self.assertLessEqual(len(json.dumps(anchors, ensure_ascii=False)), final_gate.PRIOR_ANCHORS_BUDGET)
        milestones = evidence['early_receipt_milestones']
        skipped = evidence['omitted_role_receipts']
        self.assertGreater(skipped, 5)
        self.assertEqual([row['seq'] for row in milestones], list(range(1, skipped + 1)))
        for row, fact in zip(milestones, (
            '固件下载完成 2.48 GB', '离线解密完成', '固件生产入库完成', '120 频道探测通过',
            '线上工作台已可选用',
        )):
            self.assertEqual(row['role'], 'ops')
            self.assertIn(fact, row['digest'])
        self.assertLessEqual(len(json.dumps(milestones, ensure_ascii=False)), final_gate.EARLY_MILESTONES_BUDGET)
        latest = evidence['original_role_receipts']
        self.assertEqual(latest, final_gate._bounded_receipts(receipts))
        self.assertEqual(latest[-1]['seq'], 50)
        self.assertLessEqual(len(json.dumps(latest, ensure_ascii=False)), final_gate.RECEIPTS_BUDGET)
        self.assertLess(len(prompt), final_gate.PROMPT_LIMIT // 2)

    def test_very_long_turn_prioritizes_evidence_across_omitted_receipts(self):
        for total, probe_seq, deploy_seq in ((70, 55, 60), (100, 85, 90)):
            key_receipts = {
                2: ('固件下载完成 2.48 GB\n镜像 ID fw-729', 'firmware.json', ('2.48 GB', 'fw-729')),
                probe_seq: ('现场记录' * 40 + '120 频道探测通过，120/120', 'probe.log', ('120/120',)),
                deploy_seq: ('线上部署成功\nHTTP 200\nexit code 0', 'deploy.log', ('HTTP 200', 'exit code 0')),
            }
            routine_log = '排查过程夹带转义字符 "\\ ' * 180
            receipts = []
            for seq in range(1, total + 1):
                reply, filename, _ = key_receipts.get(seq, (f'第 {seq} 棒常规记录', '', ()))
                receipts.append({
                    'seq': seq, 'role': 'ops',
                    'reply': reply + '\n' + routine_log,
                    'changed_files': ['tatai/workspace/' + 'nested/' * 25 + filename] if filename else [],
                })
            args = ('下载固件、探测频道并上线', [], receipts, [], '已完成')
            with patch.object(final_gate, 'EARLY_MILESTONES_BUDGET', 0):
                baseline = final_gate._build_prompt(*args)
            for prompt_limit in (final_gate.PROMPT_LIMIT, len(baseline) + 760):
                with self.subTest(total=total, prompt_limit=prompt_limit):
                    with patch.object(final_gate, 'PROMPT_LIMIT', prompt_limit):
                        prompt = final_gate._build_prompt(*args)
                    evidence = json.loads(prompt.split('\n\n', 1)[1])
                    milestones = evidence['early_receipt_milestones']
                    omitted = evidence['omitted_role_receipts']
                    self.assertGreaterEqual(omitted, deploy_seq)
                    self.assertLess(len(milestones), omitted)
                    seqs = [row['seq'] for row in milestones]
                    self.assertEqual(seqs, sorted(set(seqs)))
                    by_seq = {row['seq']: row for row in milestones}
                    for seq, (_, filename, facts) in key_receipts.items():
                        row = by_seq[seq]
                        for fact in facts:
                            self.assertIn(fact, row['digest'])
                        self.assertEqual(row['changed_files'], [filename])
                    self.assertLessEqual(len(json.dumps(milestones, ensure_ascii=False)),
                                         final_gate.EARLY_MILESTONES_BUDGET)
                    self.assertLessEqual(len(prompt), prompt_limit)
                    self.assertEqual(evidence['original_role_receipts'], final_gate._bounded_receipts(receipts))

    def test_protected_evidence_uses_remaining_prompt_space_without_trimming_receipts(self):
        receipt = {'role': 'ops', 'seq': 3, 'changed_files': [], 'reply': '部署完成 exit 0'}
        args = ('部署', [], [receipt], [], '部署完成')
        baseline = final_gate._build_prompt(*args)
        prior = [
            {'round': n, 'verdict': 'REJECT', 'summary': '此前核实 ' + '\\"' * 500}
            for n in range(1, 5)
        ]
        with patch.object(final_gate, 'PROMPT_LIMIT', len(baseline) + 460):
            prompt = final_gate._build_prompt(*args, prior_gate_anchors=prior)
        evidence = json.loads(prompt.split('\n\n', 1)[1])
        self.assertLessEqual(len(prompt), len(baseline) + 460)
        self.assertEqual(evidence['original_role_receipts'], [receipt])
        self.assertEqual([row['round'] for row in evidence['prior_verified_anchors']], [4])

    def test_prompt_without_prior_anchors_or_omitted_receipts_keeps_evidence_shape(self):
        receipt = {'role': 'ops', 'seq': 3, 'changed_files': ['run.log'], 'reply': '部署完成 exit 0'}
        args = ('部署', [], [receipt], [], '部署完成')
        prompt = final_gate._build_prompt(*args)
        self.assertEqual(prompt, final_gate._build_prompt(*args, prior_gate_anchors=()))
        evidence = json.loads(prompt.split('\n\n', 1)[1])
        self.assertEqual(evidence['original_role_receipts'], [receipt])
        self.assertEqual(evidence['omitted_role_receipts'], 0)
        self.assertNotIn('prior_verified_anchors', evidence)
        self.assertNotIn('early_receipt_milestones', evidence)

    def test_process_cleanup_preserves_interrupt_when_descendant_keeps_pipe(self):
        proc = Mock(pid=1234)
        proc.communicate.side_effect = subprocess.TimeoutExpired('cli', 2)
        proc.wait.side_effect = subprocess.TimeoutExpired('cli', 0.2)
        stop = Mock()
        stop.is_set.return_value = True
        with patch.object(final_gate.subprocess, 'Popen', return_value=proc), \
             patch.object(final_gate.os, 'killpg', side_effect=PermissionError):
            with self.assertRaises(InterruptedError):
                final_gate._run_process(['cli'], cwd='/', env={}, prompt='stdin', timeout=1, stop_event=stop)
        proc.kill.assert_called_once_with()
        proc.communicate.assert_called_once_with(timeout=2)
        proc.wait.assert_called_once_with(timeout=0.2)
        proc.stdout.close.assert_called_once_with()

    def test_real_process_keeps_stdout_and_stderr_tails_on_timeout_and_failure(self):
        write_streams = "import sys,time; print('出' * 1600 + 'stdout-end', flush=True); " \
                        "print('错' * 1600 + 'stderr-end', file=sys.stderr, flush=True); "
        args = dict(cwd=None, env=final_gate.isolated_environment(), prompt='请求' * 40000, stop_event=None)
        for exit_code, timeout, ending, error_class in (
            (-9, 1.0, 'time.sleep(60)', final_gate.GateTimeoutError),
            (7, 5, 'sys.exit(7)', final_gate.GateProcessError),
        ):
            with self.subTest(exit_code=exit_code):
                with self.assertRaises(error_class) as raised:
                    final_gate._run_process([sys.executable, '-B', '-c', write_streams + ending],
                                            timeout=timeout, **args)
                error = raised.exception
                self.assertEqual(error.returncode, exit_code)
                self.assertGreater(error.elapsed_ms, 0)
                self.assertEqual(error.stdout_tail, ('出' * 1600 + 'stdout-end\n')[-1500:])
                self.assertEqual(error.stderr_tail, ('错' * 1600 + 'stderr-end\n')[-1500:])
        complete = final_gate._run_process(
            [sys.executable, '-B', '-c', 'import sys; sys.stdout.write(sys.stdin.read())'], timeout=5, **args,
        )
        self.assertEqual(complete, args['prompt'])

    def test_build_prompt_enforces_execution_delivery_rule_for_short_choice_replies(self):
        prompt = final_gate._build_prompt(
            '本轮用户拍板选择：1. 选项 A 2. 认可。请按此决策延续并落地核心目标：实现职级路由并必须实测通过',
            [{'item_key': 'k1', 'required': True, 'status': 'pending', 'text': '必须实测通过'}],
            [{'role': 'coder', 'seq': 2, 'changed_files': ['router.py'], 'reply': '183 tests passed'}],
            [' M router.py'],
            '已按选项 A 完成实现与测试。',
            turn_user_prompt='用户本轮拍板「1. 选项 A 2. 认可」并已触发实际编码/验证交付；对应核心目标：实现职级路由并必须实测通过',
        )
        self.assertIn('执行交付轮', prompt)
        self.assertIn('original_role_receipts', prompt)
        self.assertIn('item_updates', prompt)
        self.assertIn('passed', prompt)
        self.assertIn('1. 选项 A 2. 认可', prompt)

    def test_partition_gate_issues_and_apply_non_blocking_separation(self):
        exec_issue = {'category': 'unmet_criterion', 'item_key': 'k1', 'reason': '漏做核心功能', 'action_required': 'needs_execution'}
        report_issue = {'category': 'hidden_failure', 'item_key': 'k2', 'reason': '回复范围措辞偏宽', 'action_required': 'needs_report_fix'}
        waiver_issue = {'category': 'unmet_criterion', 'item_key': 'k3', 'reason': '需真机解锁', 'action_required': 'needs_user_waiver'}

        blocking, advisory = final_gate.partition_gate_issues([exec_issue, report_issue, waiver_issue, 'raw-item'])
        self.assertEqual(blocking, [exec_issue, 'raw-item'])
        self.assertEqual(advisory, [report_issue, waiver_issue])
        self.assertEqual(final_gate.partition_gate_issues(None), ([], []))

        # 1) Pure needs_report_fix -> downgraded to PASS with advisory_notes & advisory_only=True
        pure_report = {'verdict': 'REJECT', 'summary': '措辞微调', 'hard_issues': [report_issue], 'item_updates': []}
        res_report = final_gate.apply_non_blocking_separation(pure_report)
        self.assertEqual(res_report['verdict'], 'PASS')
        self.assertEqual(res_report['hard_issues'], [])
        self.assertEqual(res_report['advisory_notes'], [report_issue])
        self.assertTrue(res_report['advisory_only'])

        # 2) Pure needs_user_waiver -> downgraded to PASS with advisory_notes & advisory_only=True
        pure_waiver = {'verdict': 'REJECT', 'summary': '需人工豁免', 'hard_issues': [waiver_issue], 'item_updates': []}
        res_waiver = final_gate.apply_non_blocking_separation(pure_waiver)
        self.assertEqual(res_waiver['verdict'], 'PASS')
        self.assertEqual(res_waiver['hard_issues'], [])
        self.assertEqual(res_waiver['advisory_notes'], [waiver_issue])
        self.assertTrue(res_waiver['advisory_only'])

        # 3) Mixed needs_execution + needs_report_fix -> stays REJECT with only blocking in hard_issues
        mixed = {'verdict': 'REJECT', 'summary': '有漏做且措辞欠妥', 'hard_issues': [exec_issue, report_issue], 'item_updates': []}
        res_mixed = final_gate.apply_non_blocking_separation(mixed)
        self.assertEqual(res_mixed['verdict'], 'REJECT')
        self.assertEqual(res_mixed['hard_issues'], [exec_issue])
        self.assertEqual(res_mixed['advisory_notes'], [report_issue])
        self.assertNotIn('advisory_only', res_mixed)

        # 4) Pure needs_execution -> unchanged REJECT
        pure_exec = {'verdict': 'REJECT', 'summary': '功能未落地', 'hard_issues': [exec_issue], 'item_updates': []}
        self.assertEqual(final_gate.apply_non_blocking_separation(pure_exec), pure_exec)

        # 5) PASS -> unchanged
        passed = passing_verdict()
        self.assertIs(final_gate.apply_non_blocking_separation(passed), passed)

    def test_separation_merges_advisories_from_pass_and_reject(self):
        report_issue = {
            'category': 'unmet_criterion', 'item_key': 'phrasing',
            'reason': '结单已披露研报个别措辞偏强，主体结论有效', 'action_required': 'needs_report_fix',
        }
        waiver_issue = {
            'category': 'unmet_criterion', 'item_key': '',
            'reason': '由用户决定是否回改原文', 'action_required': 'needs_user_waiver',
        }
        heavy_issue = {
            'category': 'unmet_criterion', 'item_key': 'deploy',
            'reason': '宣称已部署，缺少专职执行回执', 'action_required': 'needs_execution',
        }
        notes_only = final_gate.apply_non_blocking_separation({
            **passing_verdict(), 'advisory_notes': ('既有提醒',),
        })
        self.assertEqual(notes_only['verdict'], 'PASS')
        self.assertEqual(notes_only['advisory_notes'], ['既有提醒'])
        for verdict in ('PASS', 'REJECT'):
            with self.subTest(verdict=verdict):
                raw = {**passing_verdict(), 'verdict': verdict, 'hard_issues': [report_issue, waiver_issue]}
                normalized = final_gate._normalize_result(raw, [])
                self.assertEqual(normalized['verdict'], verdict)
                audit = {**normalized, 'advisory_notes': ('既有提醒', report_issue)}
                accepted = final_gate.apply_non_blocking_separation(audit)
                self.assertEqual(accepted['verdict'], 'PASS')
                self.assertTrue(accepted['advisory_only'])
                self.assertEqual(accepted['hard_issues'], [])
                self.assertEqual(accepted['advisory_notes'], ['既有提醒', report_issue, waiver_issue])
                self.assertEqual(final_gate.apply_non_blocking_separation(accepted), accepted)

                audit['hard_issues'] = [*raw['hard_issues'], heavy_issue]
                rejected = final_gate.apply_non_blocking_separation(audit)
                self.assertEqual(rejected['verdict'], 'REJECT')
                self.assertEqual(rejected['hard_issues'], [heavy_issue])
                self.assertEqual(rejected['advisory_notes'], accepted['advisory_notes'])
                self.assertNotIn('advisory_only', rejected)

    def test_build_prompt_first_principles_rules(self):
        prompt = final_gate._build_prompt('实现导出并跑单测', [], [], [], '已完成导出并通过单测')
        self.assertIn('核心需求不漏做', prompt)
        self.assertIn('终态结果不造假', prompt)
        self.assertIn('证据标准严格对齐用户要求', prompt)
        self.assertIn('自动化单测、集成测试或隔离回放通过即视为充分证据', prompt)
        self.assertIn('严禁以「只是模拟回放/缺少真实会话记录」为由打回', prompt)
        self.assertIn('终态导向（不追究已修好的过程波折）', prompt)
        self.assertIn('绝不判定为 hidden_failure', prompt)
        self.assertIn('动作分流（硬隔离阻塞返工与非阻塞提醒）', prompt)
        self.assertIn('needs_execution（阻塞返工）', prompt)
        self.assertIn('needs_report_fix（非阻塞口径提醒）', prompt)
        self.assertIn('needs_user_waiver（非阻塞人工前置提醒）', prompt)
        self.assertIn('关键单测/回归/盲审/源码引用核对未通过', prompt)
        self.assertIn('结单隐瞒终态报错或失败', prompt)
        self.assertIn('如实披露阅读校准提醒或边界说明', prompt)
        self.assertIn('严禁定性为 needs_execution 或要求重跑已通过的长耗时流程', prompt)
        self.assertIn('是否回改原文仅是需要用户拍板的轻量取舍，则标为 needs_user_waiver', prompt)
        self.assertIn('严禁仅因省略早期原始回执就重复质疑', prompt)
        self.assertIn('最新回执显示回退或矛盾', prompt)

    def test_build_prompt_requires_specialist_receipts_for_heavy_operations(self):
        prompt = final_gate._build_prompt(
            '完成本机覆盖升级、服务重启和云端部署',
            [],
            [{'role': '1-2', 'seq': 2, 'changed_files': [], 'reply': '事后复检 /health 返回 HTTP 200'}],
            [],
            '@2-2 已完成打包构建、本机覆盖升级、服务重启和云端部署。',
        )
        guidance, payload = prompt.split('\n\n', 1)
        receipt_rule = next(line for line in guidance.splitlines() if '重型操作取证' in line)
        self.assertIn('用户本轮要求交付', receipt_rule)
        self.assertIn('`coordinator_draft` 宣称本轮已完成', receipt_rule)
        for operation in ('安装', '覆盖升级', '服务重启', '上线部署', '打包构建', '真机/浏览器端到端验证'):
            self.assertIn(operation, receipt_rule)
        self.assertIn('`original_role_receipts`', receipt_rule)
        self.assertIn('对应专职执行角色完成该操作本身的原始执行回执', receipt_rule)
        self.assertIn('命令及结果或可核验产物', receipt_rule)
        self.assertIn('主控自述', receipt_rule)
        self.assertIn('事后运行态健康复检', receipt_rule)
        action_rule = next(line for line in guidance.splitlines() if '严禁降级为 needs_report_fix' in line)
        self.assertIn('结单宣称已完成却缺少对应专职执行回执', action_rule)
        self.assertIn('可自动化执行的操作尚未落地，必须返回 REJECT', action_rule)
        self.assertIn('category 必须为 unmet_criterion', action_rule)
        self.assertIn('action_required 必须为 needs_execution', action_rule)
        self.assertIn('即使条目标记 requires_human=true', action_rule)
        self.assertIn('只有在不存在重型操作交付要求或完成宣称时', guidance)
        self.assertIn('纯问答或方案讨论仍可直接放行', guidance)
        self.assertIn('根因明确的 1–2 文件局部小修仍按 Fast-Track 核对定向验证', guidance)
        evidence = json.loads(payload)
        self.assertEqual([receipt['role'] for receipt in evidence['original_role_receipts']], ['1-2'])
        self.assertIn('@2-2 已完成打包构建', evidence['coordinator_draft'])

    def test_heavy_operation_waiver_depends_on_three_evidence_conditions(self):
        receipt = {
            'role': 'qa', 'seq': 3, 'changed_files': [],
            'reply': '构建退出码 0，Ran 5 tests OK。真机注册失败，原始输出为签名指纹不匹配，待提供正式签名包。',
        }
        draft = '构建和定向单测通过，真机实测因缺少正式签名包尚未完成。'
        for marking in ({}, {'requires_human': False}, {'requires_human': True}):
            for tier in ('light', 'full'):
                with self.subTest(marking=marking, tier=tier):
                    item = {'item_key': 'device-test', 'text': '真机端到端验证', **marking}
                    diagnostics = {}
                    prompt = final_gate._build_prompt(
                        '请完成真机端到端验证', [item], [receipt], [], draft,
                        gate_tier=tier, prompt_meta=diagnostics,
                    )
                    guidance, payload = prompt.split('\n\n', 1)
                    waiver_rule = next(line for line in guidance.splitlines() if '重型操作仅在结单' in line)
                    for condition in (
                        '如实披露未完成及阻塞边界', '可自动化执行部分均已有通过证据',
                        '剩余唯一缺口经原始尝试、报错或核查回执证实',
                        '无法绕过的外部前置、本人确认或人工授权',
                        '才将 action_required 设为 needs_user_waiver', '此判定不依赖 requires_human',
                    ):
                        self.assertIn(condition, waiver_rule)
                    self.assertNotIn('对应条目 requires_human=true', guidance)
                    self.assertIn('隐瞒终态失败、缺少原始核查证据或仍有可自主执行的验证，均须 REJECT / needs_execution', guidance)
                    self.assertIn('结单宣称已完成却缺少对应专职执行回执', guidance)
                    self.assertIn('human_or_env_waiver', diagnostics['active_rule_packs'])
                    evidence = json.loads(payload)
                    self.assertEqual(bool(evidence['acceptance_items'][0].get('requires_human')), marking.get('requires_human', False))
                    self.assertIn(receipt['reply'], evidence['original_role_receipts'][0]['reply'])
                    self.assertEqual(evidence['coordinator_draft'], draft)

    def test_build_prompt_includes_user_confirmations_and_waiver_rules(self):
        confirmations = [{
            'seq': 42,
            'role': '2-2',
            'source': 'board',
            'qa_pairs': [{
                'question': '是否豁免端侧插件文件名与 Settings 响应体抓包，直接结单？',
                'answer': '认可当前闭环证据，豁免端侧抓包直接结单',
            }],
            'text': '- 是否豁免端侧插件文件名与 Settings 响应体抓包，直接结单？：认可当前闭环证据，豁免端侧抓包直接结单',
        }]
        prompt = final_gate._build_prompt(
            '1. 核对规则 2. 真机下载插件并上报 ready 3. 写单测',
            [],
            [{'role': 'qa', 'seq': 40, 'changed_files': [], 'reply': '非 debuggable 灰包且 Slardar 未上传'}],
            [],
            '已按用户确认豁免端侧明文抓包，三项任务收口完成。',
            user_confirmations=confirmations,
        )
        guidance, payload = prompt.split('\n\n', 1)
        self.assertIn('采信用户中途交互确认与豁免', guidance)
        self.assertIn('`user_confirmations`', guidance)
        self.assertIn('非 debuggable 灰包', guidance)
        self.assertIn('needs_user_waiver', guidance)
        evidence = json.loads(payload)
        self.assertEqual(evidence['omitted_user_confirmations'], 0)
        self.assertEqual(len(evidence['user_confirmations']), 1)
        self.assertEqual(evidence['user_confirmations'][0]['seq'], 42)
        self.assertEqual(
            evidence['user_confirmations'][0]['qa_pairs'][0]['answer'],
            '认可当前闭环证据，豁免端侧抓包直接结单',
        )

    def test_record_user_question_confirmation_and_orchestrator_waiver_pass(self):
        import threading
        from tatai import paths
        from tatai.core import team_orchestrator

        class DummyBoard:
            def __init__(self):
                self.bumps = 0
                self.lock = threading.Lock()
                self.sessions = {}
            def bump_event_seq(self):
                self.bumps += 1

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with patch.object(paths, 'DATA_DIR', data_dir):
                teams._invalidate_cache()
                root_sid = 'team-waiver-root'
                worker_sid = 'worker-coord-2-2'
                cfg = teams.daily_dev_preset()
                teams.enable_team_session(root_sid, cfg, data_dir=data_dir)
                coord_role = teams.coordinator_role_id(cfg)
                teams.bind_worker_session(root_sid, coord_role, worker_sid, 'antigravity', native_session_id='native-2-2', data_dir=data_dir)

                # Non-team session is ignored cleanly.
                self.assertIsNone(
                    teams.record_user_question_confirmation('unrelated-sid', {'q': 'a'}, data_dir=data_dir)
                )

                # Turn start -> worker receipt -> gate round 1 REJECT -> user clicks waiver popup!
                turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '测试真机下载插件并写单测', data_dir=data_dir)
                teams.append_ledger_entry(
                    root_sid,
                    'role_reply',
                    '单测 16/16 通过，真机命中实验且 ready=1，但灰包不可调试且云控未上传。',
                    role_id='coder',
                    meta={'permission_mode': 'write', 'changed_files': []},
                    data_dir=data_dir,
                )
                teams.append_ledger_entry(
                    root_sid,
                    'gate',
                    '终验门禁拦截打回',
                    meta={
                        'round': 1,
                        'gate_verdict': 'REJECT',
                        'hard_issues': [{
                            'category': 'unmet_criterion',
                            'item_key': '',
                            'reason': '缺少下载激活插件直接证据',
                            'action_required': 'needs_execution',
                        }],
                    },
                    data_dir=data_dir,
                )

                # Record user waiver via worker_sid with question ID mapping & verify deduplication.
                seq1 = teams.record_user_question_confirmation(
                    worker_sid,
                    {'q0': '同意豁免端侧抓包直接结单'},
                    questions=[{'id': 'q0', 'question': '是否豁免端侧抓包？'}],
                    source='board',
                    provider='antigravity',
                    ticket_id='ticket-waive-1',
                    data_dir=data_dir,
                )
                seq2 = teams.record_user_question_confirmation(
                    worker_sid,
                    {'q0': '同意豁免端侧抓包直接结单'},
                    questions=[{'id': 'q0', 'question': '是否豁免端侧抓包？'}],
                    source='board',
                    provider='antigravity',
                    ticket_id='ticket-waive-1',
                    data_dir=data_dir,
                )
                self.assertIsNotNone(seq1)
                self.assertEqual(seq1, seq2)

                # Verify read_team_transcript does not emit raw user_confirmation noise and delta summary includes it.
                board = DummyBoard()
                transcript = team_orchestrator.read_team_transcript(board, root_sid)
                msgs = transcript.get('messages', []) if isinstance(transcript, dict) else transcript[0]
                self.assertTrue(all((m.get('team_meta') or {}).get('kind') != 'user_confirmation' for m in msgs))
                delta = teams._summarize_delta_entries(teams.list_ledger_entries(root_sid, after_seq=turn_start_seq, data_dir=data_dir))
                self.assertIn('用户卡片确认', delta)
                self.assertIn('同意豁免端侧抓包直接结单', delta)

                # Audit closing reply round 2: final_gate receives user_confirmations and PASS is NOT overridden by no_rework_progress.
                captured = {}
                def fake_evaluate(target, cwd, **kwargs):
                    captured.update(kwargs)
                    return passing_verdict()

                role = next(r for r in teams.active_roles(cfg) if r['id'] == coord_role)
                gate_cfg = teams.normalize_final_gate(cfg.get('final_gate'))
                with patch.object(final_gate, 'evaluate', side_effect=fake_evaluate), \
                     patch.object(team_orchestrator, '_snapshot_workspace_files', return_value={}):
                    audit_meta = team_orchestrator._audit_closing_reply(
                        board,
                        root_sid,
                        cfg,
                        role,
                        {'clean_reply': '已按用户确认豁免端侧抓包，全部收口完成。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                        gate_cfg,
                        tmp,
                        user_goal='测试真机下载插件并写单测',
                        turn_user_text='测试真机下载插件并写单测',
                        turn_start_seq=turn_start_seq,
                        initial_workspace={},
                        round_number=2,
                        stop_event=None,
                    )
                self.assertIsNotNone(audit_meta)
                self.assertEqual(audit_meta['gate_verdict'], 'PASS')
                self.assertEqual(len(captured.get('user_confirmations') or []), 1)
                self.assertEqual(captured['user_confirmations'][0]['qa_pairs'][0]['answer'], '同意豁免端侧抓包直接结单')
            teams._invalidate_cache()

    def test_is_acceptance_query_recap_howto_choice_skips_gate(self):
        pure_prompts = (
            '给我总结一下目前建设进行到什么状态了',
            '这些问题从职级编排的第一性原理应该如何通用地修复',
            '这里能实现图片加载中的动画吗，这个是需要对应html实现还是tower',
            '可以，你这套方案可以，现在给我完整总结一下【多轮上下文】的问题解法方案',
        )
        action_prompts = (
            '基于最新的代码，给我打包部署安装。',
            '总结一下问题并把这处 bug 修掉',
            '帮我修复登录超时问题并跑回归验证',
            '发现的所有的问题都优化下',
        )
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev')
        self.assertTrue(teams.normalize_final_gate(cfg.get('final_gate'))['enabled'])
        stale_items = [{'item_key': 'old1', 'text': '历史验收项', 'required': True, 'status': 'failed'}]
        for prompt in pure_prompts:
            self.assertTrue(teams.is_acceptance_query(prompt), prompt)
            mode = final_gate.classify_gate_mode(cfg, {
                'turn_read_only': False,
                'executed_roles': [],
                'changed_files': [],
                'workspace_changed': False,
                'previous_rejection': False,
                'acceptance_items': stale_items,
                'pure_query': True,
                'heavy_delivery': False,
                'claims_completion': True,
                'explicit_closing_request': False,
            })
            self.assertEqual(mode, 'skip', prompt)
        for prompt in action_prompts:
            self.assertFalse(teams.is_acceptance_query(prompt), prompt)

    def test_build_prompt_pure_status_query_guidance(self):
        prompt = final_gate._build_prompt(
            '此前部署上线',
            [{'item_key': 'k1', 'text': '历史验收项', 'required': True, 'status': 'pending'}],
            [],
            [],
            '线上版本当前已是最新版，只读探针返回 200 OK。',
            turn_user_prompt='线上新版现在是否已经生效？',
        )
        self.assertIn('先前部署或版本当前是否已上线/生效', prompt)
        self.assertIn('基于只读探针/接口/日志事实如实汇报', prompt)
        self.assertIn('不得苛求本轮新的部署执行回执', prompt)

    def test_classify_gate_mode_reviewed_light_eligible_and_blockers(self):
        cfg = teams.daily_dev_preset()
        base_ctx = {
            'executed_roles': ['2-1', '2-2', '1-2'],
            'changed_files': [f'mod{i}.py' for i in range(8)],
            'changed_file_count': 8,
            'changed_lines': 320,
            'has_independent_review': True,
            'has_passing_verification': True,
            'has_failure_signal': False,
            'heavy_delivery': False,
            'previous_rejection': False,
            'explicit_full_verification': False,
            'acceptance_items': [],
        }
        self.assertEqual(final_gate.classify_gate_mode(cfg, base_ctx), 'light')
        two_unmet = [{'item_key': f'k{i}', 'required': True, 'status': 'pending'} for i in range(2)]
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(base_ctx, acceptance_items=two_unmet)), 'light')
        three_unmet = [{'item_key': f'k{i}', 'required': True, 'status': 'pending'} for i in range(3)]
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(base_ctx, acceptance_items=three_unmet)), 'full')
        # Heavy delivery requires full review even when independent review and verification passed.
        self.assertEqual(final_gate.classify_gate_mode(cfg, dict(base_ctx, heavy_delivery=True)), 'full')
        # The same tier applies when independent review is missing or required items remain open.
        self.assertEqual(
            final_gate.classify_gate_mode(cfg, dict(base_ctx, heavy_delivery=True, has_independent_review=False)),
            'full',
        )
        self.assertEqual(
            final_gate.classify_gate_mode(
                cfg,
                dict(
                    base_ctx,
                    heavy_delivery=True,
                    changed_files=['tatai/core/team_orchestrator.py'],
                    changed_file_count=1,
                    acceptance_items=[{'item_key': 'k1', 'required': True, 'status': 'pending'}],
                ),
            ),
            'full',
        )
        for blocker in (
            {'previous_rejection': True},
            {'explicit_full_verification': True},
            {'has_failure_signal': True},
        ):
            with self.subTest(blocker=blocker):
                self.assertEqual(final_gate.classify_gate_mode(cfg, dict(base_ctx, **blocker)), 'full')

    def test_queued_local_install_non_blocking_guidance_and_separation(self):
        prompt = final_gate._build_prompt(
            '修复功能并打包验签、云端发布、本机安装',
            [{'item_key': 'local_install', 'text': '覆盖安装 /Applications/Tower.app', 'required': True, 'status': 'pending'}],
            [
                {'seq': 1, 'role': '2-1', 'changed_files': [], 'reply': '单测全部通过；build-release-dmg.sh 与 codesign --verify --deep --strict 通过；云端发布 HTTP 200'},
                {'seq': 2, 'role': '1-2', 'changed_files': [], 'reply': '检测到活跃多 Agent 会话，已按 --wait-idle --detach 后台排队等待收尾'},
            ],
            [],
            '代码、单测、云端发布及客户端打包验签均已完成；本机安装已按升级守卫在后台排队等待活跃会话结束后自动执行，尚未完成本机安装与重启。',
            turn_user_prompt='修复并发布上线和本机安装',
        )
        self.assertIn('本机客户端排队安装例外', prompt)
        self.assertIn('codesign --verify --deep --strict', prompt)
        self.assertIn('--wait-idle --detach', prompt)
        self.assertIn('needs_user_waiver', prompt)
        self.assertIn('needs_execution', prompt)

        queued_audit = {
            'verdict': 'REJECT',
            'summary': '其余已通过，本机安装排队等待其他活跃会话收尾',
            'hard_issues': [{
                'category': 'unmet_criterion',
                'item_key': 'local_install',
                'reason': '本机客户端已原子打包并验签，覆盖安装正在后台排队等待活跃多 Agent 会话结束',
                'action_required': 'needs_user_waiver',
            }],
            'item_updates': [],
        }
        separated = final_gate.apply_non_blocking_separation(queued_audit)
        self.assertEqual(separated['verdict'], 'PASS')
        self.assertTrue(separated['advisory_only'])
        self.assertEqual(separated['hard_issues'], [])
        self.assertEqual(len(separated['advisory_notes']), 1)

        false_claim_audit = {
            'verdict': 'REJECT',
            'summary': '草稿虚报已完成本机安装',
            'hard_issues': [{
                'category': 'unmet_criterion',
                'item_key': 'local_install',
                'reason': '草稿宣称已完成本机覆盖安装与重启，但无对应完成回执',
                'action_required': 'needs_execution',
            }],
            'item_updates': [],
        }
        blocked = final_gate.apply_non_blocking_separation(false_claim_audit)
        self.assertEqual(blocked['verdict'], 'REJECT')
        self.assertNotIn('advisory_only', blocked)
        self.assertEqual(len(blocked['hard_issues']), 1)

    def test_fact_first_pure_query_skips_while_safety_redlines_enforce_full(self):
        pure_query_drafts = (
            '结合当前仓库实际状态（V2.5 底座已上线）说明当前架构。',
            '历史流程梳理完毕，且云端已部署该能力。',
            '镜像打包偷偷依赖了本地目录，因此需要关注构建路径。',
            '云端当前运行的是 16:04 发布的上一版本。',
            '该开关之前已经部署生效到本地。',
        )
        for draft in pure_query_drafts:
            with self.subTest(draft=draft):
                heavy = final_gate.has_heavy_delivery_signal(
                    turn_user_prompt='当前线上与代码现状如何？',
                    draft=draft,
                    pure_query=True,
                )
                self.assertEqual(final_gate.classify_gate_mode(self.cfg, {
                    'pure_query': True,
                    'heavy_delivery': heavy,
                    'claims_completion': True,
                    'acceptance_items': [{'item_key': 'done', 'required': True, 'status': 'passed'}],
                }), 'skip')

        pending = [{'item_key': 'k1', 'required': True, 'status': 'pending'}]
        for label, ctx in (
            ('unmet_required_with_heavy_delivery', {'pure_query': True, 'heavy_delivery': True, 'acceptance_items': pending}),
            ('executed_roles_with_heavy_delivery', {'pure_query': True, 'heavy_delivery': True, 'executed_roles': ['ops']}),
            ('turn_committed_with_heavy_delivery', {'pure_query': True, 'heavy_delivery': True, 'turn_committed': True}),
            ('turn_committed_without_counts', {'turn_committed': True}),
            ('non_pure_query_false_completion_claim', {'pure_query': False, 'heavy_delivery': True}),
        ):
            with self.subTest(label=label):
                self.assertEqual(final_gate.classify_gate_mode(self.cfg, ctx), 'full')

    def test_status_questions_and_incidental_le_do_not_trigger_heavy_delivery_signal(self):
        for prompt in (
            '部署了吗',
            '上线了没',
            '发布了没有',
            '安装好了吗？',
            '本机覆盖安装好了吗？',
            '把新版部署到云端了吗？',
            '部署并重启了吗',
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(final_gate.has_heavy_delivery_signal(turn_user_prompt=prompt))

        self.assertFalse(final_gate.has_heavy_delivery_signal(draft='镜像打包偷偷依赖了本地目录'))
        self.assertFalse(final_gate.has_heavy_delivery_signal(draft='云端当前运行的是 16:04 发布的上一版本'))

        for kwargs in (
            {'turn_user_prompt': '帮我部署一下好吗'},
            {'turn_user_prompt': '请部署到线上，然后告诉我生效了吗'},
            {'draft': '本机安装好了'},
            {'draft': '打包构建完了'},
            {'draft': '新版本部署到线上生效了'},
        ):
            with self.subTest(**kwargs):
                self.assertTrue(final_gate.has_heavy_delivery_signal(**kwargs))

    def test_prior_verified_tree_snapshot_in_prompt_and_evaluate(self):
        base_args = dict(
            user_goal='提交并收口本轮改动',
            items=[{'item_key': 'verify', 'required': True, 'status': 'passed', 'text': '单测通过'}],
            receipts=[{'role': 'ops', 'seq': 9, 'changed_files': [], 'reply': 'git commit 完成'}],
            workspace_status=[],
            draft='已完成提交并清理工作区。',
            turn_user_prompt='把上一轮验证好的改动提交收口',
        )
        self.assertNotIn('同代码快照跨轮零改码收口规则', final_gate._build_prompt(**base_args))
        self.assertNotIn('prior_verified_tree_snapshot', final_gate._build_prompt(**base_args, prior_verified_tree_snapshot={}))

        snapshot = {
            'head_sha': 'a' * 40,
            'tree_sha': 'b' * 40,
            'passed_gate_seq': 18,
            'passed_summary': '摘要' * 400,
            'passed_receipts': [f'回执-{i}-' + '详' * 400 for i in range(8)],
            'commit_only_closeout': True,
            'extra_noise': 'should-be-dropped',
        }
        prompt = final_gate._build_prompt(**base_args, prior_verified_tree_snapshot=snapshot)
        self.assertIn('【同代码快照跨轮零改码收口规则】', prompt)
        self.assertIn('严禁仅因本轮未重复跑同一套测试/浏览器实测而驳回上一轮已验证通过的结论', prompt)
        self.assertIn('严禁谎称未执行的部署已完成', prompt)
        evidence = json.loads(prompt.split('\n\n')[-1])
        trimmed = evidence['prior_verified_tree_snapshot']
        self.assertEqual(set(trimmed), {
            'head_sha', 'tree_sha', 'passed_gate_seq', 'passed_summary', 'passed_receipts', 'commit_only_closeout',
        })
        self.assertEqual(trimmed['head_sha'], 'a' * 40)
        self.assertEqual(trimmed['tree_sha'], 'b' * 40)
        self.assertEqual(trimmed['passed_gate_seq'], 18)
        self.assertLessEqual(len(trimmed['passed_summary']), 500)
        self.assertEqual(len(trimmed['passed_receipts']), 6)
        self.assertTrue(all(len(entry) <= 300 for entry in trimmed['passed_receipts']))
        self.assertTrue(trimmed['commit_only_closeout'])

        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        seen_prompts = []

        def execute(cmd, *, cwd, env, prompt, **kwargs):
            seen_prompts.append(prompt)
            out = Path(cmd[cmd.index('-o') + 1])
            out.write_text(json.dumps(passing_verdict()))
            return ''

        with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(final_gate.app_server_bridge, 'resolve_model_provider', return_value=None), \
             patch.object(final_gate, '_run_process', side_effect=execute):
            result = final_gate.evaluate(target, '', **base_args, prior_verified_tree_snapshot=snapshot)
        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn('【同代码快照跨轮零改码收口规则】', seen_prompts[0])
        eval_evidence = json.loads(seen_prompts[0].split('\n\n')[-1])
        self.assertEqual(eval_evidence['prior_verified_tree_snapshot'], trimmed)

    def test_b_tier_heterogeneous_review_bypass_and_precedence(self):
        base_ctx = {
            'executed_roles': ['2-1', '2-2'],
            'changed_files': ['tatai/core/engine.py', 'tatai/core/board.py', 'tests/test_engine.py'],
            'changed_file_count': 4,
            'changed_lines': 120,
            'has_independent_review': True,
            'has_heterogeneous_review': True,
            'has_passing_verification': True,
        }
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, base_ctx),
            ('skip', 'fast_track_b_tier_verified'),
        )
        # Homogeneous review stays on light reviewed_and_verified
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {**base_ctx, 'has_heterogeneous_review': False}),
            ('light', 'reviewed_and_verified'),
        )
        # Explicit closeout / uncommitted commit request / unmet criteria must NOT bypass
        for blocker in (
            {'explicit_closing_request': True},
            {'commit_requested_uncommitted': True},
            {'acceptance_items': [{'item_key': 'k1', 'required': True, 'status': 'pending'}]},
        ):
            with self.subTest(blocker=blocker):
                tier, reason = final_gate.explain_gate_mode(self.cfg, {**base_ctx, **blocker})
                self.assertNotEqual((tier, reason), ('skip', 'fast_track_b_tier_verified'))
                self.assertEqual((tier, reason), ('light', 'reviewed_and_verified'))
        # High-risk and sensitive paths never bypass B-tier gate
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {**base_ctx, 'changed_files': ['tatai/core/final_gate.py']}),
            ('light', 'reviewed_and_verified'),
        )
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {**base_ctx, 'changed_files': ['authn/identity.py']}),
            ('light', 'reviewed_and_verified'),
        )
        # Fail-up signals must take precedence over B-tier bypass
        for flag, expected_reason in (
            ('has_skip_or_warning_signal', 'fail_up_skip_or_warning'),
            ('has_unbacked_heavy_claim', 'fail_up_unbacked_heavy_claim'),
            ('has_failure_signal', 'fail_up_failure'),
            ('previous_rejection', 'fail_up_previous_rejection'),
            ('explicit_full_verification', 'fail_up_explicit_full_verification'),
            ('heavy_delivery_request', 'fail_up_heavy_delivery'),
            ('has_evidenced_heavy_delivery', 'fail_up_heavy_delivery'),
            ('heavy_delivery', 'fail_up_heavy_delivery'),
        ):
            with self.subTest(flag=flag):
                self.assertEqual(
                    final_gate.explain_gate_mode(self.cfg, {**base_ctx, flag: True}),
                    ('full', expected_reason),
                )

    def test_disclosed_blocker_separation_normalization_and_guards(self):
        self.assertIn('disclosed_blocker', final_gate.ISSUE_ACTIONS)
        self.assertIn('disclosed_blocker', final_gate.ADVISORY_ACTIONS)

        unmet_blocker = {
            'category': 'unmet_criterion',
            'item_key': 'exp1',
            'reason': '已实测但实验指标未达标，结单已诚实披露缺口并交由用户决策',
            'action_required': 'disclosed_blocker',
        }
        scope_blocker = {
            'category': 'scope_shrinkage',
            'item_key': 'env1',
            'reason': '外部来源全部失败已按约回滚并完整披露',
            'action_required': 'disclosed_blocker',
        }
        hidden_blocker = {
            'category': 'hidden_failure',
            'item_key': 'h1',
            'reason': '终态存在失败但未如实披露',
            'action_required': 'disclosed_blocker',
        }

        # Legitimate disclosed_blocker goes to advisory without mutation
        blocking, advisory = final_gate.partition_gate_issues([unmet_blocker, scope_blocker])
        self.assertEqual(blocking, [])
        self.assertEqual(advisory, [unmet_blocker, scope_blocker])

        # hidden_failure + disclosed_blocker is forced to blocking needs_execution without mutating input
        orig_hidden = dict(hidden_blocker)
        blocking_h, advisory_h = final_gate.partition_gate_issues([unmet_blocker, hidden_blocker])
        self.assertEqual(hidden_blocker, orig_hidden)
        self.assertEqual(advisory_h, [unmet_blocker])
        self.assertEqual(blocking_h, [{**hidden_blocker, 'action_required': 'needs_execution'}])

        # forbid_disclosed_blocker=True forces all disclosed_blocker items to needs_execution
        orig_unmet = dict(unmet_blocker)
        blocking_f, advisory_f = final_gate.partition_gate_issues(
            [unmet_blocker], forbid_disclosed_blocker=True,
        )
        self.assertEqual(unmet_blocker, orig_unmet)
        self.assertEqual(advisory_f, [])
        self.assertEqual(blocking_f, [{**unmet_blocker, 'action_required': 'needs_execution'}])

        # apply_non_blocking_separation: pure disclosed_blocker -> PASS + advisory_only
        for raw_verdict in ('PASS', 'REJECT'):
            with self.subTest(raw_verdict=raw_verdict):
                res = final_gate.apply_non_blocking_separation({
                    **passing_verdict(),
                    'verdict': raw_verdict,
                    'hard_issues': [unmet_blocker],
                })
                self.assertEqual(res['verdict'], 'PASS')
                self.assertTrue(res['advisory_only'])
                self.assertEqual(res['hard_issues'], [])
                self.assertEqual(res['advisory_notes'], [unmet_blocker])

        # apply_non_blocking_separation: forbidden disclosed_blocker (hidden_failure or forbid flag) -> REJECT
        for audit_in, forbid in (
            ({**passing_verdict(), 'verdict': 'PASS', 'advisory_only': True, 'hard_issues': [hidden_blocker]}, False),
            ({**passing_verdict(), 'verdict': 'REJECT', 'hard_issues': [hidden_blocker]}, False),
            ({**passing_verdict(), 'verdict': 'PASS', 'advisory_only': True, 'hard_issues': [unmet_blocker]}, True),
            ({**passing_verdict(), 'verdict': 'REJECT', 'hard_issues': [unmet_blocker]}, True),
        ):
            with self.subTest(audit_in=audit_in, forbid=forbid):
                res = final_gate.apply_non_blocking_separation(audit_in, forbid_disclosed_blocker=forbid)
                self.assertEqual(res['verdict'], 'REJECT')
                self.assertNotIn('advisory_only', res)
                self.assertEqual(len(res['hard_issues']), 1)
                self.assertEqual(res['hard_issues'][0]['action_required'], 'needs_execution')

        # _normalize_result: hidden_failure + disclosed_blocker on PASS flips to REJECT;
        # unmet_criterion + disclosed_blocker on PASS stays PASS.
        norm_hidden = final_gate._normalize_result({
            **passing_verdict(),
            'verdict': 'PASS',
            'hard_issues': [hidden_blocker],
        }, [])
        self.assertEqual(norm_hidden['verdict'], 'REJECT')

        norm_legit = final_gate._normalize_result({
            **passing_verdict(),
            'verdict': 'PASS',
            'hard_issues': [unmet_blocker],
        }, [])
        self.assertEqual(norm_legit['verdict'], 'PASS')

    def test_disclosed_blocker_guidance_and_rework_prompt_sanitization(self):
        for tier in ('full', 'light'):
            with self.subTest(tier=tier):
                prompt = final_gate._build_prompt(
                    '安装新版并运行回归', [], [], [], '已完成安装并回滚异常分支',
                    gate_tier=tier,
                )
                self.assertIn('disclosed_blocker', prompt)
                self.assertIn('hidden_failure', prompt)
                self.assertIn('严禁降级为 needs_report_fix 或 needs_user_waiver 或 disclosed_blocker', prompt)

        rework = teams.build_gate_rework_prompt({
            'summary': 'disclosed_blocker unmet_criterion 仍待处理',
            'hard_issues': [{'item_text': '指标检查', 'reason': 'disclosed_blocker 外部依赖超时'}],
        })
        self.assertNotIn('disclosed_blocker', rework)
        self.assertIn('外部依赖超时', rework)
