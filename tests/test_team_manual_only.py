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
        self.cfg['entry_role_pinned'] = True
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

    def test_structured_verify_commands_do_not_bypass_manual_only_dispatch_guard(self):
        for alias in ('deepseek', '@deepseek', '公司合规模型'):
            with self.subTest(alias=alias):
                accepted, diagnostics = teams.parse_delegations_with_diagnostics(
                    f'<tower-delegate to="{alias}" verify_cmd="make test-py T=tests.test_team_levels '
                    ';; git diff --check">实现并自测</tower-delegate>',
                    self.cfg['roles'], include_parallel=True,
                )
                self.assertEqual(accepted, [])
                self.assertEqual(diagnostics[0]['code'], 'manual_only_role')
        accepted, diagnostics = teams.parse_delegations_with_diagnostics(
            '<tower-delegate to="2-1" verify_cmd="make test-py T=tests.test_team_levels '
            ';; git diff --check">实现并自测</tower-delegate>', self.cfg['roles'], include_parallel=True,
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(accepted[0][-1]['verify_commands'],
                         ['make test-py T=tests.test_team_levels', 'git diff --check'])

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


class SingleAgentEntryTests(unittest.TestCase):
    def config(self):
        return teams.validate_team_config(dict(id='generic', mode='dynamic',
            coordinator_role='boss', entry_role='triage', roles=[
                dict(id='boss', mention='boss', host='claude', harness='cli', model='claude-opus', level='3-1', permission_mode='write'),
                dict(id='triage', mention='triage', host='claude', harness='cli', model='claude-sonnet', level='2-2', permission_mode='read_only'),
                dict(id='builder', mention='builder', host='codex', harness='cli', model='aiu-gpt-6.1-sol', level='2-1', permission_mode='write'),
                dict(id='junior', mention='junior', host='codex', harness='cli', model='gpt-6.1-sol', level='1-2', permission_mode='write')]))

    def test_generic_entry_and_opt_out(self):
        cfg = self.config()
        self.assertEqual(teams.resolve_single_agent_entry_role(cfg)['id'], 'triage')
        self.assertEqual(teams.entry_role_id(cfg), 'triage')
        self.assertFalse(teams.is_independent_single_agent_entry(cfg, 'triage'))
        cfg['entry_role'] = 'builder'
        self.assertEqual(teams.resolve_single_agent_entry_role(cfg)['id'], 'builder')
        self.assertEqual(teams.entry_role_id(cfg), 'builder')
        self.assertFalse(cfg['roles'][2]['can_delegate'])
        self.assertFalse(teams.resolve_single_agent_entry_role(cfg)['can_delegate'])
        self.assertTrue(teams.is_independent_single_agent_entry(cfg, 'builder'))
        self.assertEqual(teams.resolve_default_role_id(cfg), 'builder')
        self.assertEqual(teams.resolve_active_controller_state(cfg, {})[0], 'builder')
        for options in ({'single_agent_default_entry': False}, {'entry_role_pinned': True}, {'mode': 'pipeline'}):
            updated = dict(cfg, **options)
            self.assertEqual(teams.entry_role_id(updated), 'builder')
            self.assertEqual(teams.is_independent_single_agent_entry(updated, 'builder'),
                             options == {'entry_role_pinned': True})
        for restriction in ({'manual_only': True}, {'review_gate': True}, {'permission_mode': 'read_only'}):
            restricted = deepcopy(cfg)
            restricted['roles'][2].update(restriction)
            self.assertEqual(teams.entry_role_id(restricted), 'builder')
            self.assertFalse(teams.is_independent_single_agent_entry(restricted, 'builder'))
        cfg['roles'][2]['enabled'] = False
        cfg['roles'][3]['manual_only'] = True
        self.assertEqual(teams.entry_role_id(cfg), 'boss')
        self.assertEqual(teams.resolve_single_agent_entry_role(cfg)['id'], 'boss')
        cfg['roles'][0]['enabled'] = False
        self.assertIsNone(teams.resolve_single_agent_entry_role(cfg))
        self.assertIsNone(teams.resolve_single_agent_entry_role(None))

    def test_dynamic_presets_and_prompt_preservation(self):
        for cfg in teams.default_seed_presets():
            if cfg['id'] in ('tiered-dev', 'tiered-dev-company', 'tiered-dev-claude'):
                self.assertEqual(cfg['entry_role'], '2-2')
                self.assertEqual(teams.entry_role_id(dict(cfg, single_agent_default_entry=False)), '2-2')
                self.assertEqual(teams.entry_role_id(cfg), '2-2')
                self.assertEqual(teams.resolve_default_role_id(cfg), '2-2')
                self.assertTrue(teams.is_independent_single_agent_entry(cfg, '2-2'))
                self.assertFalse(teams.is_independent_single_agent_entry(
                    dict(cfg, single_agent_default_entry=False), '2-2'))
                self.assertEqual(teams.resolve_execution_steward_role(cfg, '3-1')['id'], '2-1')
                self.assertEqual(cfg['native_readonly_subagent_hosts'], [])
        cfg = self.config()
        original = deepcopy(cfg)
        teams.resolve_single_agent_entry_role(cfg)
        self.assertEqual(cfg, original)

    def test_explicit_coordinator_entry_is_respected_without_pin(self):
        configs = [self.config()] + [cfg for cfg in teams.default_seed_presets()
            if cfg['id'] in ('tiered-dev', 'tiered-dev-company', 'tiered-dev-claude')]
        for cfg in configs:
            coord_id = teams.coordinator_role_id(cfg)
            explicit = dict(cfg, entry_role=coord_id, single_agent_default_entry=True)
            explicit.pop('entry_role_pinned', None)
            original = deepcopy(explicit)
            with self.subTest(preset=cfg['id']):
                self.assertEqual(teams.entry_role_id(explicit), coord_id)
                self.assertFalse(teams.is_independent_single_agent_entry(explicit, coord_id))
                self.assertEqual(explicit, original)
        implicit = self.config()
        implicit.pop('entry_role')
        self.assertEqual(teams.entry_role_id(implicit), 'boss')
        self.assertEqual(teams.resolve_single_agent_entry_role(implicit)['id'], 'boss')
        self.assertEqual(teams.entry_role_id(dict(implicit, entry_role='missing')), 'boss')

    def test_policy_normalization_and_archive_permissions(self):
        cfg = self.config()
        cfg['entry_role'] = 'builder'
        for value, expected in ((-3, 0), (8, 2), ('1', 1), ('bad', 2)):
            normalized = teams.validate_team_config(dict(cfg, chunk_self_repair_max_rounds=value,
                native_readonly_subagent_hosts=['Codex', ' codex ', '', None, 'CLAUDE']))
            self.assertEqual(normalized['chunk_self_repair_max_rounds'], expected)
            self.assertEqual(normalized['native_readonly_subagent_hosts'], ['codex', 'claude'])
        role = dict(cfg['roles'][2], archive_mode='read_only')
        self.assertEqual(teams.resolve_role_archive_mode(cfg, role, is_root_worker=True), 'coordinator_write')
        self.assertEqual(teams.resolve_role_archive_mode(cfg, role, is_coordinator=True), 'coordinator_write')
        self.assertEqual(teams.resolve_role_archive_mode(cfg, role), 'read_only')
        for explicit in ('disabled', 'skip_context', 'slot_write', 'coordinator_write'):
            for context in ({}, {'is_root_worker': True}, {'is_coordinator': True}):
                with self.subTest(explicit=explicit, context=context):
                    self.assertEqual(teams.resolve_role_archive_mode(cfg, dict(role, archive_mode=explicit), **context), explicit)
        self.assertEqual(teams.resolve_role_archive_mode(cfg, dict(cfg['roles'][1], archive_mode='read_only'), is_root_worker=True), 'read_only')
        self.assertEqual(teams.resolve_role_archive_mode(dict(cfg, entry_role='triage'), role,
                                                       is_root_worker=True), 'read_only')
        self.assertEqual(teams.resolve_role_archive_mode(dict(cfg, single_agent_default_entry=False), role,
                                                       is_root_worker=True), 'read_only')
        for explicit in ('auto', None):
            self.assertEqual(teams.resolve_role_archive_mode(cfg, dict(role, archive_mode=explicit), is_root_worker=True), 'coordinator_write')
            self.assertEqual(teams.resolve_role_archive_mode(cfg, dict(role, archive_mode=explicit)), 'read_only')

    def test_explicit_entry_sticky_overrides_proposal_owner(self):
        cfg = self.config()
        state = dict(sticky_role_id='builder', last_turn_was_proposal=True,
                     last_design_coordinator_role_id='boss')
        self.assertEqual(teams.resolve_default_role_id(cfg, state), 'builder')
        self.assertEqual(teams.resolve_default_role_id(cfg, dict(state, sticky_role_id=None)), 'boss')

    def test_manual_entry_pin_and_reset(self):
        from tatai.web.handlers.teams import _pin_explicit_entry
        previous = dict(entry_role='triage', entry_role_pinned=False)
        self.assertTrue(_pin_explicit_entry({'entry_role': 'builder'}, previous)['entry_role_pinned'])
        self.assertFalse(_pin_explicit_entry({'entry_role': 'triage'}, previous)['entry_role_pinned'])
        self.assertFalse(_pin_explicit_entry({'entry_role': ''}, previous)['entry_role_pinned'])
        self.assertFalse(_pin_explicit_entry({'entry_role': 'builder', 'entry_role_pinned': False}, previous)['entry_role_pinned'])

    def test_independent_entry_runs_and_escalates_without_delegate_flag(self):
        cfg = self.config()
        cfg['entry_role'] = 'builder'
        role = teams.resolve_single_agent_entry_role(cfg)
        self.assertFalse(role['can_delegate'])
        with patch.object(teams, 'list_ledger_entries', return_value=[]):
            prompt, _ = teams.build_worker_prompt_with_delta('single-entry', cfg, role,
                '执行授权任务', is_coordinator=True, allow_delegation=True)
        self.assertIn('常规单线查证→改码→自测→收口', prompt)
        self.assertIn('escalate="true"', prompt)
        self.assertIn('confirm_design="true"', prompt)
        self.assertIn('escalation_reason=', prompt)
        self.assertNotIn('禁止主控代跑终验取证', prompt)
        self.assertFalse(any('仅做局部只读调研' in line for line in prompt.splitlines()))


class SingleAgentEntryConfigUpdateTests(TeamTurnSandbox, unittest.TestCase):
    def test_configured_entry_change_clears_sticky_role_and_source(self):
        cfg = dict(self.cfg, single_agent_default_entry=True, entry_role_pinned=False)
        for target in ('3-1', '2-1'):
            with self.subTest(entry=target):
                teams.enable_team_session(self.sid, cfg, virtual_root=True)
                self.assertEqual(teams.entry_role_id(cfg), '2-2')
                teams.update_team_state(self.sid, sticky_role_id=target,
                                        sticky_role_source='user_mention')
                self.assertEqual(self.state()['sticky_role_id'], target)
                self.assertEqual(self.state()['sticky_role_source'], 'user_mention')
                teams.update_team_session_config(self.sid, dict(cfg, entry_role=target))
                self.assertEqual(teams.get_team_session(self.sid)['config']['entry_role'], target)
                self.assertIsNone(self.state()['sticky_role_id'])
                self.assertIsNone(self.state()['sticky_role_source'])

    def test_unchanged_configured_entry_preserves_sticky_role_and_source(self):
        cfg = dict(self.cfg, single_agent_default_entry=True, entry_role_pinned=False)
        teams.enable_team_session(self.sid, cfg, virtual_root=True)
        teams.update_team_state(self.sid, sticky_role_id='3-1', sticky_role_source='user_mention')
        teams.update_team_session_config(self.sid, cfg)
        self.assertEqual(self.state()['sticky_role_id'], '3-1')
        self.assertEqual(self.state()['sticky_role_source'], 'user_mention')
