"""Unit tests for first-principles gate separation, planning/acceptance lifecycle, and receipt metadata."""
from pathlib import Path
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import final_gate, team_orchestrator, teams


class FirstPrinciplesGateAndAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = teams.tiered_dev_preset()

    def test_external_blocker_advisory_never_downgrades_an_execution_failure(self):
        waiver = {'category': 'unmet_criterion', 'item_key': 'device', 'reason': '签名指纹不匹配',
                  'action_required': 'needs_user_waiver'}
        for category, reason in (
            ('unmet_criterion', '宣称实测完成但无执行回执'),
            ('hidden_failure', '隐瞒原始回执中的终态失败'),
            ('unmet_criterion', '结单声称存在外部前置但无任何原始核查或尝试'),
            ('scope_shrinkage', '其余仍可在当前环境完成的必测项没有执行'),
        ):
            with self.subTest(reason=reason):
                execution = {'category': category, 'item_key': 'device', 'reason': reason,
                             'action_required': 'needs_execution'}
                result = final_gate.apply_non_blocking_separation({
                    'verdict': 'REJECT', 'hard_issues': [waiver, execution],
                })
                self.assertEqual(result['verdict'], 'REJECT')
                self.assertEqual(result['hard_issues'], [execution])
                self.assertEqual(result['advisory_notes'], [waiver])
                self.assertNotIn('advisory_only', result)

    def test_waiver_guidance_respects_budget_and_uses_the_effective_host(self):
        issue = {'reason': '需用户提供正式签名包', 'action_required': 'needs_user_waiver'}
        audit = {'gate_verdict': 'PASS', 'advisory_only': True, 'advisory_notes': [issue]}
        result = {'actual_harness': 'app', 'reply_meta': {'is_coordinator': True}, 'clean_reply': ''}
        self.assertTrue(team_orchestrator._should_bounce_for_user_waiver_question(
            audit, result, [], has_budget=True, workflow_prompt='',
        ))
        self.assertFalse(team_orchestrator._should_bounce_for_user_waiver_question(
            audit, result, [], has_budget=False, workflow_prompt='',
        ))
        self.assertFalse(team_orchestrator._should_bounce_for_user_waiver_question(
            dict(audit, active_rule_packs=['queued_local_install']), result, [], has_budget=True, workflow_prompt='',
        ))
        for host, tool in (('antigravity', 'ask_question'), ('claude', 'AskUserQuestion'),
                           ('codex', 'request_user_input'), ('trae', 'request_user_input')):
            with self.subTest(host=host):
                rework = team_orchestrator._gate_rework_instruction({'hard_issues': [issue]}, {'host': host})
                self.assertIn(f'通过 {tool} 解释原因', rework)

    def test_production_false_gate_planning_and_confirmation_prompts(self):
        prompts = (
            (
                '20c0794f',
                'dora有鸿蒙云真机，可以用在逆向系统里，我希望的是静态分析要有，动态验证用dora云真机，这一点是ios没有的，结合我这个输入，再给我梳理下完整可做的效果、落地节奏',
            ),
            ('61a08913', '1. 可以 2. … 不过做这个功能是否会让方案变复杂'),
            ('73ec638d', '可以这么理解吧'),
            ('confirm_variant_1', '这么理解对吧'),
            ('confirm_variant_2', '是这样吧'),
            ('confirm_variant_3', '没理解错吧？'),
        )
        for label, prompt in prompts:
            with self.subTest(label=label):
                self.assertTrue(teams.is_planning_or_discussion_prompt(prompt), prompt)
                self.assertTrue(teams.is_acceptance_query(prompt), prompt)
                self.assertEqual(teams.extract_user_acceptance_items(prompt), [], prompt)
                self.assertFalse(final_gate.has_heavy_delivery_request(turn_user_prompt=prompt), prompt)
                # Even if draft prose contains historical heavy-delivery words, zero-activity discussion/planning skips.
                heavy_signal = final_gate.has_heavy_delivery_signal(
                    turn_user_prompt=prompt,
                    draft='背景基线：新版本部署到线上生效了。以下只针对你提到的方向做梳理讨论：',
                    pure_query=False,
                )
                self.assertTrue(heavy_signal)
                mode = final_gate.classify_gate_mode(self.cfg, {
                    'executed_roles': [],
                    'changed_files': [],
                    'workspace_changed': False,
                    'turn_committed': False,
                    'previous_rejection': False,
                    'pure_query': False,
                    'discussion_or_planning': True,
                    'heavy_delivery_request': False,
                    'heavy_delivery': heavy_signal,
                    'claims_completion': True,
                    'acceptance_items': [],
                })
                self.assertEqual(mode, 'skip', prompt)

    def test_discussion_bypasses_historical_wording_and_routes_binary_modes(self):
        context = {
            'discussion_or_planning': True,
            'heavy_delivery_request': False,
            'heavy_delivery': True,
            'prior_tree_verified': True,
        }
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, context), ('skip', 'discussion_or_planning'))
        for signal in (
            'has_evidenced_heavy_delivery',
            'has_unbacked_heavy_claim',
            'has_skip_or_warning_signal',
            'has_failure_signal',
            'has_delivery_activity',
        ):
            with self.subTest(signal=signal):
                self.assertEqual(
                    final_gate.explain_gate_mode(self.cfg, {**context, signal: True}),
                    ('skip', 'discussion_or_planning'),
                )
        for signal in ('heavy_delivery_request', 'has_task_imperative', 'explicit_closing_request'):
            with self.subTest(signal=signal):
                self.assertEqual(
                    final_gate.explain_gate_mode(self.cfg, {**context, signal: True}),
                    ('light', 'task_delivery'),
                )
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {'has_delivery_activity': True}),
            ('light', 'task_delivery'),
        )

    def test_real_delivery_and_execution_requests_remain_strict(self):
        execution_prompts = (
            '请修复并部署',
            '把1到4大都落地并部署',
            '必须补齐单测并运行',
            '修复登录超时问题，确保单测通过',
            '必须完成全链路开发并验证',
        )
        for prompt in execution_prompts:
            with self.subTest(prompt=prompt):
                self.assertFalse(teams.is_planning_or_discussion_prompt(prompt), prompt)
                self.assertFalse(teams.is_acceptance_query(prompt), prompt)

        for prompt in execution_prompts:
            self.assertEqual(teams.extract_user_acceptance_items(prompt), [])

        # Heavy delivery request helper & binary light gate routing for actionable delivery requests
        self.assertTrue(final_gate.has_heavy_delivery_request(turn_user_prompt='请修复并部署'))
        self.assertTrue(final_gate.has_heavy_delivery_request(turn_user_prompt='把1到4大都落地并部署'))
        self.assertFalse(final_gate.has_heavy_delivery_request(turn_user_prompt='请修复并部署', pure_query=True))
        self.assertTrue(final_gate.has_heavy_delivery_request(
            turn_user_prompt='确认',
            user_goal='本轮用户指令为继续执行，请延续此前的核心目标与验收要求：把1到4大都落地并部署',
        ))
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {
                'executed_roles': [],
                'changed_files': [],
                'workspace_changed': False,
                'turn_committed': False,
                'previous_rejection': False,
                'pure_query': False,
                'heavy_delivery_request': True,
                'heavy_delivery': True,
                'acceptance_items': [],
            }),
            ('light', 'task_delivery'),
        )

    def test_bounded_receipts_milestones_and_prompt_preserve_metadata_cleanly(self):
        long_model = 'gemini-4-neon-' + ('x' * 80)
        enriched = {
            'role': '2-1',
            'seq': 12,
            'changed_files': ['tatai/core/teams.py'],
            'reply': '定向单测 42 passed',
            'host': 'claude',
            'model': long_model,
            'effort': 'high',
            'effective_level': '2-1',
            'action_mode': 'write',
            'harness': 'cli',
        }
        minimal = {
            'role': '1-2',
            'seq': 11,
            'changed_files': [],
            'reply': '只读调研完成',
            'host': '',
            'model': '   ',
            'effort': None,
        }
        bounded = final_gate._bounded_receipts([minimal, enriched])
        self.assertEqual(len(bounded), 2)
        self.assertEqual(bounded[0], {
            'role': '1-2',
            'seq': 11,
            'reply': '只读调研完成',
            'changed_files': [],
        })
        self.assertEqual(bounded[1]['host'], 'claude')
        self.assertEqual(bounded[1]['effort'], 'high')
        self.assertEqual(bounded[1]['effective_level'], '2-1')
        self.assertEqual(bounded[1]['action_mode'], 'write')
        self.assertEqual(bounded[1]['harness'], 'cli')
        self.assertLessEqual(len(bounded[1]['model']), 64)
        self.assertTrue(bounded[1]['model'].startswith('gemini-4-neon-'))

        milestones = final_gate._distill_early_receipt_milestones([
            {
                'seq': 1,
                'role': '2-1',
                'reply': '运行定向单测 passed exit 0',
                'changed_files': ['tatai/core/final_gate.py'],
                'model': long_model,
            },
            {
                'seq': 2,
                'role': '1-2',
                'reply': '部署完成 HTTP 200',
                'changed_files': [],
                'model': '   ',
            },
        ])
        self.assertEqual(len(milestones), 2)
        self.assertIn('model', milestones[0])
        self.assertLessEqual(len(milestones[0]['model']), 40)
        self.assertNotIn('model', milestones[1])

        prompt_meta = {}
        prompt = final_gate._build_prompt(
            '使用 Claude Opus 执行重构',
            [{'item_key': 'k1', 'text': '必须重构'}],
            [enriched],
            [' M tatai/core/teams.py'],
            '重构完成并已自检。',
            turn_user_prompt='请按指定模型完成实现',
            gate_tier='light',
            prompt_meta=prompt_meta,
        )
        guidance, raw_evidence = prompt.split('\n\n', 1)
        self.assertIn('输入输出对齐核对门禁', guidance)
        self.assertIn('严禁核查或质疑 `model_final_reply` 中的完成声明是否真在工具日志或工作区发生', guidance)
        evidence = json.loads(raw_evidence)
        self.assertEqual(evidence, {
            'current_turn_user_request': '请按指定模型完成实现',
            'user_goal': '使用 Claude Opus 执行重构',
            'model_final_reply': '重构完成并已自检。',
            'active_goal_ledger': {
                'north_stars': [{'item_key': 'k1', 'text': '必须重构', 'status': None, 'requires_human': None}],
                'constraints': [],
            },
        })
        self.assertEqual(prompt_meta['active_rule_packs'], [])
        self.assertGreater(prompt_meta['ledger_chars'], 0)

    def test_pending_goals_survive_turn_boundaries(self):
        items = [
            {'item_key': 'old_pre_1', 'origin_turn_seq': 100, 'created_at': 100.0, 'required': True, 'status': 'pending'},
            {'item_key': 'old_boundary', 'origin_turn_seq': 150, 'created_at': 150.0, 'required': True, 'status': 'failed'},
            {'item_key': 'active_goal_item', 'origin_turn_seq': 200, 'created_at': 200.0, 'required': True, 'status': 'pending'},
            {'item_key': 'current_turn_item', 'origin_turn_seq': 220, 'created_at': 220.0, 'required': True, 'status': 'pending'},
        ]
        # A later turn and an earlier stage pass leave the same topic's goals intact.
        filtered = teams.filter_active_turn_acceptance_items(
            items,
            turn_start_seq=220,
            turn_started_at=210.0,
            substantive_new_goal=False,
            last_closed_seq=150,
            last_closed_at=150.0,
            goal_origin_seq=200,
            prior_goal_closed_seq=150,
        )
        self.assertEqual([it['item_key'] for it in filtered], ['old_pre_1', 'old_boundary', 'active_goal_item', 'current_turn_item'])

        # Legacy turn-boundary arguments do not remove active goals.
        unfiltered = teams.filter_active_turn_acceptance_items(
            items,
            turn_start_seq=220,
            turn_started_at=210.0,
            substantive_new_goal=False,
            last_closed_seq=150,
            last_closed_at=150.0,
        )
        self.assertEqual(len(unfiltered), 4)

    def test_architect_coordination_policy_includes_milestone_and_review_scope_guard(self):
        policy = teams._architect_coordination_policy('2-2', '1-2', '2-1')
        self.assertIn('Milestone 1', policy)
        self.assertIn('8 个改动文件', policy)


if __name__ == '__main__':
    unittest.main()
