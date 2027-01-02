"""Regression coverage for the session-wide default role in dynamic teams."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import team_orchestrator as orchestrator, teams, proposal_review, worktree_integrator
from tatai.core.prompts import quoted_followup
from tatai.core.schedule_engine import ScheduleEngine
from tatai.web.handlers import worktree


class TeamTurnSandbox:
    sid = '57c6999d-b166-4bdf-bc44-c079b8cf1020'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name) / 'workspace'
        self.workspace.mkdir()
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(paths, 'DATA_DIR', Path(temp.name) / 'data'))
        patches.enter_context(patch.dict('os.environ', TOWER_PROPOSAL_REVIEW_ENABLED='0'))
        self.addCleanup(teams._invalidate_cache)
        patches.enter_context(patch.object(orchestrator, '_dispatch_next_team_followup'))
        patches.enter_context(patch.object(orchestrator, 'persist_observed'))
        patches.enter_context(patch.object(worktree, 'dispatch_ready_worktree_auto_merges'))
        patches.enter_context(patch.object(worktree_integrator, 'flush_pending_post_deploy_continuations'))
        preset = teams.tiered_dev_preset()
        roles = {role['id']: role for role in preset['roles']}
        self.cfg = dict(
            preset, id='sticky-test', mode='dynamic', entry_role='2-2', coordinator_role='3-1',
            single_agent_default_entry=False, entry_role_pinned=True,
            roles=[dict(roles[rid], enabled=True, review_gate=False, pause_after=False)
                   for rid in ('2-2', '3-1', '2-1')],
            final_gate=dict(preset['final_gate'], enabled=False),
        )
        self.board = Mock(data_dir=paths.DATA_DIR, lock=threading.RLock(), followups={}, _feishu_service=None, worktree_dispatch_lock=None,
                          _hook_policy_diagnostics=[],
                          sessions={self.sid: {'cwd': str(self.workspace), 'provider': 'antigravity'}})
        teams.enable_team_session(self.sid, self.cfg, virtual_root=True)

    def state(self):
        return teams.get_team_session(self.sid)['state']

    def check_public_default(self, expected, sticky=None, *, entry='2-2', mention=None):
        for slim in (False, True):
            info = teams.public_session_info(self.sid, slim=slim)
            self.assertEqual(info['entry_role'], entry)
            self.assertEqual(info['coordinator_role'], '3-1')
            self.assertEqual(info['default_role'], expected)
            self.assertEqual(info['sticky_role_id'], sticky)
            self.assertEqual(info['sticky_role_mention'], mention or sticky)

    def run_turn(self, prompt, expected_roles, *, executor=None, initial_role=None,
                 expected_outcome='completed', scheduled=False, **options):
        entries = teams.list_ledger_entries(self.sid)
        before_seq = entries[-1]['seq'] if entries else 0
        worker = Mock(side_effect=executor) if executor else Mock(return_value=('已答复。', None))

        def run_inline(*, target, **_):
            def start():
                if initial_role is not None:
                    self.assertEqual(self.state()['inflight_checkpoint']['dynamic_resume_role_id'], initial_role)
                target()
            return Mock(start=start)

        thread_api = Mock(wraps=threading)
        thread_api.Thread.side_effect = run_inline
        with patch.object(orchestrator, 'threading', thread_api):
            if scheduled:
                engine = ScheduleEngine(self.board)
                start = orchestrator.start_team_turn
                with patch.object(engine, '_metadata'), patch.object(
                    orchestrator, 'start_team_turn',
                    side_effect=lambda *args, **kwargs: start(*args, worker_executor=worker, **kwargs),
                ):
                    self.assertTrue(engine._start_team(
                        SimpleNamespace(cancel=threading.Event(), job={'job_kind': 'reminder'}),
                        self.sid, prompt, 'schedule_watch_test',
                        {'kind': 'async_watch', 'prompt': prompt}, prompt,
                    ))
            else:
                orchestrator.start_team_turn(self.board, self.sid, prompt=prompt, worker_executor=worker, **options)
        state = self.state()
        self.assertEqual(state['last_turn_outcome'], expected_outcome, state.get('last_error'))
        self.assertEqual([call.args[0]['id'] for call in worker.call_args_list], expected_roles)
        return [e for e in teams.list_ledger_entries(self.sid, after_seq=before_seq) if e['entry_kind'] == 'role_reply']


class TeamStickyMentionTests(TeamTurnSandbox, unittest.TestCase):
    def test_enabled_default_review_does_not_pin_clean_nonproposal_turns(self):
        for source in (None, 'auto_escalation'):
            for prompt in ('完成本轮收口', '现在状态如何', '按照这个方案落地'):
                with self.subTest(source=source, prompt=prompt):
                    teams.update_team_state(self.sid, sticky_role_id='3-1', sticky_role_source=source,
                                            last_turn_was_proposal=False)
                    with patch.dict('os.environ', TOWER_PROPOSAL_REVIEW_ENABLED='1'), \
                            patch.object(proposal_review, 'resolve_proposal_review_target', return_value={'host': 'codex'}), \
                            patch.object(proposal_review, 'evaluate_proposal',
                                         return_value={'status': 'passed', 'verdict': 'PASS'}) as evaluate:
                        replies = self.run_turn(prompt, ['3-1'], initial_role='3-1',
                                                executor=lambda *args: ('本轮核查完成，结果已确认。', None))
                    evaluate.assert_called_once()
                    self.assertEqual(replies[-1]['meta']['proposal_review']['trigger_reason'], 'default_proposal_review')
                    self.assertFalse(self.state().get('last_turn_was_proposal'))
                    self.assertIsNone(self.state().get('sticky_role_source'))
                    self.check_public_default('2-2')

    def test_explicit_no_proposal_declaration_prevents_planning_prompt_stickiness(self):
        teams.update_team_state(self.sid, sticky_role_id='3-1', sticky_role_source='auto_escalation')
        with patch.dict('os.environ', TOWER_PROPOSAL_REVIEW_ENABLED='1'), \
                patch.object(proposal_review, 'resolve_proposal_review_target', return_value={'host': 'codex'}), \
                patch.object(proposal_review, 'evaluate_proposal') as evaluate:
            self.run_turn('梳理下一步方案', ['3-1'], initial_role='3-1',
                          executor=lambda *args: ('仅汇报已核实状态。<tower-no-proposal/>', None))
        evaluate.assert_not_called()
        self.assertFalse(self.state().get('last_turn_was_proposal'))
        self.check_public_default('2-2')

    def test_structured_spec_pins_owner_even_when_proposal_review_is_disabled(self):
        teams.update_team_state(self.sid, sticky_role_id='3-1', sticky_role_source='auto_escalation')
        with patch.dict('os.environ', TOWER_PROPOSAL_REVIEW_ENABLED='0'), \
                patch.object(proposal_review, 'evaluate_proposal') as evaluate:
            self.run_turn('完成本轮收口', ['3-1'], initial_role='3-1',
                          executor=lambda *args: ('下一步待确认。<tower-spec>拆分执行与验收</tower-spec>', None))
        evaluate.assert_not_called()
        self.assertTrue(self.state()['last_turn_was_proposal'])
        self.assertEqual(self.state()['sticky_role_source'], 'proposal')
        self.check_public_default('3-1', '3-1')

    def test_proposal_then_implementation_keeps_owner_until_clean_delivery(self):
        def proposal(role, prompt, instruction):
            if role['id'] == '2-2':
                return '<tower-delegate to="3-1" escalate="true">拟定方案</tower-delegate>', None
            return '建议分开执行与验收，等待用户确认。<tower-design-confirm/>', None
        with patch.dict('os.environ', TOWER_PROPOSAL_REVIEW_ENABLED='1'), \
                patch.object(proposal_review, 'resolve_proposal_review_target', return_value={'host': 'codex'}), \
                patch.object(proposal_review, 'evaluate_proposal', return_value={'status': 'passed', 'verdict': 'PASS'}):
            self.run_turn('梳理接口方案', ['2-2', '3-1'], executor=proposal)
        self.check_public_default('3-1', '3-1')
        self.assertEqual(self.state()['sticky_role_source'], 'proposal')
        self.assertTrue(self.state()['last_turn_was_proposal'])
        self.run_turn('按照这个方案落地', ['3-1'], initial_role='3-1')
        self.check_public_default('2-2')
        self.assertIsNone(self.state()['sticky_role_source'])
        self.run_turn('现在状态如何', ['2-2'], initial_role='2-2')

    def test_reviewed_untagged_proposal_pins_owner(self):
        teams.update_team_state(self.sid, sticky_role_id='3-1', sticky_role_source='auto_escalation')
        with patch.dict('os.environ', TOWER_PROPOSAL_REVIEW_ENABLED='1'), \
                patch.object(proposal_review, 'resolve_proposal_review_target', return_value={'host': 'codex'}), \
                patch.object(proposal_review, 'evaluate_proposal', return_value={'status': 'passed', 'verdict': 'PASS'}):
            self.run_turn('梳理下一步方案', ['3-1'], initial_role='3-1',
                          executor=lambda *args: ('建议先拆开任务状态，再逐步验证。', None))
        self.assertTrue(self.state()['last_turn_was_proposal'])
        self.assertEqual(self.state()['last_design_coordinator_role_id'], '3-1')
        self.assertEqual(self.state()['sticky_role_source'], 'proposal')

    def test_paused_and_awaiting_async_keep_automatic_sticky_owner(self):
        for outcome in ('paused_checkpoint', 'awaiting_async', 'failed', 'stopped'):
            with self.subTest(outcome=outcome):
                teams.update_team_state(self.sid, status='idle', manual_stop_active=False,
                    sticky_role_id='3-1', sticky_role_source='auto_escalation')
                with patch.object(orchestrator, '_run_dynamic_flow', return_value=outcome):
                    self.run_turn('继续处理', [], initial_role='3-1', expected_outcome=outcome)
                self.check_public_default('3-1', '3-1')
                self.assertEqual(self.state()['sticky_role_source'], 'auto_escalation')

    def test_waiting_deploy_keeps_owner_and_post_deploy_settlement_releases_it(self):
        teams.update_team_state(self.sid, sticky_role_id='3-1', sticky_role_source='auto_escalation')
        with patch.object(worktree, 'prepare_post_deploy_report_wait', return_value=True):
            self.run_turn('完成当前任务', ['3-1'], initial_role='3-1')
        self.check_public_default('3-1', '3-1')
        with patch.object(worktree, 'finish_post_deploy_report'):
            self.run_turn('部署验收回执', ['3-1'],
                user_meta={'internal_worktree_task': 'post_deploy_report'}, record_user_entry=False)
        self.check_public_default('2-2')

    def test_legacy_unsourced_architect_owner_releases_after_clean_settlement(self):
        teams.update_team_state(self.sid, sticky_role_id='3-1', sticky_role_source=None)
        self.run_turn('完成本轮收口', ['3-1'], initial_role='3-1')
        self.check_public_default('2-2')

    def test_automatic_updates_do_not_replace_user_mention_and_release_boundaries(self):
        explicit = {'sticky_role_id': '2-1', 'sticky_role_source': 'user_mention'}
        self.assertEqual(orchestrator._automatic_sticky_updates(explicit, '3-1', 'auto_escalation'), {})
        self.assertEqual(orchestrator._release_completed_sticky_role(self.cfg, explicit, outcome='completed'), {})
        automatic = {'sticky_role_id': '3-1', 'sticky_role_source': 'auto_escalation'}
        for flags in ({'waiting_for_deploy': True}, {'is_worktree_conflict': True}, {'internal_repair': True}):
            self.assertEqual(orchestrator._release_completed_sticky_role(self.cfg, automatic,
                outcome='completed', **flags), {})
        self.assertEqual(orchestrator._release_completed_sticky_role(dict(self.cfg, mode='pipeline'),
            automatic, outcome='completed'), {})
        self.assertEqual(orchestrator._release_completed_sticky_role(self.cfg,
            dict(automatic, last_turn_was_proposal=True), outcome='completed'), {})

    def test_manual_switch_persists_until_user_mentions_entry_again(self):
        for prompt, target, sticky in (
            ('请解释配置。', '2-2', None),
            ('@3-1 请解释接口。', '3-1', '3-1'),
            ('请补充一个例子。', '3-1', '3-1'),
            ('@2-2 请解释字段。', '2-2', None),
            ('请解释参数。', '2-2', None),
        ):
            with self.subTest(prompt=prompt):
                self.run_turn(prompt, [target], initial_role=target)
                self.check_public_default(target, sticky)
                self.assertEqual(self.state().get('sticky_role_source'), 'user_mention' if sticky else None)

    def test_sticky_non_controller_reply_is_final_and_reuses_its_worker(self):
        worker_sid = '57c6999d-b166-4bdf-bc44-c079b8cf1021'

        def executor(role, prompt, instruction):
            return '写入角色的最终答复。', worker_sid

        self.run_turn('@2-1 请解释接口。', ['2-1'], executor=executor)
        replies = self.run_turn('请补充一个例子。', ['2-1'], initial_role='2-1', executor=executor)
        self.assertEqual(len(replies), 1)
        self.assertFalse(replies[0]['meta']['is_intermediate'])
        self.assertFalse(replies[0]['meta']['is_coordinator'])
        self.assertFalse(replies[0]['meta'].get('session_rotated', False))
        self.assertEqual(teams.get_team_session(self.sid)['workers']['2-1']['worker_session_id'], worker_sid)

    def test_active_escalation_releases_after_clean_task_completion(self):
        def executor(role, prompt, instruction):
            if role['id'] == '2-2':
                return '<tower-delegate to="3-1" escalate="true">进一步解释接口</tower-delegate>', None
            return '架构师答复。', None

        self.run_turn('如何理解这个接口？', ['2-2', '3-1'], executor=executor)
        self.check_public_default('2-2')
        self.run_turn('还有哪些参数？', ['2-2'], initial_role='2-2')
        self.run_turn('异步守望已触发，请处理外部结果。', ['2-2'], initial_role='2-2', scheduled=True)
        self.run_turn('@2-2 回到首接。', ['2-2'], initial_role='2-2')
        self.check_public_default('2-2')
        self.run_turn('这个参数怎么设置？', ['2-2'], initial_role='2-2')

    def test_mechanical_escalation_releases_after_clean_completion(self):
        def executor(role, prompt, instruction):
            if role['id'] == '2-2':
                return '<tower-spec>一线草稿</tower-spec>', None
            return '架构师完成对现状的核对。', None

        self.run_turn('解释接口当前状态。', ['2-2', '3-1'], executor=executor)
        self.check_public_default('2-2')
        self.run_turn('继续说明取舍。', ['2-2'], initial_role='2-2')
        self.run_turn('@2-2 进入快答。', ['2-2'], initial_role='2-2')
        self.check_public_default('2-2')

    def test_legacy_proposal_owner_is_promoted_before_proposal_fields_are_cleared(self):
        teams.update_team_state(self.sid, last_turn_was_proposal=True, last_design_coordinator_role_id='3-1')
        self.run_turn('1、2都采纳', ['3-1'], initial_role='3-1')
        self.check_public_default('2-2')
        self.assertFalse(self.state()['last_turn_was_proposal'])
        self.assertIsNone(self.state()['last_design_coordinator_role_id'])

    def test_quoted_mention_keeps_reference_context(self):
        display = '@3-1 请解释上一条结论。'
        quote = {'role': 'assistant', 'text': '上一条结论是接口需要兼容旧字段。'}
        wrapped = quoted_followup(display, quote).strip()

        def executor(role, prompt, instruction):
            self.assertIn(quote['text'], instruction)
            return '以下是兼容旧字段的理由。', None

        self.run_turn(wrapped, ['3-1'], initial_role='3-1', executor=executor, display_text=display, quote=quote)
        self.check_public_default('3-1', '3-1')
        self.run_turn('这个字段有哪些取值？', ['3-1'])

    def test_manual_followup_after_stop_follows_and_can_change_sticky_role(self):
        self.run_turn('@3-1 请解释接口。', ['3-1'])
        teams.update_team_state(self.sid, record_manual_stop=True, status='idle', last_turn_outcome='stopped')
        for index, (prompt, target) in enumerate((('任务进展如何了？', '3-1'), ('@2-1 停在哪里了？', '2-1'), ('为什么停了？', '2-1'))):
            with self.subTest(prompt=prompt):
                def executor(role, full_prompt, instruction):
                    self.assertNotEqual(role['permission_mode'], 'read_only')
                    self.assertFalse(self.state()['manual_stop_active'])
                    notice = '上下文提示：上一轮曾被用户手动停止'
                    self.assertEqual(notice in full_prompt, index == 0)
                    return '已说明当前状态。', None

                replies = self.run_turn(prompt, [target], initial_role=target, executor=executor)
                self.assertNotEqual(replies[0]['meta']['permission_mode'], 'read_only')
                self.assertFalse(replies[0]['meta']['is_intermediate'])
                self.assertFalse(self.state()['manual_stop_active'])
                self.check_public_default(target, target)

    def test_first_manual_followup_can_directly_target_a_non_controller(self):
        teams.update_team_state(self.sid, record_manual_stop=True, status='stopped', last_turn_outcome='stopped')

        def executor(role, full_prompt, instruction):
            self.assertEqual(role['id'], '2-1')
            self.assertNotEqual(role['permission_mode'], 'read_only')
            self.assertFalse(self.state()['manual_stop_active'])
            self.assertEqual(self.state()['post_stop_turn'], 'followup')
            self.assertIn('上下文提示：上一轮曾被用户手动停止', full_prompt)
            return '已说明停止原因。', None

        self.run_turn('@2-1 为什么停了？', ['2-1'], initial_role='2-1', executor=executor)
        self.assertIsNone(self.state()['post_stop_turn'])
        self.check_public_default('2-1', '2-1')

    def test_internal_repair_keeps_sticky_role_and_uses_a_controller(self):
        for sticky, target in (('2-1', '2-2'), ('3-1', '3-1')):
            self.run_turn(f'@{sticky} 请解释接口。', [sticky])
            for flag in ({'internal_worktree_task': 'resolve_conflict'}, {'gate_rework': True}, {'async_review_fix': True}):
                with self.subTest(sticky=sticky, flag=flag):
                    self.run_turn('请处理内部修复。', [target], user_meta=flag, initial_role=target)
                    self.check_public_default(sticky, sticky)

    def test_internal_mentions_and_resume_do_not_replace_sticky_role(self):
        self.run_turn('@2-1 请解释接口。', ['2-1'])
        for options, target in (
            ({'record_user_entry': False}, '2-2'),
            ({'user_meta': {'internal_worktree_task': 'post_deploy_continue'}}, '2-2'),
            ({'user_meta': {'internal_worktree_task': 'resolve_conflict'}}, '2-2'),
            ({'user_meta': {'gate_rework': True}}, '2-2'),
            ({'user_meta': {'async_review_fix': True}}, '2-2'),
            ({'request_id': 'workflow_sticky_test'}, '3-1'),
        ):
            with self.subTest(options=options):
                self.run_turn('@2-2 请处理内部任务。', [target], initial_role=target, **options)
                self.check_public_default('2-1', '2-1')
        self.run_turn(
            '@2-2 请接续该回合。', ['3-1'], resume_checkpoint=True, initial_role='3-1',
            override_checkpoint={'dynamic_resume_role_id': '3-1', 'pending_instruction': '恢复内部任务。'},
        )
        self.check_public_default('2-1', '2-1')

    def test_system_and_internal_turns_do_not_parse_manual_mentions(self):
        preset = teams.tiered_dev_preset()
        junior = next(dict(r, enabled=True) for r in preset['roles'] if r['id'] == '1-2')
        teams.update_team_session_config(self.sid, dict(self.cfg, roles=[*self.cfg['roles'], junior]))
        teams.update_team_state(self.sid, sticky_role_id='2-1')
        cases = [
            *[(kind, {'system_trigger': {'kind': kind}}) for kind in ('async_watch', 'schedule', 'schedule_new')],
            *[(kind, {'user_meta': {'internal_worktree_task': kind}}) for kind in ('post_deploy_continue', 'resolve_conflict')],
            *[(kind, {'user_meta': {kind: True}}) for kind in ('gate_rework', 'async_review_fix')],
        ]
        run_flow = orchestrator._run_dynamic_flow
        for index, (kind, options) in enumerate(cases):
            mention = '1-2' if index % 2 == 0 else '2-1'

            def check_routing(*args, **kwargs):
                parse.assert_not_called()
                return run_flow(*args, **kwargs)

            with (self.subTest(kind=kind),
                  patch.object(teams, 'parse_user_mention', wraps=teams.parse_user_mention) as parse,
                  patch.object(orchestrator, '_record_team_goal_message') as record_goal,
                  patch.object(teams, 'parse_prompt_role_assignments', wraps=teams.parse_prompt_role_assignments) as assignments,
                  patch.object(orchestrator, '_run_dynamic_flow', side_effect=check_routing) as flow):
                replies = self.run_turn(f'处理回执后让 @{mention} 继续核查。', ['2-2'], initial_role='2-2', **options)
                parse.assert_not_called()
                record_goal.assert_not_called()
                self.assertEqual(assignments.call_count, int(kind == 'schedule_new'))
                self.assertFalse(flow.call_args.kwargs['direct_mention'])
                self.assertFalse(replies[-1]['meta']['is_intermediate'])
                self.check_public_default('2-1', '2-1')

    def test_manual_retry_routes_the_mention_without_changing_the_sticky_role(self):
        self.run_turn('@3-1 请解释接口。', ['3-1'])
        with patch.object(orchestrator, '_run_dynamic_flow', wraps=orchestrator._run_dynamic_flow) as flow:
            replies = self.run_turn('@2-1 重试答复。', ['2-1'], initial_role='2-1', record_user_entry=False)
        self.assertTrue(flow.call_args.kwargs['direct_mention'])
        self.assertFalse(replies[-1]['meta']['is_intermediate'])
        self.check_public_default('3-1', '3-1')

    def test_legacy_steward_sticky_is_hidden_and_cleared_on_manual_followup(self):
        self.assertEqual(teams.normalize_sticky_role_source('steward_handoff'), 'steward_handoff')
        teams.update_team_state(self.sid, sticky_role_id='2-1', sticky_role_source='steward_handoff')
        state = self.state()
        self.assertIsNone(teams.sticky_role_id(self.cfg, state))
        self.assertEqual(teams.resolve_default_role_id(self.cfg, state), '2-2')
        self.check_public_default('2-2')

        proposal = dict(state, last_turn_was_proposal=True, last_design_coordinator_role_id='3-1')
        for legacy_id in ('2-1', '2-2'):
            self.assertEqual(teams.resolve_default_role_id(
                self.cfg, dict(proposal, sticky_role_id=legacy_id)), '3-1')

        with patch.object(orchestrator, '_run_dynamic_flow', wraps=orchestrator._run_dynamic_flow) as flow:
            self.run_turn('请补充一个例子。', ['2-2'], initial_role='2-2')
        self.assertFalse(flow.call_args.kwargs['direct_mention'])
        self.assertIsNone(self.state()['sticky_role_id'])
        self.assertIsNone(self.state()['sticky_role_source'])

    def test_active_steward_does_not_override_display_or_manual_followup(self):
        for user_lock, expected in ((None, '2-2'), ('3-1', '3-1')):
            with self.subTest(user_lock=user_lock):
                source = 'user_mention' if user_lock else None
                teams.update_team_state(
                    self.sid, sticky_role_id=user_lock, sticky_role_source=source,
                    execution_steward={'active': True, 'role_id': '2-1'},
                )
                self.check_public_default(expected, user_lock)
                self.assertEqual(teams.resolve_active_controller_state(self.cfg, self.state()), ('2-1', False))
                self.run_turn('请补充一个例子。', [expected], initial_role=expected)
                self.check_public_default(expected, user_lock)
                self.assertIsNone(self.state()['execution_steward'])
                self.assertEqual(self.state()['sticky_role_source'], source)

    def test_running_checkpoint_and_escalation_take_precedence_over_steward(self):
        state = dict(status='running', execution_steward={'active': True, 'role_id': '2-1'})
        checkpoint = dict(state, inflight_checkpoint={'dynamic_coordinator_role_id': '3-1'})
        self.assertEqual(teams.resolve_active_controller_state(self.cfg, checkpoint), ('3-1', True))
        escalated = dict(state, inflight_checkpoint={'escalated_to_coordinator': True})
        self.assertEqual(teams.resolve_active_controller_state(self.cfg, escalated), ('3-1', True))

    def test_config_changes_clear_only_invalid_execution_stewards(self):
        steward = {'active': True, 'role_id': '2-1'}
        for configure in (teams.enable_team_session, teams.update_team_session_config):
            for change in ('pipeline', 'disable_role', 'delete_role', 'disable_steward'):
                with self.subTest(configure=configure.__name__, change=change):
                    configure(self.sid, self.cfg)
                    teams.update_team_state(self.sid, execution_steward=steward)
                    configure(self.sid, self.cfg)
                    saved = self.state()
                    self.assertEqual(saved['execution_steward'], steward)

                    cfg = deepcopy(self.cfg)
                    if change == 'pipeline':
                        cfg['mode'] = 'pipeline'
                    elif change == 'disable_role':
                        cfg['roles'][-1]['enabled'] = False
                    elif change == 'delete_role':
                        cfg['roles'].pop()
                    else:
                        cfg['execution_steward_enabled'] = False
                    configure(self.sid, cfg)
                    info = teams.get_team_session(self.sid)
                    self.assertIsNone(teams.active_execution_steward(info['config'], saved))
                    self.assertIsNone(info['state']['execution_steward'])

    def test_disabling_team_clears_execution_steward(self):
        teams.update_team_state(self.sid, execution_steward={'active': True, 'role_id': '2-1'})
        self.assertTrue(teams.disable_team_session(self.sid))
        self.assertIsNone(self.state()['execution_steward'])

    def test_config_edits_clear_only_invalid_or_superseded_sticky_roles(self):
        self.run_turn('@2-1 请解释接口。', ['2-1'])
        cfg = deepcopy(self.cfg)
        cfg['roles'][-1]['mention'] = 'engineer'
        teams.update_team_session_config(self.sid, cfg)
        self.check_public_default('engineer', '2-1', mention='engineer')

        for change in ('disable', 'delete', 'change_entry', 'select_sticky_as_entry', 'pipeline'):
            with self.subTest(change=change):
                teams.update_team_session_config(self.sid, self.cfg)
                self.run_turn('@2-1 请解释接口。', ['2-1'])
                cfg = deepcopy(self.cfg)
                if change == 'disable':
                    cfg['roles'][-1]['enabled'] = False
                elif change == 'delete':
                    cfg['roles'].pop()
                elif change == 'change_entry':
                    cfg['entry_role'] = '3-1'
                elif change == 'select_sticky_as_entry':
                    cfg['entry_role'] = '2-1'
                else:
                    cfg['mode'] = 'pipeline'
                teams.update_team_session_config(self.sid, cfg)
                self.assertIsNone(self.state()['sticky_role_id'])
                self.check_public_default(cfg['entry_role'], entry=cfg['entry_role'])

    def test_disabling_and_reenabling_validates_sticky_state(self):
        self.run_turn('@2-1 请解释接口。', ['2-1'])
        self.assertTrue(teams.disable_team_session(self.sid))
        self.assertIsNone(self.state()['sticky_role_id'])
        self.assertIsNone(teams.public_session_info(self.sid))
        teams.enable_team_session(self.sid, self.cfg)
        self.check_public_default('2-2')

        for raw, mode in (('missing-role', 'dynamic'), ('2-2', 'dynamic'), ('2-1', 'pipeline')):
            with self.subTest(raw=raw, mode=mode):
                teams.update_team_state(self.sid, sticky_role_id=raw)
                teams.enable_team_session(self.sid, dict(self.cfg, mode=mode))
                self.assertIsNone(self.state()['sticky_role_id'])
                self.check_public_default('2-2')

    def test_pipeline_mention_does_not_change_later_stage_routing(self):
        teams.update_team_session_config(self.sid, dict(self.cfg, mode='pipeline'))
        self.run_turn('@3-1 请解释接口。', ['3-1'])
        self.check_public_default('2-2')
        self.assertIsNone(self.state()['sticky_role_id'])
        self.run_turn('请按编队顺序处理。', ['2-2', '3-1', '2-1'])

    def test_single_agent_default_entry_preserves_manual_sticky_and_clean_release(self):
        self.cfg = dict(self.cfg, single_agent_default_entry=True, entry_role_pinned=False)
        teams.update_team_session_config(self.sid, self.cfg)
        self.check_public_default('2-2', entry='2-2')
        self.run_turn('请解释当前状态。', ['2-2'], initial_role='2-2')
        self.run_turn('@3-1 请解释接口。', ['3-1'], initial_role='3-1')
        self.check_public_default('3-1', '3-1', entry='2-2')
        self.run_turn('请补充一个例子。', ['3-1'], initial_role='3-1')
        self.check_public_default('3-1', '3-1', entry='2-2')
        self.run_turn('@2-2 回到首接。', ['2-2'], initial_role='2-2')
        self.check_public_default('2-2', entry='2-2')
        teams.update_team_state(self.sid, sticky_role_id='3-1',
                                sticky_role_source='auto_escalation', last_turn_was_proposal=False)
        self.run_turn('完成本轮收口。', ['3-1'], initial_role='3-1',
                      executor=lambda *args: ('已核实完成。<tower-no-proposal/>', None))
        self.check_public_default('2-2', entry='2-2')
        self.assertIsNone(self.state().get('sticky_role_source'))
        self.run_turn('现在状态如何？', ['2-2'], initial_role='2-2')
