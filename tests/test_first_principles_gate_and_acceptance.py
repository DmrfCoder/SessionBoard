"""Unit tests for first-principles gate separation, planning/acceptance lifecycle, and receipt metadata."""
from pathlib import Path
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import final_gate, final_gate_evidence, teams


class FirstPrinciplesGateAndAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = teams.tiered_dev_preset()

    def test_external_blocker_advisory_never_downgrades_an_execution_failure(self):
        advisory = {'category': 'unmet_criterion', 'item_key': 'device', 'reason': '签名指纹不匹配',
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
                    'verdict': 'REJECT', 'hard_issues': [advisory, execution],
                    'advisory_notes': [advisory],
                })
                self.assertEqual(result['verdict'], 'REJECT')
                self.assertEqual(result['hard_issues'], [advisory, execution])
                self.assertEqual(result['advisory_notes'], [advisory])
                self.assertFalse(result['advisory_only'])

    def test_output_schema_accepts_pass_with_advisory(self):
        issue = {'category': 'unmet_criterion', 'item_key': 'device',
                 'reason': '需用户提供正式签名包', 'action_required': 'needs_user_waiver'}
        verdict = {'verdict': 'PASS', 'summary': '已说明验收限制', 'hard_issues': [], 'advisory_notes': [issue]}
        self.assertEqual(final_gate._normalize_result(verdict), dict(verdict, advisory_only=True))
        with self.assertRaises(ValueError):
            final_gate._normalize_result(dict(verdict, item_updates=[]))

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
                mode = final_gate.classify_gate_mode(self.cfg, {
                    'turn_user_prompt': prompt,
                    'pure_query': True,
                    'discussion_or_planning': True,
                    'executed_roles': ['1-2'],
                })
                self.assertEqual(mode, 'skip', prompt)

    def test_discussion_skips_only_without_changes_or_execution_mandate(self):
        context = {
            'discussion_or_planning': True,
            'prior_tree_verified': True,
            'has_delivery_activity': True,
            'executed_roles': ['1-2'],
        }
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, context), ('skip', 'discussion_or_planning'))
        for update in (
            {'changed_files': ['app.py']},
            {'has_task_imperative': True},
            {'explicit_closing_request': True},
            {'turn_user_prompt': '请修复并部署'},
        ):
            with self.subTest(update=update):
                self.assertEqual(
                    final_gate.explain_gate_mode(self.cfg, {**context, **update}),
                    ('light', 'delivery_review'),
                )
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {'has_delivery_activity': True}),
            ('light', 'delivery_review'),
        )

    def test_real_delivery_and_execution_requests_remain_strict(self):
        for prompt in (
            '请修复并部署',
            '把1到4大都落地并部署',
            '必须补齐单测并运行',
            '修复登录超时问题，确保单测通过',
            '必须完成全链路开发并验证',
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(teams.is_planning_or_discussion_prompt(prompt), prompt)
                self.assertFalse(teams.is_acceptance_query(prompt), prompt)
                self.assertEqual(teams.extract_user_acceptance_items(prompt), [])
                self.assertEqual(
                    final_gate.explain_gate_mode(self.cfg, {'turn_user_prompt': prompt}),
                    ('light', 'delivery_review'),
                )

    def test_bounded_steps_and_prompt_preserve_execution_metadata(self):
        enriched = {
            'role': '2-1',
            'seq': 12,
            'changed_files': ['app.py'],
            'reply': '定向单测通过',
            'host': 'claude',
            'model': 'opus',
            'effort': 'high',
            'effective_level': '2-1',
            'action_mode': 'code',
            'harness': 'cli',
            'step_status': 'ok',
            'tree_sha': 'tree-v2',
            'phase': 'pre_deploy_same_tree',
        }
        minimal = {'role': '1-2', 'seq': 11, 'changed_files': [], 'reply': '只读调研完成',
                   'host': '', 'model': '', 'effort': None}
        steps, unresolved = final_gate_evidence.summarize_objective_steps([minimal, enriched])
        bounded = final_gate._bounded_steps(steps, unresolved)
        self.assertEqual(bounded, [{'role': '1-2', 'seq': 11, 'reply': '只读调研完成'}, enriched])

        guidance, raw_evidence = final_gate._build_prompt(
            '使用 Claude Opus 执行重构', [], [minimal, enriched], [' M app.py'], '重构完成并已自检。',
            turn_user_prompt='请按指定模型完成实现',
        ).split('\n\n', 1)
        self.assertIn('客观事实与之矛盾时返回 REJECT', guidance)
        self.assertIn('事实记录不足时仅在提醒中说明无法确认', guidance)
        evidence = json.loads(raw_evidence)
        self.assertEqual(set(evidence), {'user_request', 'final_reply', 'objective_facts'})
        self.assertEqual(evidence['user_request']['turn_message'], '请按指定模型完成实现')
        self.assertEqual(evidence['user_request']['original_goal'], '使用 Claude Opus 执行重构')
        self.assertEqual(evidence['final_reply'], '重构完成并已自检。')
        self.assertEqual(evidence['objective_facts']['workspace_status'], [' M app.py'])
        self.assertEqual(evidence['objective_facts']['steps'], bounded)

    def test_bounded_steps_preserve_failure_and_waiting_excerpts_under_budget(self):
        long_reply = '起始' + 'x' * 1500 + '终态'
        receipts = [
            {'seq': 1, 'role': 'qa', 'step_status': 'failed', 'reply': long_reply},
            {'seq': 2, 'role': 'ops', 'step_status': 'waiting', 'reply': long_reply},
            *({'seq': seq, 'role': 'coder', 'step_status': 'ok', 'reply': long_reply} for seq in range(3, 20)),
        ]
        steps, unresolved = final_gate_evidence.summarize_objective_steps(receipts)
        waiting = final_gate_evidence.unresolved_waiting_steps(steps)
        bounded = final_gate._bounded_steps(steps, set(unresolved) | set(waiting))
        self.assertEqual([row['seq'] for row in bounded[:2]], [1, 2])
        self.assertEqual(bounded[-1]['seq'], 19)
        self.assertLess(len(bounded), len(steps))
        self.assertLessEqual(len(json.dumps(bounded, ensure_ascii=False)), 8000)
        for row in bounded:
            with self.subTest(seq=row['seq']):
                self.assertEqual(len(row['reply']), 1200 if row['seq'] in (1, 2) else 700)
                self.assertTrue(row['reply'].startswith('起始'))
                self.assertTrue(row['reply'].endswith('终态'))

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
