"""Replay structured signals from the 3689ded3 case against the isolated team runtime."""
import unittest
from unittest.mock import patch

from test_team_sticky_mention import TeamTurnSandbox

from tatai.core import team_orchestrator as orchestrator, teams


class FrontlineAutoEscalationTests(TeamTurnSandbox, unittest.TestCase):
    def test_architect_feedback_rechecks_business_code_missing_attribution_and_failures(self):
        cases = (
            ('code', 'README.md', '已更新文档。', False),
            ('code', 'web/style.css', '已调整样式。', False),
            ('code', 'tests/test_app.py', '已补充单测。', False),
            ('code', 'app.py', '已修复逻辑。', True),
            ('code', None, '已完成编码。', True),
            ('code', 'docs/failed.md', '验证失败。<tower-step-status>failed</tower-step-status>', True),
            ('research', None, '只读取证完成。', False),
            ('research', None, '取证依赖不可用。<tower-step-status>blocked</tower-step-status>', True),
            ('review', None, '<tower-verdict status="REVISE">状态机边界错误</tower-verdict>', True),
        )
        for mode, changed_file, reply, should_nudge in cases:
            with self.subTest(mode=mode, changed_file=changed_file, reply=reply):
                def worker(role, full_prompt, instruction):
                    if role['id'] == '2-1':
                        if changed_file:
                            path = self.workspace / changed_file
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_text('updated\n', encoding='utf-8')
                        return reply, None
                    if '已完成执行' not in instruction:
                        return f'<tower-delegate to="2-1" mode="{mode}">处理工单</tower-delegate>', None
                    self.assertEqual('第一性原理自检：' in instruction, should_nudge)
                    if should_nudge:
                        self.assertIn(teams.ARCHITECT_ANTI_PATCH_REDLINES, instruction)
                        self.assertIn('单点问题最小直修', instruction)
                        self.assertNotIn('写明问题本质', instruction)
                    return '已核对工单回执。', None

                receipts = self.run_turn('@3-1 处理当前工作。', ['3-1', '2-1', '3-1'], executor=worker)
                if changed_file:
                    worker_receipt = next(entry for entry in receipts if entry['role_id'] == '2-1')
                    self.assertIn(changed_file, worker_receipt['meta']['changed_files'])

    def test_architect_gate_rejection_delivers_root_cause_nudge(self):
        self.cfg['final_gate']['enabled'] = True
        teams.update_team_session_config(self.sid, self.cfg)
        rejection = {'gate_verdict': 'REJECT', 'summary': '缺少验证', 'hard_issues': []}
        instructions = []

        def worker(role, full_prompt, instruction):
            instructions.append(instruction)
            return '申请结单。' if len(instructions) == 1 else '已核对根因和状态边界。', None

        with patch.object(orchestrator, '_audit_closing_reply', side_effect=[rejection, None]):
            self.run_turn('@3-1 完成预审并验收。', ['3-1', '3-1'], executor=worker)
        self.assertIn(teams.architect_first_principles_nudge('gate_rework'), instructions[1])
        self.assertNotIn(
            teams.ARCHITECT_ANTI_PATCH_REDLINES,
            orchestrator._gate_rework_instruction(rejection, {}),
        )

    def assert_automatic_handoff(self, reason):
        ledger = teams.list_ledger_entries(self.sid)
        entries = [entry for entry in ledger if entry['entry_kind'] == 'handoff']
        entry = entries[-1]
        self.assertEqual(entry['role_id'], '2-2')
        self.assertTrue(entry['meta']['escalated'])
        self.assertTrue(entry['meta']['auto_escalated'])
        self.assertEqual(entry['meta']['auto_escalation_reason'], reason)
        self.check_public_default('3-1', '3-1')
        self.assertFalse(any(e['entry_kind'] == 'spec' and e['role_id'] == '2-2' for e in ledger))
        self.assertFalse(any(e['entry_kind'] == 'role_reply' and '一线拟稿' in e['text'] for e in ledger))

    def test_3689ded3_intercepts_drafts_and_out_of_scope_coding_before_dispatch(self):
        cases = (
            ('蓝图无派单', '<tower-spec>B61 后拟定 A/B 改造选项</tower-spec>', 'frontline_spec_authored'),
            ('蓝图带派单', '<tower-spec>改造边界</tower-spec>'
             '<tower-delegate to="2-1" mode="code" scope="src/a.py">编码</tower-delegate>',
             'frontline_spec_authored'),
            ('同波两路', '<tower-delegate to="2-1" mode="code" scope="src/a.py">修复预审</tower-delegate>'
             '<tower-delegate to="2-1" mode="code" scope="src/b.py">修复续跑</tower-delegate>',
             'frontline_multi_slice_code'),
            ('单路四文件超限', '<tower-delegate to="2-1" mode="code" scope="a.py,b.py,c.py,d.py">编码</tower-delegate>',
             'frontline_scope_exceeds_small_fix'),
            ('高敏显式范围', '<tower-delegate to="2-1" mode="code" scope="tatai/core/team_orchestrator.py">'
             '改造续跑状态</tower-delegate>', 'frontline_senior_high_risk_code'),
            ('高敏省略范围', '<tower-delegate to="2-1" mode="code">'
             '改造 `tatai/core/team_orchestrator.py:8834` 的状态边界</tower-delegate>',
             'frontline_senior_high_risk_code'),
        )
        for label, control, reason in cases:
            with self.subTest(label=label):
                teams.update_team_state(self.sid, sticky_role_id=None)

                def worker(role, prompt, instruction):
                    if role['id'] == '2-2':
                        return '一线拟稿：已查清预审与续跑现状。\n' + control, None
                    self.assertIn('从第一性原理重新定方案', instruction)
                    self.assertIn('禁照搬一线局部补丁', instruction)
                    self.assertIn('已查清预审与续跑现状', instruction)
                    if reason == 'frontline_spec_authored':
                        self.assertIn('被拦截的草案摘要', instruction)
                    return '架构师给出系统契约与取舍。', None

                replies = self.run_turn('复盘并处理预审与续跑边界。', ['2-2', '3-1'], executor=worker)
                self.assertEqual([entry['role_id'] for entry in replies], ['3-1'])
                self.assert_automatic_handoff(reason)

    def test_cumulative_scope_combines_actual_receipts_with_next_wave(self):
        def worker(role, prompt, instruction):
            if role['id'] == '2-1':
                for filename in ('a.py', 'b.py'):
                    (self.workspace / filename).write_text('value = 1\n')
                return '完成局部修复。', None
            if role['id'] == '3-1':
                return '重新评估改造范围。', None
            if '完成局部修复' in instruction:
                return ('一线拟稿\n<tower-delegate to="2-1" mode="code" scope="c.py,d.py">'
                        '再改两个文件</tower-delegate>'), None
            return '<tower-delegate to="2-1" mode="code" scope="a.py,b.py">局部修复</tower-delegate>', None

        replies = self.run_turn('修复配置。', ['2-2', '2-1', '2-2', '3-1'], executor=worker)
        receipt = next(entry for entry in replies if entry['role_id'] == '2-1')
        self.assertCountEqual(receipt['meta']['changed_files'], ['a.py', 'b.py'])
        self.assertEqual(sorted(p.name for p in self.workspace.iterdir()), ['a.py', 'b.py'])
        self.assert_automatic_handoff('frontline_scope_exceeds_small_fix')

    def test_3689ded3_m8_gate_rejection_moves_rework_to_architect(self):
        self.cfg['final_gate']['enabled'] = True
        teams.update_team_session_config(self.sid, self.cfg)

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                self.assertIn('验收门禁打回', instruction)
                return '重新界定返修范围与验证契约。', None
            if '终验门禁驳回单' in instruction:
                return ('一线拟稿：开启 M8 系统性返修。\n<tower-delegate to="2-1" mode="code" '
                        'scope="src/a.py">补救故障</tower-delegate>'), None
            return '本轮申请结单。', None

        with patch.object(orchestrator, '_audit_closing_reply', side_effect=[
            {'gate_verdict': 'REJECT', 'summary': '现有机制未达到预审验收条件', 'hard_issues': []}, None,
        ]) as gate:
            self.run_turn('完成机制预审并验收。', ['2-2', '2-2', '3-1'], executor=worker)
            self.assertEqual(gate.call_count, 2)
        self.assert_automatic_handoff('frontline_post_gate_reject_rework')

    def test_design_signal_hands_off_read_only_and_numbered_approval_routes_directly(self):
        def worker(role, prompt, instruction):
            if role['id'] == '2-2':
                return '一线拟稿：请从 A/B 中选择。\n<tower-design-confirm/>', None
            self.assertEqual(role['permission_mode'], 'read_only')
            return '我已从第一性原理定出方案，下面是两项取舍。', None

        self.run_turn('定一下机制改造方案。', ['2-2', '3-1'], executor=worker)
        self.assert_automatic_handoff('frontline_design_confirm')
        self.assertTrue(self.state()['last_turn_was_proposal'])
        self.run_turn('1、2都采纳', ['3-1'], initial_role='3-1')
        self.run_turn('异步守望已触发，请核对结果。', ['3-1'], initial_role='3-1', scheduled=True)
        self.run_turn('@2-2 请回到首接。', ['2-2'], initial_role='2-2')
        self.check_public_default('2-2')

    def test_design_confirmation_and_sticky_role_survive_stage_budget_pause(self):
        teams.update_team_session_config(self.sid, dict(self.cfg, stage_budget_uncached_tokens=10))
        with patch.object(orchestrator, '_extract_step_turn_metrics', return_value={'input_tokens': 10}):
            self.run_turn(
                '检查机制是否需要改造。', ['2-2'], expected_outcome='paused_checkpoint',
                executor=lambda *_: ('一线拟稿\n<tower-design-confirm/>', 'budget-frontline-worker'),
            )
        self.assert_automatic_handoff('frontline_design_confirm')
        checkpoint = self.state()['checkpoint']
        self.assertEqual(checkpoint['hop_limit_kind'], 'stage_budget')
        self.assertEqual(checkpoint['dynamic_resume_role_id'], '3-1')
        self.assertTrue(checkpoint['pending_escalation_takeover'])
        self.assertTrue(checkpoint['design_confirmation_required'])
        self.assertFalse(checkpoint['design_confirmed'])
        self.assertEqual(checkpoint['design_gate_reason'], 'frontline_design_confirm')

        def takeover(role, prompt, instruction):
            self.assertEqual(role['permission_mode'], 'read_only')
            self.assertIn('从第一性原理重新定方案', instruction)
            return '架构师完成方案。', None

        self.run_turn(
            '', ['3-1'], initial_role='3-1', executor=takeover,
            resume_checkpoint=True, expected_checkpoint_id=checkpoint['checkpoint_id'],
        )
        self.check_public_default('3-1', '3-1')
        self.assertTrue(self.state()['last_turn_was_proposal'])

    def test_active_escalation_saves_sticky_role_before_stage_budget_pause(self):
        teams.update_team_session_config(self.sid, dict(self.cfg, stage_budget_uncached_tokens=10))
        with patch.object(orchestrator, '_extract_step_turn_metrics', return_value={'input_tokens': 10}):
            self.run_turn(
                '评估机制改造。', ['2-2'], expected_outcome='paused_checkpoint', executor=lambda *_: (
                    '<tower-delegate to="3-1" escalate="true">移交现状</tower-delegate>', 'budget-frontline-worker',
                ),
            )
        self.check_public_default('3-1', '3-1')
        self.assertEqual(self.state()['checkpoint']['dynamic_resume_role_id'], '3-1')
        handoff = next(e for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'handoff')
        self.assertTrue(handoff['meta']['escalated'])
        self.assertNotIn('auto_escalated', handoff['meta'])

    def test_read_only_and_conflict_resolution_do_not_invoke_the_frontline_guard(self):
        for options in ({'turn_read_only': True}, {'user_meta': {'internal_worktree_task': 'resolve_conflict'}}):
            with self.subTest(options=options), patch.object(
                orchestrator.team_policy, 'should_auto_escalate_frontline_step',
                side_effect=AssertionError('guard must be disabled'),
            ):
                self.run_turn(
                    '核查当前状态。', ['2-2'],
                    executor=lambda *_: ('核查完成。<tower-spec>只读摘要</tower-spec>', None), **options,
                )
                self.check_public_default('2-2')

    def test_frontline_fast_path_allows_answers_read_only_and_small_writes(self):
        cases = (
            ('答疑', '当前默认关闭。', ['2-2']),
            ('静态查证', '<tower-delegate to="2-1" mode="research">只读定位配置</tower-delegate>',
             ['2-2', '2-1', '2-2']),
            ('只读取证', '<tower-delegate to="2-1" mode="ops">只读查看日志</tower-delegate>',
             ['2-2', '2-1', '2-2']),
            ('纯资产两路', '<tower-delegate to="2-1" mode="code" scope="README,theme.css" parallel="false">'
             '更新说明与样式</tower-delegate>'
             '<tower-delegate to="2-1" mode="code" scope="tests/test_config.py">更新单测</tower-delegate>',
             ['2-2', '2-1', '2-1', '2-2']),
            ('单模块小修', '<tower-delegate to="2-1" mode="code" scope="src/a.py,src/b.py">局部修复</tower-delegate>',
             ['2-2', '2-1', '2-2']),
        )
        for label, initial_reply, roles in cases:
            with self.subTest(label=label):
                replies = iter([initial_reply, *['已完成。'] * (len(roles) - 1)])
                self.run_turn(label, roles, executor=lambda *_: (next(replies), None))
                self.check_public_default('2-2')
                self.assertFalse(any(
                    (e.get('meta') or {}).get('auto_escalated') for e in teams.list_ledger_entries(self.sid)
                ))
