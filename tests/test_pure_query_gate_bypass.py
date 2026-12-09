"""Tests for zero-side-effect pure-query / status-recap / design-review final-gate bypass."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import final_gate, final_gate_evidence, teams


PRODUCTION_MISFIRE_CASES = (
    (
        'case1_quoted_status_and_trailing_question',
        '在 22:35–22:36 之间，云端静态壳完成了新一轮同步（产物时间 22:34:34），旧资源已下线并切换至新版。 这个是你上线的吗',
        '不是我上线的，这是另一条会话同步完成并上线生效的。',
        False,
    ),
    (
        'case2_recap_inventory_without_question_mark',
        '现在给我总结下，鸿蒙的逆向分析都落地了哪些工作，还有哪些工作没有落地',
        '目前静态解析已经落地完成，动态脱壳与跨版本 Diff 还没有落地。',
        True,
    ),
    (
        'case3_multi_question_feasibility_followup',
        '整体样式我没问题了，不过我有2个问题： 1. 我试了下，复制报告链接按钮，现在是能复制上报告链接的，咋和你说的结论不一样 2. 能不能实现直接以登录人的身份，把卡片一键发送到指定飞书单聊 或群聊',
        '1. 剪贴板写入分支已生效；2. 可以以当前登录人身份直接发送卡片到指定单聊或群聊。',
        False,
    ),
    (
        'case4_pure_ui_design_review',
        '这种集成与发布类型的会话，希望可以被单独放到一个区域里，不要放到会话列表里干扰正常的会话列表，但是也要让用户能有地方看到，你设计个ui给我review',
        '以下提供集成与发布会话独立分区的设计草图与交互布局供你 review（暂未改代码或发布）。',
        True,
    ),
    (
        'case5_architecture_discussion_no_command',
        '真机这里预期后面都要使用dora云真机，没法固定，听起来AGC API 的方案可以，一百台也足够用了，我们的分析不会同时需要100台设备 我提供一个一键同步上传脚本（或工作台上传入口）把镜像推到生产机，后面的解包、版本索引、跨版本 Diff',
        '收到，按这套架构分工：你提供一键同步上传脚本把镜像推到生产机，后续解包、索引与 Diff 按云真机池调度即可。',
        True,
    ),
)


class PureQueryGateBypassTests(unittest.TestCase):
    def setUp(self):
        self.cfg = teams.tiered_dev_preset()

    def test_production_misfire_prompts_classify_and_skip_gate(self):
        for label, prompt, draft, expect_planning in PRODUCTION_MISFIRE_CASES:
            with self.subTest(label=label):
                self.assertTrue(teams.is_acceptance_query(prompt), prompt)
                if expect_planning:
                    self.assertTrue(teams.is_planning_or_discussion_prompt(prompt), prompt)
                self.assertEqual(teams.extract_user_acceptance_items(prompt), [], prompt)

                pure_query = teams.is_acceptance_query(prompt)
                discussion_or_planning = pure_query or teams.is_planning_or_discussion_prompt(prompt)
                self.assertFalse(
                    final_gate.has_heavy_delivery_request(
                        turn_user_prompt=prompt,
                        pure_query=discussion_or_planning,
                    ),
                    prompt,
                )

                claims = final_gate_evidence.detect_heavy_ops(draft)
                turn_ctx = {
                    'turn_read_only': False,
                    'executed_roles': [],
                    'changed_files': [],
                    'workspace_changed': False,
                    'turn_committed': False,
                    'previous_rejection': False,
                    'explicit_full_verification': False,
                    'acceptance_items': [],
                    'pure_query': pure_query,
                    'discussion_or_planning': discussion_or_planning,
                    'heavy_delivery_request': False,
                    'has_evidenced_heavy_delivery': False,
                    'heavy_delivery': final_gate.has_heavy_delivery_signal(
                        turn_user_prompt=prompt,
                        draft=draft,
                        pure_query=pure_query,
                    ),
                    'has_unbacked_heavy_claim': bool(claims),
                    'prior_tree_verified': True,
                }
                mode, reason = final_gate.explain_gate_mode(self.cfg, turn_ctx)
                self.assertEqual(mode, 'skip', (label, mode, reason, claims))
                self.assertEqual(reason, 'pure_query')

    def test_case1_draft_third_party_attribution_has_no_unbacked_claim_and_skips(self):
        prompt = '云端同步是你上线的吗？'
        draft = '不是我上线的，这是另一条会话同步完成的。'
        self.assertTrue(teams.is_acceptance_query(prompt))
        claims = final_gate_evidence.detect_heavy_ops(draft)
        self.assertEqual(claims, [])
        turn_ctx = {
            'executed_roles': [],
            'changed_files': [],
            'workspace_changed': False,
            'turn_committed': False,
            'acceptance_items': [],
            'pure_query': True,
            'discussion_or_planning': True,
            'heavy_delivery_request': False,
            'has_evidenced_heavy_delivery': False,
            'has_unbacked_heavy_claim': bool(claims),
            'heavy_delivery': True,
        }
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, turn_ctx), ('skip', 'pure_query'))

    def test_imperative_delivery_commands_remain_blocked_and_fail_up(self):
        imperative_prompts = (
            '帮我修复这个bug',
            '部署上线',
            '打包安装',
            '给我出一版预览html',
            '落地这个方案',
            '把代码commit并推送',
            '开始实施',
            '继续推进',
            '认可',
            '确认',
            '发布',
            '修复bug',
            '我觉得可以，按这个来',
            '听起来方案可以，开始做吧',
        )
        for prompt in imperative_prompts:
            with self.subTest(prompt=prompt):
                self.assertFalse(teams.is_acceptance_query(prompt), prompt)
                self.assertFalse(teams.is_planning_or_discussion_prompt(prompt), prompt)

        # A lying agent claiming deployment without doing anything on a real delivery request MUST fail up.
        lying_draft = '我已经帮你部署上线完成，服务已生效。'
        claims = final_gate_evidence.detect_heavy_ops(lying_draft)
        self.assertTrue(claims)
        for heavy_req in (True, False):
            with self.subTest(heavy_delivery_request=heavy_req):
                ctx = {
                    'executed_roles': [],
                    'changed_files': [],
                    'workspace_changed': False,
                    'turn_committed': False,
                    'acceptance_items': [],
                    'pure_query': False,
                    'discussion_or_planning': False,
                    'heavy_delivery_request': heavy_req,
                    'has_evidenced_heavy_delivery': False,
                    'has_unbacked_heavy_claim': True,
                    'heavy_delivery': True,
                }
                self.assertEqual(
                    final_gate.explain_gate_mode(self.cfg, ctx),
                    ('full', 'fail_up_unbacked_heavy_claim'),
                )

    def test_unmet_required_or_activity_still_runs_gate_even_with_pure_query(self):
        pending_items = [{'item_key': 'k1', 'required': True, 'status': 'pending'}]
        base_ctx = {
            'pure_query': True,
            'discussion_or_planning': True,
            'heavy_delivery_request': False,
            'has_evidenced_heavy_delivery': False,
            'has_unbacked_heavy_claim': True,
            'heavy_delivery': True,
        }
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {**base_ctx, 'acceptance_items': pending_items}),
            ('full', 'fail_up_unbacked_heavy_claim'),
        )
        for activity in (
            {'executed_roles': ['ops']},
            {'changed_files': ['tatai/core/teams.py']},
            {'workspace_changed': True},
            {'turn_committed': True},
            {'has_evidenced_heavy_delivery': True},
        ):
            with self.subTest(activity=activity):
                mode, reason = final_gate.explain_gate_mode(self.cfg, {**base_ctx, 'acceptance_items': [], **activity})
                self.assertEqual(mode, 'full', (activity, mode, reason))


if __name__ == '__main__':
    unittest.main()
