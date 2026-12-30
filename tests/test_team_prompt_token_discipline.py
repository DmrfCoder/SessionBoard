"""Focused tests for prompt-discipline rules (quiet ops, log-to-file QA/ops, targeted code verify)."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import teams


class TeamPromptTokenDisciplineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        patcher = patch.object(paths, 'DATA_DIR', self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        teams._invalidate_cache()
        self.tiered = teams.tiered_dev_preset()
        self.by_id = {role['id']: role for role in self.tiered['roles']}
        self.sid = 'p-token-discipline-001'
        teams.enable_team_session(self.sid, self.tiered, data_dir=self.data)

    def test_ops_worker_gets_quiet_output_and_blocking_wait_rule_only_for_non_coordinator_ops(self):
        p_ops, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.tiered, self.by_id['1-2'], '执行定向回归并汇报结果',
            action_mode='ops', is_coordinator=False, data_dir=self.data,
        )
        self.assertIn(teams._OPS_COMPACT_OUTPUT_RULE, p_ops)
        self.assertIn(teams._LOG_TO_FILE_BATCH_RULE, p_ops)
        self.assertIn('静默/摘要参数', p_ops)
        self.assertIn('单次阻塞等待至结束', p_ops)
        self.assertNotIn(teams._CODE_TARGETED_VERIFY_RULE, p_ops)

        p_review, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.tiered, self.by_id['2-2'], '审查本轮差异',
            action_mode='review', is_coordinator=False, data_dir=self.data,
        )
        self.assertNotIn(teams._OPS_COMPACT_OUTPUT_RULE, p_review)
        self.assertNotIn(teams._LOG_TO_FILE_BATCH_RULE, p_review)
        self.assertNotIn(teams._CODE_TARGETED_VERIFY_RULE, p_review)

        p_coord_ops, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.tiered, self.by_id['3-1'], '统筹验证',
            action_mode='ops', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertNotIn(teams._OPS_COMPACT_OUTPUT_RULE, p_coord_ops)
        self.assertNotIn(teams._LOG_TO_FILE_BATCH_RULE, p_coord_ops)

    def test_qa_role_receives_log_to_file_and_batching_rule_without_duplication(self):
        qa_role = self.by_id['qa']
        p_qa_default, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.tiered, qa_role, '真机功能测试并抓 logcat 排查',
            is_coordinator=False, data_dir=self.data,
        )
        self.assertEqual(p_qa_default.count(teams._LOG_TO_FILE_BATCH_RULE), 1)
        self.assertIn('`logcat`', p_qa_default)
        self.assertIn('写入临时文件', p_qa_default)
        self.assertIn('分批执行', p_qa_default)
        self.assertNotIn(teams._OPS_COMPACT_OUTPUT_RULE, p_qa_default)

        qa_slot = dict(qa_role, id='qa#batch1:0')
        p_qa_ops, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.tiered, qa_slot, '真机跑批与日志取证',
            action_mode='ops', is_coordinator=False, data_dir=self.data,
        )
        self.assertEqual(p_qa_ops.count(teams._LOG_TO_FILE_BATCH_RULE), 1)
        self.assertEqual(p_qa_ops.count(teams._OPS_COMPACT_OUTPUT_RULE), 1)

    def test_code_worker_gets_targeted_verify_rule_unless_full_verify_requested(self):
        coder = self.by_id['2-1']
        for vmode in (None, 'targeted', 'fast', 'light', 'none'):
            with self.subTest(verify_mode=vmode):
                p_code, _ = teams.build_worker_prompt_with_delta(
                    self.sid, self.tiered, coder, '实现模块变更',
                    action_mode='code', verify_mode=vmode, is_coordinator=False, data_dir=self.data,
                )
                self.assertIn(teams._CODE_TARGETED_VERIFY_RULE, p_code)
                self.assertNotIn(teams._OPS_COMPACT_OUTPUT_RULE, p_code)
                self.assertNotIn(teams._LOG_TO_FILE_BATCH_RULE, p_code)

        for full_mode in ('full', 'heavy'):
            with self.subTest(verify_mode=full_mode):
                p_full, _ = teams.build_worker_prompt_with_delta(
                    self.sid, self.tiered, coder, '执行全量验证收口',
                    action_mode='code', verify_mode=full_mode, is_coordinator=False, data_dir=self.data,
                )
                self.assertNotIn(teams._CODE_TARGETED_VERIFY_RULE, p_full)
                self.assertIn('本单验证档位【全量回归 L2】', p_full)

        p_coord_code, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.tiered, self.by_id['3-1'], '统筹编码',
            action_mode='code', verify_mode='targeted', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertNotIn(teams._CODE_TARGETED_VERIFY_RULE, p_coord_code)

    def test_coordinator_prompts_stay_compact_and_mention_auto_chain(self):
        p_22, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.tiered, self.by_id['2-2'], '修复线上问题',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        p_31, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.tiered, self.by_id['3-1'], '复杂架构重构',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertEqual(p_22.count(teams._COORDINATOR_USER_REPLY_RULE), 1)
        self.assertEqual(p_31.count(teams._COORDINATOR_USER_REPLY_RULE), 1)
        self.assertLessEqual(len(p_22), 3600)
        self.assertLessEqual(len(p_31), 3500)
        self.assertIn('后台异构 diff 审查', p_22)
        self.assertIn('后台异构 diff 审查', p_31)
        self.assertNotIn(teams._ARCHITECT_PROPOSAL_STEPS, p_22)
        self.assertIn(teams._ARCHITECT_PROPOSAL_STEPS, p_31)
        self.assertLess(p_31.index('主控拆解与委派协议'), p_31.index('架构总控协议'))
        self.assertLess(p_31.index('架构总控协议'), p_31.index('后台等待协议'))

    def test_proposal_self_check_is_short_and_architect_only_in_compact_rules(self):
        self.assertLessEqual(len(teams._COMPACT_PROPOSAL_SELF_CHECK_RULE), 95)
        self.assertEqual(teams.COMPACT_PROMPT_RULES_VERSION, '8')
        for role_id, coordinator, frontline in (('3-1', True, False), ('2-2', True, True),
                                                ('2-1', False, False)):
            with self.subTest(role=role_id):
                rules = teams.compact_static_rules_for_role(
                    self.by_id[role_id], rules_injected=True, is_coordinator=coordinator,
                    is_first_line=frontline,
                )
                self.assertEqual(teams._COMPACT_PROPOSAL_SELF_CHECK_RULE in rules, role_id == '3-1')
                self.assertLessEqual(sum(map(len, rules)), teams.OUTER_COMPACT_RULES_CHAR_BUDGET)
        self.assertNotIn('①', teams._ARCHITECT_PROPOSAL_STEPS)
        self.assertIn('踢出当期方案与收益预期', teams._ARCHITECT_PROPOSAL_STEPS)
        self.assertIn('<tower-no-proposal/>', teams._ARCHITECT_PROPOSAL_STEPS)
        self.assertNotIn('方案推导自检：', teams._ARCHITECT_NO_PROPOSAL_TAG_HINT)

    def test_internal_workers_keep_evidence_without_user_reply_rule(self):
        for role_id, action_mode in (('1-2', 'research'), ('2-1', 'code'), ('2-2', 'review')):
            with self.subTest(role_id=role_id, action_mode=action_mode):
                prompt, _ = teams.build_worker_prompt_with_delta(
                    self.sid, self.tiered, self.by_id[role_id], '执行内部工单',
                    action_mode=action_mode, is_coordinator=False, data_dir=self.data,
                )
                self.assertNotIn(teams._COORDINATOR_USER_REPLY_RULE, prompt)
                self.assertNotIn('对外回复纪律', prompt)
                self.assertIn('证据坐标（路径/行号/时间戳/ID）', prompt)

    def test_patch_escalation_only_appears_for_frontline_with_escalation_available(self):
        role = self.by_id['2-2']
        cases = (
            (True, True, True, None, True),
            (True, False, True, None, False),
            (True, True, False, None, False),
            (False, True, True, 'research', False),
            (False, True, True, 'review', False),
        )
        rule = f'凡需靠{teams.ARCHITECT_PATCH_SMELLS}掩盖根因，即便仅改 1–2 文件也须升 @3-1。'
        for coordinator, escalate, delegate, mode, expected in cases:
            with self.subTest(coordinator=coordinator, escalate=escalate, delegate=delegate, mode=mode):
                prompt, _ = teams.build_worker_prompt_with_delta(
                    self.sid, self.tiered, role, '处理当前工单', is_coordinator=coordinator,
                    allow_escalation=escalate, allow_delegation=delegate, action_mode=mode, data_dir=self.data,
                )
                self.assertEqual('一线首接协议' in prompt, coordinator)
                self.assertEqual(teams.ARCHITECT_PATCH_SMELLS in prompt, expected)
                if expected:
                    protocol = prompt.split('一线首接协议：', 1)[1].split('\n\n', 1)[0]
                    self.assertIn(rule, protocol)

    def test_architect_protocol_only_targets_the_configured_coordinator(self):
        for role_id in ('2-2', '2-1', '1-2'):
            role = self.by_id[role_id]
            self.assertFalse(teams.is_architect_coordinator(self.tiered, role, is_coordinator=True))
            prompt, _ = teams.build_worker_prompt_with_delta(
                self.sid, self.tiered, role, '普通任务', allow_delegation=True,
                is_coordinator=role_id == '2-2', data_dir=self.data,
            )
            self.assertNotIn(teams.ARCHITECT_ANTI_PATCH_REDLINES, prompt)
        daily = teams.daily_dev_preset()
        lead = next(role for role in daily['roles'] if role['id'] == teams.coordinator_role_id(daily))
        self.assertFalse(teams.is_architect_coordinator(daily, lead, is_coordinator=True))
        daily_prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, daily, lead, '日常研发任务', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertNotIn(teams._ARCHITECT_PROPOSAL_STEPS, daily_prompt)
        self.assertEqual(daily_prompt.count(teams._COORDINATOR_USER_REPLY_RULE), 1)
        role = self.by_id['3-1']
        direct = dict(self.tiered, entry_role=role['id'])
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, direct, role, '直接制定方案',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertTrue(teams.is_architect_coordinator(direct, role, is_coordinator=True))
        self.assertFalse(teams.is_architect_coordinator(direct, role))
        self.assertFalse(teams.is_architect_coordinator(direct, role, is_coordinator=True, effective_level='2-2'))
        self.assertIn('架构总控协议：直接接单后', prompt)
        self.assertIn(teams.ARCHITECT_ANTI_PATCH_REDLINES, prompt)
        self.assertNotIn('收到 @3-1 升级交棒', prompt)
        self.assertNotIn('@3-1 仅做局部只读调研', prompt)
        self.assertEqual(prompt.count(teams._COORDINATOR_USER_REPLY_RULE), 1)
        self.assertLessEqual(len(prompt), 3500)


if __name__ == '__main__':
    unittest.main()
