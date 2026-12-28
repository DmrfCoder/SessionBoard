"""Approval semantics and one-confirmation-per-turn regression coverage."""
import unittest
from unittest.mock import patch

from tests import test_team_design_confirm_gate as fixtures
from tatai.core import team_orchestrator as orchestrator, teams
from tatai.core.orchestration import runtime_bridge as bridge


class ApprovalTextTests(unittest.TestCase):
    def test_specific_operation_and_note_are_preserved(self):
        text, summary = orchestrator._format_design_confirm_approval_text(
            {'reason': ' 刷新  容器组权限\n并重启服务拉包 '}, ' 保留已有配置 ')
        self.assertEqual(summary, '刷新 容器组权限 并重启服务拉包')
        self.assertEqual(text, f'已确认继续执行：{summary}\n用户补充：保留已有配置')
        self.assertNotIn('开始执行编码', text)

    def test_default_reason_prefers_real_proposal_and_bounded_summary(self):
        text, summary = orchestrator._format_design_confirm_approval_text({
            'reason': '@3-1 已完成只读方案规划，等待你确认后派发编码波次（待执行 1 项工单）。',
            'summary': '更新服务配置', 'design_proposal': '更新权限并重启服务' * 50,
        })
        self.assertEqual(len(summary), 280)
        self.assertTrue(text.startswith('已确认继续执行：更新权限并重启服务'))
        self.assertEqual(orchestrator._format_design_confirm_approval_text({'summary': '刷新权限'}),
                         ('已确认继续执行：刷新权限', '刷新权限'))
        self.assertEqual(orchestrator._format_design_confirm_approval_text({}, '拉包'),
                         ('已确认继续执行：拉包', ''))
        self.assertEqual(orchestrator._format_design_confirm_approval_text({}), ('已确认，继续执行', ''))

    def test_all_roles_budget_and_operator_authorization(self):
        cfg = teams.tiered_dev_preset()
        self.assertLessEqual(len(teams._COMPACT_DESIGN_CONFIRM_RULE), 55)
        for role in cfg['roles']:
            coordinator = role['id'] in ('3-1', '2-2')
            state = dict(enabled=True, blackboard_text='', blackboard_version=0,
                         is_cold_session=True, rules_version=teams.COMPACT_PROMPT_RULES_VERSION,
                         visual_rules_version=teams.COMPACT_VISUAL_RULES_VERSION)
            with self.subTest(role=role['id']), patch.object(teams, 'list_ledger_entries', return_value=[]), \
                    patch.object(teams, 'supports_interactive_archive_binding', return_value=False):
                compact, _ = teams.build_worker_prompt_with_delta(
                    'confirm-rules', cfg, role, '执行工单', lifecycle_state=state,
                    is_coordinator=coordinator, user_input=False)
                self.assertLessEqual(len(state['static_rules']) + state['outer_rules_chars'], 750)
                if role['id'] == 'operator':
                    self.assertIn('工单已承载用户授权', compact)
                    self.assertIn('禁二次索要确认或复读口令', compact)
                    full, _ = teams.build_worker_prompt_with_delta('confirm-rules', cfg, role, '执行工单')
                    for token in ('用户卡片确认', '主控确认不能替代用户确认', '网页终端', '永久性不可逆数据删除'):
                        self.assertIn(token, full)
                state['is_cold_session'] = False
                teams.build_worker_prompt_with_delta('confirm-rules', cfg, role, '执行工单',
                    lifecycle_state=state, is_coordinator=coordinator, user_input=False)
                self.assertEqual(state['outer_rules_chars'], 0)
                self.assertEqual(state['static_rules'], '')


class ApprovalFlowTests(unittest.TestCase):
    setUp = fixtures.DesignConfirmOrchestratorE2ETests.setUp
    tearDown = fixtures.DesignConfirmOrchestratorE2ETests.tearDown
    _init_session = fixtures.DesignConfirmOrchestratorE2ETests._init_session
    _wait_settled = fixtures.DesignConfirmOrchestratorE2ETests._wait_settled

    def _configure(self, sid):
        cfg = self._init_session(sid)
        cfg['orchestration_control_enabled'] = True
        teams.enable_team_session(sid, cfg, data_dir=self.data)

    def _wait(self, summary):
        env = bridge.current_control_env()
        result = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_wait_or_confirm',
                                       {'kind': 'design_confirm', 'summary': summary})
        self.assertTrue(result['ok'], result)

    def test_card_approval_reaches_controller_operator_goal_and_delta(self):
        sid = 'confirm-operation-roundtrip'
        self._configure(sid)
        summary = '刷新容器组权限并重启服务拉包，保留原配置'
        prompts = []

        def worker(role, full_prompt, instruction):
            prompts.append((role['id'], full_prompt, instruction))
            if len(prompts) == 1:
                self._wait(summary)
                return '需要执行权限刷新。', 'worker-31'
            if role['id'] == '3-1' and not any(rid == 'operator' for rid, _, _ in prompts):
                env = bridge.current_control_env()
                result = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_dispatch_tasks',
                    {'tasks': [{'task_kind': 'ops', 'side_effect_class': 'read_only_idempotent', 'target_role': 'operator', 'brief': '按已确认事项执行'}]})
                self.assertTrue(result['ok'], result)
                return '派发已确认操作。', 'worker-31'
            return '已执行并验证。', 'worker-' + role['id']

        orchestrator.start_team_turn(self.board, sid, prompt='@3-1 修复服务权限并拉包', worker_executor=worker)
        first = self._wait_settled(sid)
        self.assertEqual(first['status'], 'paused_checkpoint')
        cp = first['checkpoint']
        self.assertEqual(cp['summary'], summary)
        self.assertFalse(cp['has_pending_wave'])
        self.assertIn('修复服务权限并拉包', cp['user_goal'])
        self.assertIn('role_mandates', cp)
        orchestrator.start_team_turn(self.board, sid, resume_checkpoint=True,
                                     expected_checkpoint_id=cp['checkpoint_id'], worker_executor=worker)
        settled = self._wait_settled(sid)
        self.assertEqual(settled['status'], 'idle', settled.get('last_error'))
        approvals = [e for e in teams.list_ledger_entries(sid, data_dir=self.data)
                     if e['entry_kind'] == 'user_confirmation']
        self.assertEqual(len(approvals), 1)
        self.assertIn(summary, approvals[0]['text'])
        self.assertEqual(approvals[0]['meta']['kind'], 'design_confirm_approved')
        self.assertEqual(approvals[0]['meta']['confirmed_summary'], summary)
        self.assertEqual(approvals[0]['meta']['checkpoint_id'], cp['checkpoint_id'])
        self.assertNotIn('已确认方案，开始执行编码', approvals[0]['text'])
        resumed = prompts[1:]
        self.assertIn('严禁再次弹确认卡', resumed[0][2])
        for rid in ('3-1', 'operator'):
            prompt = next(full for role, full, _ in resumed if role == rid)
            self.assertIn('【用户已确认继续执行】：' + summary, prompt)
            self.assertIn('已确认继续执行：' + summary, prompt)
        cfg = teams.get_team_session(sid)['config']
        for rid in ('3-1', 'operator'):
            role = next(r for r in cfg['roles'] if r['id'] == rid)
            state = dict(enabled=True, is_cold_session=True, blackboard_text='', blackboard_version=0,
                         rules_version=teams.COMPACT_PROMPT_RULES_VERSION)
            prompt, _ = teams.build_worker_prompt_with_delta(sid, cfg, role, '继续执行',
                user_goal='修复服务权限并拉包\n【用户已确认继续执行】：' + summary,
                lifecycle_state=state, is_coordinator=rid == '3-1', user_input=False)
            self.assertIn('【用户已确认继续执行】：' + summary, prompt)
            self.assertIn('已确认继续执行：' + summary, prompt)

    def test_pending_wave_resume_keeps_specific_approval_for_operator(self):
        sid = 'confirm-pending-operation'
        cfg = self._init_session(sid)
        next(r for r in cfg['roles'] if r['id'] == 'operator')['permission_mode'] = 'write'
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        summary = '打开网页终端刷新权限并拉包'
        calls = []

        def worker(role, full_prompt, instruction):
            calls.append((role['id'], full_prompt))
            if len(calls) == 1:
                return (summary + '\n<tower-design-confirm/>\n'
                        '<tower-delegate to="operator" mode="ops">修改服务配置并重启服务</tower-delegate>', 'w-31')
            return '已完成操作并验证。', 'w-' + role['id']

        orchestrator.start_team_turn(self.board, sid, prompt='@3-1 请先给我看操作方案', worker_executor=worker)
        paused = self._wait_settled(sid)
        self.assertEqual(paused['status'], 'paused_checkpoint')
        self.assertTrue(paused['checkpoint']['has_pending_wave'])
        orchestrator.start_team_turn(self.board, sid, resume_checkpoint=True,
                                     prompt='保留原配置', worker_executor=worker)
        settled = self._wait_settled(sid)
        self.assertEqual(settled['status'], 'idle', settled.get('last_error'))
        operator_prompt = next(prompt for rid, prompt in calls if rid == 'operator')
        self.assertIn(summary, operator_prompt)
        self.assertIn('用户补充：保留原配置', operator_prompt)
        approval = next(e for e in teams.list_ledger_entries(sid, data_dir=self.data)
                        if e['entry_kind'] == 'user_confirmation')
        self.assertEqual(approval['meta']['confirmed_summary'], summary)

    def test_repeated_structured_wait_corrected_twice_then_settles(self):
        sid = 'confirm-no-repeat'
        self._configure(sid)
        calls = []

        def worker(role, full_prompt, instruction):
            calls.append(instruction)
            self._wait('刷新权限并重启服务')
            return '真实物理阻塞：需要扫码登录。', 'worker-31'

        orchestrator.start_team_turn(self.board, sid, prompt='@3-1 处理服务', worker_executor=worker)
        first = self._wait_settled(sid)
        self.assertEqual(first['status'], 'paused_checkpoint')
        orchestrator.start_team_turn(self.board, sid, resume_checkpoint=True, worker_executor=worker)
        settled = self._wait_settled(sid)
        self.assertEqual(settled['status'], 'idle')
        self.assertIsNone(settled['checkpoint'])
        entries = teams.list_ledger_entries(sid, data_dir=self.data)
        self.assertEqual(sum(e['entry_kind'] == 'checkpoint' for e in entries), 1)
        blocked = [e for e in entries if e.get('meta', {}).get('kind') == 'redundant_design_confirm_blocked']
        self.assertEqual([e['meta']['count'] for e in blocked], [1, 2, 3])
        self.assertEqual(len(calls), 4)
        self.assertIn('禁止重复发起确认卡片', calls[2])
        self.assertIn('禁止重复发起确认卡片', calls[3])
