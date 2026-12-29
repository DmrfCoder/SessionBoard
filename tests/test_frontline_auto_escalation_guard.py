"""Replay structured signals from the 3689ded3 case against the isolated team runtime."""
import os
import subprocess
import unittest
from unittest.mock import patch

from test_proposal_review import FACT_REPORT, ORIGINAL_DRAFT, ORIGINAL_REQUEST, REJECT
from test_team_sticky_mention import TeamTurnSandbox

from tatai.core import proposal_review, team_orchestrator as orchestrator, teams
from tatai.web.handlers import worktree


class FrontlineAutoEscalationTests(TeamTurnSandbox, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='0'))

    def test_zero_keyword_entry_and_explicit_sticky_reset(self):
        for prompt in ('制定机制改造方案。', '设计一套架构设计。', '彻底重构当前机制。',
                       '跨模块改造。', '并行开发。', 'Draft an architecture proposal.',
                       'Please refactor this subsystem.', '按第一性原理设计治本方案。',
                       '筛选哪些是人触发的、哪些是 AI 发起的，调研方案给我review。',
                       '当前这套架构是怎么流转的？', '```text\n制定机制改造方案\n```'):
            with self.subTest(prompt=prompt):
                self.run_turn(prompt, ['2-2'], initial_role='2-2')
                self.check_public_default('2-2')
                self.assertEqual(orchestrator._resolve_dynamic_turn_entry(
                    self.cfg, {}, user_prompt=prompt, allow_direct_architect_route=True), ('2-2', False))
        self.run_turn('@3-1 制定机制改造方案。', ['3-1'], initial_role='3-1')
        self.check_public_default('3-1', '3-1')
        self.run_turn('有哪些取舍？', ['3-1'], initial_role='3-1')
        self.run_turn('@2-2 解释方案细节。', ['2-2'], initial_role='2-2')
        self.check_public_default('2-2')
        self.run_turn('制定机制改造方案。', ['2-2'], initial_role='2-2')

    def test_direct_writes_intercept_draft_and_handoff_actual_files(self):
        cases = (
            (['src/a.py', 'src/b.py', 'src/c.py', 'src/d.py'], 'frontline_scope_exceeds_small_fix'),
            (['frontend/view.ts', 'internal/handler.py'], 'frontline_cross_subsystem_code'),
            (['src/auth.py'], 'frontline_high_risk_code'),
        )
        for index, (changed, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                def worker(role, prompt, instruction):
                    if role['id'] == '2-2':
                        for name in changed:
                            path = self.workspace / name
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_text(f'value = {index}\n')
                        return '一线拟稿：改动已完成。', None
                    self.assertIn('请先核查现有改动', instruction)
                    for name in changed:
                        self.assertIn(name, instruction)
                    return '架构师已核查。', None
                replies = self.run_turn('@2-2 修复当前问题。', ['2-2', '3-1'], executor=worker)
                self.assertEqual([e['role_id'] for e in replies], ['3-1'])
                self.assert_automatic_handoff(reason)
                handoff = next(e for e in reversed(teams.list_ledger_entries(self.sid))
                               if e['entry_kind'] == 'handoff')
                self.assertTrue(set(changed).issubset(handoff['meta']['changed_files']))
                self.run_turn('继续说明取舍。', ['3-1'], initial_role='3-1')

    def test_small_direct_writes_and_assets_keep_frontline_fast_path(self):
        for changed in (['src/a.py', 'src/b.py', 'src/c.py'],
                        ['docs/guide.md', 'tests/test_app.py', 'frontend/view.test.ts']):
            with self.subTest(changed=changed):
                def worker(role, prompt, instruction):
                    for name in changed:
                        path = self.workspace / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text('updated\n')
                    return '局部修复完成。', None
                replies = self.run_turn('修复当前小问题。', ['2-2'], executor=worker)
                self.assertEqual([e['role_id'] for e in replies], ['2-2'])
                self.check_public_default('2-2')

    def test_structured_design_confirmation_escalates_only_frontline(self):
        bridge = orchestrator.runtime_bridge
        teams.update_team_session_config(self.sid, dict(self.cfg, orchestration_control_enabled=True))
        def worker(role, prompt, instruction):
            if role['id'] == '2-2':
                env = bridge.current_control_env()
                result = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_wait_or_confirm',
                    dict(kind='design_confirm', summary='请确认方案', options=['A', 'B']))
                self.assertTrue(result['ok'], result)
                return '等待确认。', None
            self.assertEqual(role['permission_mode'], 'read_only')
            return '架构师完成方案。', None
        self.run_turn('检查一下当前机制边界。', ['2-2', '3-1'], executor=worker)
        self.assert_automatic_handoff('frontline_design_confirm')
        def architect(role, prompt, instruction):
            env = bridge.current_control_env()
            result = bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_wait_or_confirm',
                dict(kind='design_confirm', summary='架构方案确认', options=['A', 'B']))
            self.assertTrue(result['ok'], result)
            return '等待确认。', None
        self.run_turn('请给出取舍。', ['3-1'], executor=architect, expected_outcome='paused_checkpoint')
        self.assertEqual(self.state()['checkpoint']['kind'], 'design_confirm')

    def test_structured_escalation_and_design_confirmation_handoff_together(self):
        bridge = orchestrator.runtime_bridge
        teams.update_team_session_config(self.sid, dict(self.cfg, orchestration_control_enabled=True))
        def worker(role, prompt, instruction):
            if role['id'] == '2-2':
                env = bridge.current_control_env()
                token = env['TOWER_TEAM_STEP_TOKEN']
                result = bridge.invoke_control(token, 'tower_dispatch_tasks', {'tasks': [dict(
                    target_role='3-1', task_kind='plan', side_effect_class='read_only_idempotent',
                    brief='请架构总控接手制定方案')]})
                self.assertTrue(result['ok'], result)
                result = bridge.invoke_control(token, 'tower_wait_or_confirm', dict(
                    kind='design_confirm', summary='请确认方案取舍', options=['A', 'B']))
                self.assertTrue(result['ok'], result)
                return '升级架构总控并提交方案确认。', None
            self.assertEqual(role['id'], '3-1')
            self.assertEqual(role['permission_mode'], 'read_only')
            checkpoint = self.state()['inflight_checkpoint']
            self.assertTrue(checkpoint['design_confirmation_required'])
            self.assertEqual(checkpoint['dynamic_resume_role_id'], '3-1')
            return '架构方案已完成。', None
        self.run_turn('检查一下当前机制边界。', ['2-2', '3-1'], executor=worker)
        self.check_public_default('3-1', '3-1')
        # The DAG projector suppresses ready nodes after a wait. Retain the accepted
        # dispatch at the projection seam to exercise the explicit-escalation branch.
        project = bridge.project_control_intents
        def project_with_accepted_dispatch(intents, cfg):
            result = project(intents, cfg)
            if result['design_confirm_requested'] and not result['delegations']:
                result['delegations'] = [node['delegation'] for node in result['dag_nodes']]
            return result
        with patch.object(bridge, 'project_control_intents', side_effect=project_with_accepted_dispatch):
            self.run_turn('@2-2 检查一下当前机制边界。', ['2-2', '3-1'], executor=worker)
        self.check_public_default('3-1', '3-1')
        handoff = next(e for e in reversed(teams.list_ledger_entries(self.sid)) if e['entry_kind'] == 'handoff')
        self.assertEqual(handoff['role_id'], '2-2')
        self.assertTrue(handoff['meta']['escalated'])
        self.assertNotIn('auto_escalated', handoff['meta'])

    def test_cross_controller_spec_is_unread_once_and_not_echoed_to_author(self):
        cfg = dict(self.cfg, orchestration_control_enabled=True,
                   roles=[dict(r, host='codex', harness='cli', model='gpt-6.1-sol') for r in self.cfg['roles']])
        teams.update_team_session_config(self.sid, cfg)
        workers = {'2-2': 'frontline-spec-worker', '3-1': 'architect-spec-worker'}
        def warm(role, prompt, instruction):
            self.assertNotIn('未读契约内容', prompt)
            return '已答复。', workers[role['id']]
        self.run_turn('先解释参数。', ['2-2'], executor=warm)
        def publish(role, prompt, instruction):
            self.assertNotIn('未读契约内容', prompt)
            return '<tower-spec>未读契约内容：保留现有边界</tower-spec>方案已发布。', workers['3-1']
        self.run_turn('@3-1 说明细节。', ['3-1'], executor=publish)
        spec = next(e for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'spec')
        self.assertEqual(teams.latest_turn_spec(self.sid, after_seq=spec['seq']), spec['text'])
        self.assertEqual(teams.latest_turn_spec(self.sid, after_seq=spec['seq'], strict_after=True), '')
        self.assertEqual(teams.latest_turn_spec(self.sid, exclude_role_id='3-1'), '')
        self.run_turn('解释参数。', ['3-1'], executor=warm)
        captured = []
        build = teams.build_worker_prompt_with_delta
        def record(*args, **kwargs):
            result = build(*args, **kwargs)
            captured.append((kwargs.get('turn_spec'), dict(kwargs.get('lifecycle_state') or {})))
            return result
        def receive(role, prompt, instruction):
            self.assertIn('未读契约内容', prompt)
            return '已理解契约。', workers['2-2']
        with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=record):
            self.run_turn('@2-2 解释方案细节。', ['2-2'], executor=receive)
            self.run_turn('继续解释参数。', ['2-2'], executor=lambda role, prompt, instruction:
                          ('已答复。', workers['2-2']))
        self.assertIn('未读契约内容', captured[0][0])
        self.assertIn('未读契约内容', captured[0][1]['incremental_context'])
        self.assertFalse(captured[1][0])
        self.assertNotIn('未读契约内容', captured[1][1]['incremental_context'])
        self.assertEqual(captured[1][1]['static_rules'], '')
        self.assertEqual(captured[1][1]['outer_rules_chars'], 0)

    def test_architect_feedback_distinguishes_implementation_research_and_failures(self):
        cases = (
            ('code', 'README.md', '已更新文档。', None),
            ('code', 'web/style.css', '已调整样式。', None),
            ('code', 'tests/test_app.py', '已补充单测。', None),
            ('code', 'app.py', '已修复逻辑。', 'code'),
            ('code', None, '已完成编码。', None),
            ('code', 'docs/failed.md', '验证失败。<tower-step-status>failed</tower-step-status>', 'code'),
            ('research', None, '只读取证完成。', 'proposal'),
            ('research', None, '取证依赖不可用。<tower-step-status>blocked</tower-step-status>', 'code'),
            ('review', None, '<tower-verdict status="PASS">未发现缺陷</tower-verdict>', None),
            ('review', None, '<tower-verdict status="REVISE">状态机边界错误</tower-verdict>', 'code'),
            ('ops', 'ops_result.py', '已修复脚本。', 'code'),
        )
        for mode, changed_file, reply, feedback in cases:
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
                    self.assertEqual('第一性原理自检：' in instruction, feedback == 'code')
                    self.assertEqual('方案推导自检：' in instruction, feedback == 'proposal')
                    if feedback == 'code':
                        self.assertIn(teams.ARCHITECT_ANTI_PATCH_REDLINES, instruction)
                        self.assertIn('单点问题最小直修', instruction)
                        self.assertNotIn('写明问题本质', instruction)
                    return '已核对工单回执。', None

                receipts = self.run_turn('@3-1 处理当前工作。', ['3-1', '2-1', '3-1'], executor=worker)
                if changed_file:
                    worker_receipt = next(entry for entry in receipts if entry['role_id'] == '2-1')
                    self.assertIn(changed_file, worker_receipt['meta']['changed_files'])

    def test_managed_worktree_ops_ignores_concurrent_main_commit_and_supplies_proposal_feedback(self):
        main = self.workspace.parent / 'fixture-main'
        main.mkdir()

        def git(*args):
            return subprocess.check_output(
                ['git', '-C', str(main), '-c', 'user.name=Tower Test', '-c', 'user.email=tower@example.test', *args],
                text=True,
            ).strip()

        git('init', '-b', 'main')
        (main / 'existing.py').write_text('baseline\n')
        git('add', '.')
        git('commit', '-m', 'fixture baseline')
        git('worktree', 'add', '--detach', str(self.workspace))
        record = {
            'managed_by_tower': True, 'status': 'active', 'repo_root': str(main),
            'worktree_path': str(self.workspace), 'session_id': self.sid, 'host': 'antigravity', 'meta': {},
        }
        entry_prompt = f'@3-1 {ORIGINAL_REQUEST}'
        nudge = teams.architect_first_principles_nudge('proposal_entry')

        def worker(role, full_prompt, instruction):
            if role['id'] == '2-1':
                (main / 'concurrent.py').write_text('foreign commit\n')
                git('add', 'concurrent.py')
                git('commit', '-m', 'foreign commit')
                sha = git('rev-parse', 'HEAD')
                (main / 'existing.py').write_text('foreign dirty change\n')
                return f'只读发现失败在入库环节，日志引用主仓 HEAD {sha}。', None
            if '已完成执行' in instruction:
                self.assertIn(nudge, instruction)
                self.assertNotIn('第一性原理自检：', instruction)
                self.assertNotIn('concurrent.py', instruction)
                return '已确认故障阶段。', None
            self.assertTrue(instruction.endswith(nudge))
            self.assertNotIn(nudge, self.state()['inflight_checkpoint']['pending_instruction'])
            return (f'<tower-delegate to="2-1" mode="ops" scope="{main}">只查日志，'
                    f'禁止修改主仓 {main}</tower-delegate>'), None

        with patch.object(worktree, 'bound_worktree', return_value=record):
            receipts = self.run_turn(entry_prompt, ['3-1', '2-1', '3-1'], executor=worker)
        ops = next(entry for entry in receipts if entry['role_id'] == '2-1')
        self.assertEqual(ops['meta']['changed_files'], [])
        self.assertEqual(ops['meta'].get('external_changed_files', []), [])
        self.assertFalse(ops['meta'].get('commit_deltas'))

    def test_proposal_review_returns_metadata_and_passes_on_judge_error(self):
        for result in ('passed', 'error'):
            with self.subTest(result=result):
                def judge(*args, **options):
                    self.assertEqual(self.state()['phase_label'], '方案前提自检中')
                    self.assertEqual(options['turn_user_text'], ORIGINAL_REQUEST)
                    self.assertEqual(options['timeout'], 40)
                    self.assertEqual(options['draft'], ORIGINAL_DRAFT)
                    if result == 'error':
                        raise OSError('裁判通道异常')
                    return {'status': 'passed', 'verdict': 'PASS', 'reviewer_host': 'claude', 'duration_ms': 12,
                            'reviewer_model': 'sonnet', 'reviewer_family': 'claude', 'issue_categories': []}

                with (patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='1'),
                      patch.object(proposal_review, 'resolve_proposal_review_target', return_value={'host': 'claude'}),
                      patch.object(proposal_review, 'evaluate_proposal', side_effect=judge) as evaluate):
                    receipts = self.run_turn(f'@3-1 {ORIGINAL_REQUEST}', ['3-1'],
                                             executor=lambda *_: (ORIGINAL_DRAFT, None))
                evaluate.assert_called_once()
                meta = receipts[-1]['meta']['proposal_review']
                self.assertEqual(meta['status'], result)
                self.assertEqual(meta['verdict'], 'PASS')
                self.assertEqual(meta['trigger_reason'], 'default_proposal_review')
                self.assertFalse(meta['rework_triggered'])
                self.assertIsNone(self.state()['phase_label'])

    def test_proposal_reject_once_holds_tagged_draft_and_spec_then_publishes_revision(self):
        prompts = []
        first = '草稿错误：一方应用使用内部制品直达源。<tower-spec>错误取包源</tower-spec><tower-design-confirm/>'
        revision = '修订：确认商店约束再分离入库重试。<tower-spec>先确认商店约束</tower-spec><tower-design-confirm/>'

        def worker(role, full_prompt, instruction):
            prompts.append(instruction)
            if len(prompts) == 1:
                return first, None
            self.assertIn('方案前提质检退回', instruction)
            self.assertIn(REJECT['issues'][0]['fix_hint'], instruction)
            cp = self.state()['inflight_checkpoint']
            self.assertEqual(cp['proposal_review_rejects'], 1)
            self.assertTrue(cp['pending_coordinator_summary'])
            return revision, None

        with (patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='1'),
              patch.object(proposal_review, 'resolve_proposal_review_target', return_value={'host': 'claude'}),
              patch.object(proposal_review, 'evaluate_proposal', return_value={
                  **REJECT, 'status': 'rejected', 'issue_categories': ['unverified_assumption'],
              }) as evaluate):
            receipts = self.run_turn('@3-1 请给我一个取包机制改造方案。', ['3-1', '3-1'], executor=worker)
        evaluate.assert_called_once()
        self.assertEqual([entry['text'] for entry in receipts], [revision])
        self.assertTrue(self.state()['last_turn_was_proposal'])
        ledger = teams.list_ledger_entries(self.sid)
        specs = [entry['text'] for entry in ledger if entry['entry_kind'] == 'spec']
        reviews = [entry['meta'] for entry in ledger if entry['meta'].get('kind') == 'proposal_review']
        self.assertEqual(specs, ['先确认商店约束'])
        self.assertEqual([(entry['round'], entry['rework_triggered']) for entry in reviews], [(1, True)])

    def test_no_proposal_review_or_entry_nudge_on_facts_small_fixes_and_frontline(self):
        cases = (
            ('@3-1 这次总结用哪个模型？', '3-1', FACT_REPORT + '\n<tower-no-proposal/>'),
            ('@3-1 只修这一处空值判断。', '3-1', ORIGINAL_DRAFT),
            ('@2-2 这个流程有优化方案吗？', '2-2', ORIGINAL_DRAFT),
        )
        for prompt, role_id, draft in cases:
            with self.subTest(prompt=prompt):
                def worker(role, full_prompt, instruction):
                    self.assertNotIn('方案推导自检：', instruction)
                    self.assertEqual(teams._ARCHITECT_NO_PROPOSAL_TAG_HINT in instruction, role_id == '3-1' and '哪个模型' in prompt)
                    return draft, None

                with (patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='1'),
                      patch.object(proposal_review, 'resolve_proposal_review_target') as pick):
                    receipts = self.run_turn(prompt, [role_id], executor=worker)
                pick.assert_not_called()
                for entry in receipts:
                    self.assertNotIn('<tower-no-proposal/>', entry['text'])

    def test_short_colloquial_proposals_without_declaration_are_reviewed(self):
        for draft in ('对应的治本解法：先硬压单路研究到 10–15 步，再降思考档。',
                      '4 个核心优化方向：缓存、并发、缩链路、降档。你看要直接开干吗？'):
            with self.subTest(draft=draft):
                def worker(role, full_prompt, instruction):
                    self.assertIn(teams._ARCHITECT_NO_PROPOSAL_TAG_HINT, instruction)
                    return draft, None

                with (patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='1'),
                      patch.object(proposal_review, 'resolve_proposal_review_target', return_value={'host': 'claude'}),
                      patch.object(proposal_review, 'evaluate_proposal', return_value={
                          'status': 'passed', 'verdict': 'PASS', 'issue_categories': [],
                      }) as evaluate):
                    receipts = self.run_turn('@3-1 这次总结用哪个模型？', ['3-1'], executor=worker)
                evaluate.assert_called_once()
                self.assertEqual(receipts[-1]['meta']['proposal_review']['trigger_reason'],
                                 'default_proposal_review')

    def test_no_proposal_declaration_is_removed_from_all_ledger_text(self):
        for kind in ('role_reply', 'spec', 'system'):
            teams.append_ledger_entry(self.sid, kind, '内容。\n<tower-no-proposal/>', role_id='3-1')
        entries = teams.list_ledger_entries(self.sid)
        self.assertTrue(all('<tower-no-proposal/>' not in entry['text'] for entry in entries))
        teams.append_ledger_entry(self.sid, 'role_reply', '`<tower-no-proposal/>`', role_id='3-1')
        self.assertEqual(teams.list_ledger_entries(self.sid)[-1]['text'], '`<tower-no-proposal/>`')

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

        self.run_turn('检查一下当前机制边界。', ['2-2', '3-1'], executor=worker)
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
