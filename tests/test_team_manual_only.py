"""Manual-only roles stay visible to users and isolated from autonomous routing."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import team_orchestrator as orchestrator, teams
from tatai.core.orchestration import runtime_bridge as bridge
from tests.test_team_sticky_mention import TeamTurnSandbox


class ManualOnlyRoutingTests(TeamTurnSandbox, unittest.TestCase):
    def setUp(self):
        super().setUp()
        company = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')
        self.manual = company['roles'][-1]
        self.cfg['roles'].append(deepcopy(self.manual))
        self.board.worktree_store = Mock(_read=Mock(return_value=[]))
        teams.enable_team_session(self.sid, self.cfg, virtual_root=True)

    def test_manual_aliases_execute_once_without_sticky_state(self):
        for alias in ('deepseek', '公司合规模型'):
            with self.subTest(alias=alias):
                self.assertEqual(teams.parse_user_mention('@' + alias + ' 请解释配置。',
                                                        teams.active_roles(self.cfg))[0]['id'], 'deepseek')
                with patch.object(teams, 'update_team_state', wraps=teams.update_team_state) as updates:
                    self.run_turn('@' + alias + ' 请解释配置。', ['deepseek'], initial_role='deepseek')
                self.assertFalse(any(call.kwargs.get('sticky_role_id') == 'deepseek' for call in updates.call_args_list))
                self.assertIsNone(self.state().get('sticky_role_id'))
                self.check_public_default('2-2')
                self.run_turn('请补充一个例子。', ['2-2'], initial_role='2-2')
                self.check_public_default('2-2')

    def test_public_roles_keep_manual_flag_in_slim_and_full(self):
        for slim in (True, False):
            info = teams.public_session_info(self.sid, slim=slim)
            manual = next(r for r in info['roles'] if r['id'] == 'deepseek')
            self.assertTrue(manual['manual_only'])
            for role in info['roles'][:-1]:
                self.assertNotIn('manual_only', role)
        self.assertIn(self.manual, teams.active_roles(self.cfg))
        self.assertNotIn(self.manual, teams.delegatable_roles(self.cfg))

    def test_stale_manual_sticky_and_proposal_owner_are_ignored(self):
        for state in ({'sticky_role_id': 'deepseek'}, {'sticky_role_id': '公司合规模型'},
                      {'last_turn_was_proposal': True, 'last_design_coordinator_role_id': 'deepseek'}):
            with self.subTest(state=state):
                self.assertIsNone(teams.sticky_role_id(self.cfg, state))
                self.assertEqual(teams.resolve_default_role_id(self.cfg, state), '2-2')
                teams.update_team_state(self.sid, **state)
                self.run_turn('请解释配置。', ['2-2'])
        teams.update_team_state(self.sid, sticky_role_id=None)
        self.run_turn('@3-1 请解释配置。', ['3-1'])
        self.run_turn('@deepseek 请解释配置。', ['deepseek'])
        self.assertEqual(self.state()['sticky_role_id'], '3-1')

    def test_prompt_roster_hides_manual_role_from_other_members_but_not_itself(self):
        for role in self.cfg['roles']:
            prompt, _ = teams.build_worker_prompt_with_delta(
                self.sid, self.cfg, role, '请解释配置。', allow_delegation=True,
                is_coordinator=role['id'] == '3-1', user_goal='请解释配置。',
                role_mandates={'deepseek': '禁止自动派单'})
            if role['id'] == 'deepseek':
                self.assertIn('@deepseek', prompt)
            else:
                self.assertNotIn('@deepseek', prompt)
                self.assertNotIn('公司合规模型', prompt)

    def test_text_dispatch_by_id_and_name_is_rejected_with_diagnostic(self):
        for alias in ('deepseek', '@deepseek', '公司合规模型'):
            with self.subTest(alias=alias):
                accepted, diagnostics = teams.parse_delegations_with_diagnostics(
                    '\n<tower-delegate to="' + alias + '">分析</tower-delegate>', self.cfg['roles'])
                self.assertEqual(accepted, [])
                self.assertEqual(diagnostics, [dict(code='manual_only_role', line=2,
                    reason='角色 @deepseek 仅限用户手动 @ 触发，禁止自动委派')])
        accepted, diagnostics = teams.parse_delegations_with_diagnostics(
            '<tower-delegate to="2-1">分析</tower-delegate>', self.cfg['roles'])
        self.assertEqual(accepted[0][0]['id'], '2-1')
        self.assertEqual(diagnostics, [])

    def test_default_pipeline_skips_manual_role_but_explicit_user_plan_can_include_it(self):
        stages = orchestrator._resolve_stage_plan(self.cfg['roles'])
        self.assertNotIn('deepseek', [s['role']['id'] for s in stages])
        stages = orchestrator._resolve_stage_plan(self.cfg['roles'], [{'role_id': 'deepseek'}])
        self.assertEqual([s['role']['id'] for s in stages], ['deepseek'])
        stages = orchestrator._resolve_stage_plan([self.manual])
        self.assertEqual([s['role']['id'] for s in stages], ['deepseek'])
        parsed = teams.parse_prompt_role_assignments('@2-2 负责分析需求', self.cfg['roles'])
        self.assertTrue(parsed['stage_plan'])
        self.assertNotIn('deepseek', [s['role_id'] for s in parsed['stage_plan']])

    def test_bare_manual_names_never_enter_prompt_plan_or_mandates(self):
        for prompt in (
                '1. 先查下 deepseek 模型配置\n2. 让 2-1 修改参数',
                '1. 先查下公司合规模型配置\n2. 让 2-1 修改参数',
                '先查一下 deepseek 上限，再让 2-1 修改配置',
                '先查一下公司合规模型上限，再让 2-1 修改配置'):
            with self.subTest(prompt=prompt):
                parsed = teams.parse_prompt_role_assignments(prompt, self.cfg['roles'])
                self.assertNotIn('deepseek', parsed['role_mandates'])
                self.assertNotIn('deepseek', [s['role_id'] for s in parsed['stage_plan']])

    def test_explicit_manual_names_still_enter_prompt_plan_and_mandates(self):
        for prefix in ('@', '＠'):
            for alias in ('deepseek', '公司合规模型'):
                with self.subTest(prefix=prefix, alias=alias):
                    parsed = teams.parse_prompt_role_assignments(
                        '1. 先让 ' + prefix + alias + ' 查模型配置\n2. 让 2-1 修改参数',
                        self.cfg['roles'])
                    self.assertIn('deepseek', parsed['role_mandates'])
                    self.assertEqual([s['role_id'] for s in parsed['stage_plan']], ['deepseek', '2-1'])

    def test_manual_role_has_no_host_or_model_alias_patterns(self):
        roles = [dict(self.manual, model='gpt-test'),
                 dict(self.cfg['roles'][0], host='claude', model='claude-test')]
        for alias in ('gpt', 'chatgpt', 'codex', 'openai', '@gpt', '＠codex'):
            with self.subTest(alias=alias):
                parsed = teams.parse_prompt_role_assignments(
                    '1. 先让 ' + alias + ' 查模型配置\n2. 让 2-2 修改参数', roles)
                self.assertNotIn('deepseek', parsed['role_mandates'])
                self.assertNotIn('deepseek', [s['role_id'] for s in parsed['stage_plan']])

    def test_structured_mcp_dispatch_is_hard_blocked_by_target_and_fallback(self):
        manual = dict(self.manual, action_mode='code')
        cfg = dict(self.cfg, roles=[manual, dict(self.cfg['roles'][0], action_mode='code')])
        tasks = []
        for index, alias in enumerate(('deepseek', '@deepseek', '公司合规模型', '@公司合规模型', '')):
            tasks.append(dict(id=str(index), target_role=alias, task_kind='code', brief='分析',
                              side_effect_class='local_isolated_write'))
        intent = SimpleNamespace(kind=SimpleNamespace(value='dispatch'), run_id='test-run',
                                 payload=dict(tasks=tasks, task_nodes={str(i): str(i) for i in range(len(tasks))}))
        with patch.object(bridge, '_store', return_value=Mock()), \
                patch.object(bridge.state_machine, 'select_ready_nodes', return_value=[SimpleNamespace(node_id=str(i)) for i in range(len(tasks))]):
            output = bridge.project_control_intents([intent], cfg)
            self.assertEqual(len(output['delegation_diagnostics']), 4)
            self.assertTrue(all(d['reason'] == '角色 @deepseek 仅限用户手动 @ 触发，禁止自动派单'
                                for d in output['delegation_diagnostics']))
            self.assertEqual([d[0]['id'] for d in output['delegations']], ['2-2'])
            self.assertEqual([d['delegation'][0]['id'] for d in output['dag_nodes']], ['2-2'])
            output = bridge.project_control_intents([intent], dict(cfg, roles=[manual]))
            self.assertEqual(output['delegations'], [])
            self.assertEqual(output['dag_nodes'], [])
            self.assertEqual(len(output['delegation_diagnostics']), 5)

    def test_quota_fallback_never_uses_manual_twin_configuration(self):
        role = dict(self.cfg['roles'][0], host='claude', level='2-1')
        twin = dict(self.manual, host='codex', level='2-1', id=role['id'] + '-codex')
        cfg = dict(self.cfg, roles=[role, twin])
        with patch.object(orchestrator, 'host_quota_exhausted', side_effect=lambda host, now=None: host != 'codex'):
            fallback = orchestrator._quota_fallback_role(cfg, role)
        self.assertEqual(fallback['host'], 'codex')
        self.assertEqual(fallback['model'], '')
        self.assertNotEqual(fallback['model'], twin['model'])

    def test_aiden_model_catalog_exposes_max_effort_without_network(self):
        app = orchestrator.app_server_bridge
        with patch.object(app, '_read_aiden_gw_config', return_value='http://mock'), \
                patch.dict(app._AIDEN_MODEL_CACHE, dict(ts=time.time(), models=[dict(id='ark-deepseek-v4.1-flash-1214')])):
            catalog = app.aiden_gateway_models()
        self.assertEqual(catalog[0]['efforts'], ['low', 'medium', 'high', 'xhigh', 'max'])

    def test_compact_controller_prompt_hides_manual_mandates(self):
        controller = self.cfg['roles'][1]
        from tatai.core.orchestration import policy
        with patch.object(policy, 'build_lifecycle_context', return_value=dict(
                rules_injected=True, rules_version='1', static_rules='', incremental_context='')):
            prompt, _ = teams.build_worker_prompt_with_delta(
                self.sid, self.cfg, controller, '请解释配置。', is_coordinator=True,
                role_mandates={'deepseek': '秘密分工'},
                lifecycle_state=dict(enabled=True, blackboard_text='', blackboard_version=0))
        self.assertNotIn('@deepseek', prompt)
        self.assertNotIn('公司合规模型', prompt)
        self.assertNotIn('秘密分工', prompt)

    def test_manual_proposal_never_promotes_a_sticky_owner(self):
        def worker(role, prompt, instruction):
            return '现状已核对。<tower-design-confirm/>', None
        with patch.object(teams, 'update_team_state', wraps=teams.update_team_state) as updates:
            self.run_turn('@deepseek 请分析配置。', ['deepseek'], executor=worker)
        self.assertFalse(any(call.kwargs.get('sticky_role_id') == 'deepseek' for call in updates.call_args_list))
        self.assertIsNone(teams.sticky_role_id(self.cfg, self.state()))
        self.assertEqual(teams.resolve_default_role_id(self.cfg, self.state()), '2-2')
        self.run_turn('请补充一个例子。', ['2-2'])

    def test_scheduled_and_internal_turns_cannot_dispatch_manual_role(self):
        for options in ({'user_meta': {'gate_rework': True}},
                        {'request_id': 'workflow_manual_only_test'}):
            target = '3-1' if options.get('request_id') else '2-2'
            with self.subTest(options=options):
                self.run_turn('@deepseek 请分析配置。', [target], **options)
        self.run_turn('@deepseek 请分析配置。', ['2-2'], scheduled=True)

    def test_automatic_controller_recovery_excludes_manual_roles_even_if_delegation_enabled(self):
        roles = [dict(self.manual, can_delegate=True), *self.cfg['roles'][:-1]]
        cfg = dict(self.cfg, roles=roles)
        state = dict(status='running', inflight_checkpoint=dict(dynamic_resume_role_id='deepseek'))
        self.assertEqual(teams.resolve_active_controller_state(cfg, state), ('2-2', False))
        resolved = orchestrator._resolve_dynamic_turn_entry(cfg, {}, system_trigger=dict(
            kind='async_watch', team_controller_role_id='deepseek'))
        self.assertEqual(resolved, ('2-2', False))

    def test_human_retry_can_repeat_manual_target_without_creating_sticky_state(self):
        self.run_turn('@deepseek 请分析配置。', ['deepseek'])
        self.run_turn('@deepseek 请重试答复。', ['deepseek'], record_user_entry=False)
        self.assertIsNone(self.state().get('sticky_role_id'))
        self.run_turn('请补充一个例子。', ['2-2'])
