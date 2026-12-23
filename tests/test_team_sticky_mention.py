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
from tatai.core import team_orchestrator as orchestrator, teams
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
        self.addCleanup(teams._invalidate_cache)
        patches.enter_context(patch.object(orchestrator, '_dispatch_next_team_followup'))
        patches.enter_context(patch.object(orchestrator, 'persist_observed'))
        patches.enter_context(patch.object(worktree, 'dispatch_ready_worktree_auto_merges'))
        preset = teams.tiered_dev_preset()
        roles = {role['id']: role for role in preset['roles']}
        self.cfg = dict(
            preset, id='sticky-test', mode='dynamic', entry_role='2-2', coordinator_role='3-1',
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

    def test_active_escalation_persists_for_followups_and_scheduled_wake_until_explicit_reset(self):
        def executor(role, prompt, instruction):
            if role['id'] == '2-2':
                return '<tower-delegate to="3-1" escalate="true">进一步解释接口</tower-delegate>', None
            return '架构师答复。', None

        self.run_turn('如何理解这个接口？', ['2-2', '3-1'], executor=executor)
        self.check_public_default('3-1', '3-1')
        self.run_turn('还有哪些参数？', ['3-1'], initial_role='3-1')
        self.run_turn('异步守望已触发，请处理外部结果。', ['3-1'], initial_role='3-1', scheduled=True)
        self.run_turn('@2-2 回到首接。', ['2-2'], initial_role='2-2')
        self.check_public_default('2-2')
        self.run_turn('这个参数怎么设置？', ['2-2'], initial_role='2-2')

    def test_mechanical_escalation_persists_for_followups_and_can_be_reset(self):
        def executor(role, prompt, instruction):
            if role['id'] == '2-2':
                return '<tower-spec>一线草稿</tower-spec>', None
            return '架构师完成对现状的核对。', None

        self.run_turn('梳理接口改造。', ['2-2', '3-1'], executor=executor)
        self.check_public_default('3-1', '3-1')
        self.run_turn('继续说明取舍。', ['3-1'], initial_role='3-1')
        self.run_turn('@2-2 进入快答。', ['2-2'], initial_role='2-2')
        self.check_public_default('2-2')

    def test_legacy_proposal_owner_is_promoted_before_proposal_fields_are_cleared(self):
        teams.update_team_state(self.sid, last_turn_was_proposal=True, last_design_coordinator_role_id='3-1')
        self.run_turn('1、2都采纳', ['3-1'], initial_role='3-1')
        self.check_public_default('3-1', '3-1')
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
