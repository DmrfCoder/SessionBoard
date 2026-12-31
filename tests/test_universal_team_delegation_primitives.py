"""Isolated contracts for roster-based delegation; no live services or user data."""
import itertools
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai import paths
from tatai.core import teams
from tatai.core.orchestration import control_mcp, policy, runtime_bridge as bridge


def role(key, **extra):
    return dict(id=key, mention=key, name=key, enabled=True, host='codex', harness='cli',
                model='provider/gpt-model', permission_mode='write', **extra)


class UniversalDelegationTests(unittest.TestCase):
    def test_catalogs_and_flat_rosters(self):
        catalog = json.loads(teams.DEFAULT_TEAM_CATALOG_PATH.read_text())
        configs = catalog['presets'] + [teams.daily_dev_preset()]
        for cfg in configs:
            senior = teams.coordinator_role_id(cfg)
            with self.subTest(config=cfg['id']):
                inspector = teams.resolve_watch_inspector_role(cfg, senior)
                steward = teams.resolve_execution_steward_role(cfg, senior)
                self.assertIsNotNone(inspector)
                self.assertIsNotNone(steward)
                for picked in (inspector, steward):
                    self.assertNotEqual(picked['id'], senior)
                    self.assertNotEqual(picked.get('review_gate'), True)
                    self.assertFalse(teams.is_operator_role(picked))
                if teams.is_company_only_team(cfg):
                    self.assertTrue(teams._company_delegation_allowed(cfg, inspector))
                self.assertEqual(steward['permission_mode'], 'write')

    def test_custom_levels_and_quota_bucket_ranking(self):
        senior = role('chief', can_delegate=True)
        worker = role('builder')
        outsider = dict(role('executor'), host='claude', model='vendor/claude-opus')
        cfg = dict(mode='dynamic', coordinator_role='chief', roles=[senior, worker, outsider])
        self.assertEqual(teams.resolve_watch_inspector_role(cfg, 'chief')['id'], 'builder')
        self.assertEqual(teams.resolve_execution_steward_role(cfg, 'chief')['id'], 'executor')
        cfg['roles'] = [senior, worker]
        self.assertEqual(teams.resolve_execution_steward_role(cfg, 'chief')['id'], 'builder')
        for model, expected in [('provider/aiu-gpt-6.1', 'gpt'), ('vendor/gemini-4', 'gemini'),
                                ('vendor/claude-opus-4', 'claude'), ('opus-4', 'opus'),
                                ('sonnet-4', 'sonnet'), ('fable-1', 'fable'), ('deepseek-v3', 'deepseek')]:
            self.assertEqual(teams._role_model_family(dict(model=model)), expected)
        self.assertEqual(teams._role_model_family(dict(host='test')), 'test')
        self.assertEqual(teams._role_level_rank({}), 2)
        self.assertEqual(teams._role_effort_rank({}), 1)

    def test_explicit_selection_and_closed_boundaries(self):
        chief = role('chief', level='3-1')
        worker = role('builder', level='2-1')
        reviewer = role('checker', level='2-2', review_gate=True)
        disabled = dict(worker, id='off', enabled=False)
        manual = dict(worker, id='manual', manual_only=True)
        cfg = dict(mode='dynamic', coordinator_role='chief', roles=[chief, worker, reviewer, disabled, manual])
        for resolve in (teams.resolve_watch_inspector_role, teams.resolve_execution_steward_role):
            self.assertEqual(resolve(cfg, 'chief', explicit_role_id='@builder'), worker)
            for key in ('chief', 'missing', 'off', 'manual'):
                self.assertIsNone(resolve(cfg, 'chief', explicit_role_id=key))
            self.assertIsNone(resolve(dict(cfg, mode='pipeline'), 'chief'))
            self.assertIsNone(resolve(dict(cfg, roles=[chief]), 'chief'))
            self.assertIsNone(resolve(dict(cfg, roles=[dict(worker, enabled=False)]), 'chief'))
        self.assertIsNone(teams.resolve_execution_steward_role(cfg, 'chief', explicit_role_id='checker'))
        self.assertIsNone(teams.resolve_watch_inspector_role(dict(cfg, watch_light_inspector=False), 'chief'))
        self.assertIsNone(teams.resolve_execution_steward_role(dict(cfg, execution_steward_enabled=False), 'chief'))
        self.assertEqual(teams.resolve_watch_inspector_role(dict(cfg, watch_inspector_role='builder'), 'chief'), worker)
        self.assertEqual(teams.resolve_execution_steward_role(dict(cfg, execution_steward_role='builder'), 'chief'), worker)
        # Default selection excludes specialists and more senior roles.
        low = dict(worker, level='1-2')
        self.assertIsNone(teams.resolve_watch_inspector_role(dict(cfg, roles=[low, reviewer]), 'builder'))
        self.assertIsNone(teams.resolve_execution_steward_role(dict(cfg, roles=[low, reviewer]), 'builder'))

    def test_steward_state_and_controller_membership(self):
        cfg = dict(mode='dynamic', coordinator_role='chief', roles=[role('chief'), role('builder')])
        state = dict(status='running', execution_steward=dict(active=True, role_id='builder'),
                     inflight_checkpoint=dict(dynamic_coordinator_role_id='builder'))
        self.assertEqual(teams.active_execution_steward(cfg, state)['id'], 'builder')
        self.assertTrue(teams.is_execution_steward_role(cfg, state, 'builder'))
        self.assertEqual(teams.resolve_active_controller_state(cfg, state), ('builder', False))
        for raw in (None, [], {'active': False, 'role_id': 'builder'}, {'active': True, 'role_id': 'missing'}):
            self.assertIsNone(teams.active_execution_steward(cfg, dict(execution_steward=raw)))
        self.assertIsNone(teams.active_execution_steward(dict(cfg, roles=[dict(role('builder'), manual_only=True)]), state))
        self.assertEqual(teams.normalize_sticky_role_source('steward_handoff'), 'steward_handoff')

    def test_task_identity_and_dependency_graph(self):
        def parse(text):
            return teams.parse_delegations_with_diagnostics(text, [role('builder')],
                include_fresh=True, include_verify=True, include_parallel=True, include_routing=True)
        def tag(attrs):
            return f'<tower-delegate to="builder" {attrs}>work</tower-delegate>'
        long_id = 'node_' + 'x' * 70
        items, errors = parse(tag(f'id="{long_id}" slice="display"') + tag(f'id="next" depends_on="{long_id}"'))
        self.assertFalse(errors)
        self.assertEqual(items[0][6], {'task_id': long_id, 'slice': 'display'})
        graph = teams.resolve_delegation_dependency_graph(items)
        self.assertTrue(graph['ok'])
        self.assertEqual(graph['deps_by_index'], [[], [0]])
        self.assertEqual(graph['order'], [0, 1])
        for invalid in ('a b', 'a,b', 'a;b', 'a，b', 'a；b', 'x' * 129):
            items, errors = parse(tag(f'id="{invalid}"'))
            self.assertFalse(items)
            self.assertEqual(errors[0]['code'], 'invalid_task_id')
        self.assertEqual(teams.normalize_delegate_task_id('  exact  '), 'exact')
        self.assertIsNone(teams.normalize_delegate_task_id(None))
        items, _ = parse(tag('slice="legacy"'))
        self.assertNotIn('task_id', items[0][6])
        cases = [
            ('duplicate_task_id', tag('id="a"') + tag('id="a"')),
            ('missing_dependency', tag('id="a" depends_on="gone"')),
            ('ambiguous_dependency', tag('slice="same"') * 2 + tag('id="c" depends_on="same"')),
            ('self_dependency', tag('id="a" depends_on="a"')),
            ('dependency_cycle', tag('id="a" depends_on="b"') + tag('id="b" depends_on="a"')),
        ]
        for code, text in cases:
            with self.subTest(code=code):
                items, _ = parse(text)
                graph = teams.resolve_delegation_dependency_graph(items)
                self.assertFalse(graph['ok'])
                self.assertIn(code, [d['code'] for d in graph['diagnostics']])
                self.assertTrue(all(d['reason'] for d in graph['diagnostics']))
        items, _ = parse(tag('id="a" slice="shared"') + tag('slice="a"') + tag('id="c" depends_on="a"'))
        self.assertEqual(teams.resolve_delegation_dependency_graph(items)['deps_by_index'], [[], [], [0]])
        items, _ = parse(tag('slice="shared"') * 2)
        self.assertTrue(teams.resolve_delegation_dependency_graph(items)['ok'])

    def test_numeric_task_keys_and_checkpoint_identity(self):
        from tatai.core import team_orchestrator as engine
        task = dict(task_kind='code', side_effect_class='local_isolated_write', brief='work')
        context = dict(run_id='run', node_id='', role_id='chief', token='token')
        intent = bridge._translate('tower_dispatch_tasks', {'tasks': [task, dict(task, id='0'),
            dict(task, id='end', depends_on=['0'])]}, context)
        nodes = intent.payload['nodes']
        self.assertEqual(len({n['node_id'] for n in nodes}), 3)
        self.assertEqual(nodes[2]['deps'], [nodes[1]['node_id']])
        meta = dict(task_id='exact', slice='display', depends_on=['upstream'])
        item = (role('builder'), 'work', False, None, False, None, meta, {})
        saved = engine._serialize_delegation_item(item)
        self.assertEqual(engine._normalize_parallel_meta(saved), meta)
        self.assertIn('具体图错误', engine._delegation_failure_summary([{'reason': '具体图错误'}]))
        consumer = (role('builder'), 'verify', False, None, False, None,
                    dict(task_id='consumer', depends_on=['exact']), dict(action_mode='review'))
        self.assertEqual(engine._dependency_protected_delegations([item, consumer]), {id(item), id(consumer)})

    def test_projection_cascades_canceled_upstream(self):
        cfg = dict(mode='dynamic', coordinator_role='chief',
                   roles=[role('chief'), role('builder'), role('manual', manual_only=True)])
        task = dict(task_kind='code', side_effect_class='local_isolated_write', brief='work')
        tasks = [dict(task, id='down', depends_on=['bad'], target_role='builder'),
                 dict(task, id='bad', target_role='manual'),
                 dict(task, id='good', target_role='builder')]
        intent = SimpleNamespace(kind=SimpleNamespace(value='dispatch'), run_id='run',
                                 payload=dict(tasks=tasks, task_nodes=dict(down='n2', bad='n1', good='n3')))
        with patch.object(bridge, '_store', return_value=MagicMock()), \
                patch.object(bridge.state_machine, 'select_ready_nodes', return_value=[SimpleNamespace(node_id='n3')]), \
                patch.object(bridge, 'cancel_dispatch_nodes', return_value=['n1', 'n2']):
            result = bridge.project_control_intents([intent], cfg)
        self.assertEqual([n['task_id'] for n in result['dag_nodes']], ['good'])
        self.assertEqual(result['delegations'][0][6]['task_id'], 'good')
        self.assertIn('canceled_dependency', [d.get('code') for d in result['delegation_diagnostics']])

    def test_completed_ids_only_read_same_run(self):
        from tatai.core.orchestration.contracts import RunRecord, TaskNode, NodeStatus
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(bridge.completed_node_ids('a', data_dir=tmp), set())
            self.assertFalse((Path(tmp) / 'orchestration.sqlite3').exists())
            with bridge.closing(bridge._store(tmp)) as store:
                store.create_run(RunRecord('a', 'root'))
                store.create_run(RunRecord('b', 'root'))
                store.add_nodes('a', [TaskNode('done', status=NodeStatus.COMPLETED), TaskNode('pending')])
                store.add_nodes('b', [TaskNode('other', status=NodeStatus.COMPLETED)])
            self.assertEqual(bridge.completed_node_ids('a', data_dir=tmp), {'done'})

    def test_legacy_id_dependencies_and_steward_handoff(self):
        roles = [role('builder')]
        text = '<tower-delegate to="builder" id="step2" depends_on="step1">verify</tower-delegate>'
        items, errors = teams.parse_delegations_with_diagnostics(text, roles, include_parallel=True, include_routing=True)
        self.assertFalse(errors)
        self.assertEqual(items[0][-2], {'task_id': 'step2', 'slice': 'step2', 'depends_on': ['step1']})
        for target in ('', 'auto', 'steward', 'builder'):
            text = '<tower-delegate to="%s" handoff="steward">execute</tower-delegate>' % target
            items, errors = teams.parse_delegations_with_diagnostics(text, roles, include_routing=True)
            self.assertFalse(errors)
            self.assertTrue(items[0][-1]['handoff_steward'])
            self.assertEqual(items[0][0]['id'], 'builder' if target == 'builder' else '__auto_steward__')
        items, _ = teams.parse_delegations_with_diagnostics(
            '<tower-delegate handoff="downward">execute</tower-delegate>', roles,
            resolve_steward_fn=lambda: roles[0], include_routing=True)
        self.assertEqual(items[0][0], roles[0])
        _, errors = teams.parse_delegations_with_diagnostics('<tower-delegate to="auto">execute</tower-delegate>', roles)
        self.assertEqual(errors[0]['code'], 'invalid_role')

    def test_mcp_steward_handoff_validation(self):
        task = dict(task_kind='code', side_effect_class='local_isolated_write', brief='execute', handoff_steward=True)
        def validate(tasks):
            return control_mcp.validate_tool_call('tower_dispatch_tasks', {'tasks': tasks},
                                                 is_team_session=True, is_coordinator=True)[0]
        self.assertTrue(validate([task]))
        self.assertFalse(validate([dict(task, depends_on=['a'])]))
        self.assertFalse(validate([dict(task, scope_paths=['a']), dict(task, scope_paths=['b'])]))
        self.assertFalse(validate([dict(task, handoff_steward='true')]))
        self.assertTrue(validate([dict(task, handoff_steward=False)]))

    def test_project_control_intents_keeps_auto_handoff(self):
        cfg = dict(mode='dynamic', coordinator_role='chief', roles=[role('chief'), role('builder')])
        for target in (None, 'auto', 'steward', 'builder'):
            task = dict(id='x', task_kind='code', side_effect_class='local_isolated_write', brief='execute', handoff_steward=True)
            if target:
                task['target_role'] = target
            intent = SimpleNamespace(kind=SimpleNamespace(value='dispatch'), run_id='run',
                                     payload=dict(tasks=[task], task_nodes={'x': 'node'}))
            with patch.object(bridge, '_store', return_value=MagicMock()), \
                    patch.object(bridge.state_machine, 'select_ready_nodes', return_value=[SimpleNamespace(node_id='node')]):
                out = bridge.project_control_intents([intent], cfg)
            self.assertFalse(out['delegation_diagnostics'])
            self.assertEqual(out['delegations'][0][0]['id'], 'builder')
            self.assertTrue(out['delegations'][0][-1]['handoff_steward'])
        cfg['roles'] = [role('chief')]
        with patch.object(bridge, '_store', return_value=MagicMock()), \
                patch.object(bridge.state_machine, 'select_ready_nodes', return_value=[SimpleNamespace(node_id='node')]):
            task.pop('target_role')
            out = bridge.project_control_intents([intent], cfg)
        self.assertEqual(out['delegations'][0][0]['id'], '__auto_steward__')

    def test_controlled_step_grants_active_steward_mcp_only(self):
        cfg = dict(mode='dynamic', coordinator_role='chief', roles=[role('chief'), role('builder')])
        state = dict(execution_steward=dict(active=True, role_id='builder'))
        @bridge.controlled_step
        def step(board, root_sid, team_cfg, role, dynamic_controller=False):
            return dict(clean_reply='done', changed_files=[], reply_meta={})
        with tempfile.TemporaryDirectory() as tmp, patch.object(paths, 'DATA_DIR', Path(tmp)), \
                patch.object(teams, 'get_team_session', return_value={'state': state}), \
                patch.object(bridge, 'begin_step_control_session', return_value={}) as begin, \
                patch.object(bridge, 'finish_current_step', return_value=[]), \
                patch.object(bridge.state_machine, 'advance_run'):
            for active, dynamic, expected in ((True, True, True), (False, True, False), (True, False, False)):
                state['execution_steward']['active'] = active
                step(SimpleNamespace(sessions={}), 'isolated', cfg, cfg['roles'][1], dynamic_controller=dynamic)
                self.assertEqual(begin.call_args.kwargs['is_coordinator'], expected)

    def test_budgets_are_fixed_for_all_static_role_combinations(self):
        self.assertEqual(teams.COMPACT_PROMPT_RULES_VERSION, '8')
        self.assertEqual(teams.OUTER_COMPACT_RULES_CHAR_BUDGET, 750)
        self.assertEqual(policy.COLD_RULES_CHAR_BUDGET, 1200)
        self.assertLessEqual(len(policy._COLD_RULES), 1200)
        for key, flags, action in itertools.product(('coder', 'operator', 'qa'),
                itertools.product((False, True), repeat=5), ('', 'code', 'ops', 'review')):
            coord, first, review, design, interactive = flags
            rules = teams.compact_static_rules_for_role(role(key), rules_injected=True, is_coordinator=coord,
                is_first_line=first, is_review_step=review, design_confirm_mode=design,
                interactive_binding=interactive, action=action)
            self.assertLessEqual(sum(map(len, rules)), 750)
            self.assertEqual(teams.compact_static_rules_for_role(role(key), rules_injected=False), [])


if __name__ == '__main__':
    unittest.main()
