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
    def test_nested_structured_contracts(self):
        from tatai.core.orchestration.delegation_runtime import extract_spec_contract
        spec = dict(slices=[dict(scope='src/a.py, src/b.py', files=['src/a.py'],
                                verify_cmd='make lint;;make test')],
                    milestones={'first': [dict(scope_paths=['src/c.py'])],
                                'second': dict(slices=[dict(files=['src/d.py'],
                                                           verify_commands=['make test'])])})
        contract = extract_spec_contract(json.dumps(spec))
        self.assertEqual(contract['file_boundaries'], ['src/a.py', 'src/b.py', 'src/c.py', 'src/d.py'])
        self.assertEqual(contract['verify_commands'], ['make lint', 'make test'])
        self.assertEqual(extract_spec_contract(json.dumps({'summary': 'scope src/evil.py'})),
                         dict(file_boundaries=[], verify_commands=[]))

    def test_structured_test_command_equivalence_is_fail_closed(self):
        from tatai.core.orchestration.delegation_runtime import match_verified_commands as match
        locked = 'python3 -m unittest tests/test_one.py tests/test_two.py'
        actual = '/opt/python/bin/python3.14 -B scripts/run_isolated.py service tests/test_one.py tests/test_two.py'
        receipt = lambda command, **kw: dict(command=command, exit_code=0, **kw)
        self.assertEqual(match([locked], [receipt(actual)]), [locked])
        self.assertEqual(match([locked], [receipt('env KEY=value ' + actual)]), [locked])
        for command in (actual.replace(' tests/test_two.py', ''), actual + ' -k selected',
                        actual + ' -run Selected', actual + " '"):
            with self.subTest(command=command):
                self.assertEqual(match([locked], [receipt(command)]), [])
        self.assertEqual(match([locked], [dict(command=actual, exit_code=1)]), [])
        self.assertEqual(match([locked], [receipt(actual, failed_count=1)]), [])
        self.assertEqual(match(['go test -race ./...'], [receipt('/usr/bin/go test ./...')]), [])
        self.assertEqual(match(['go test -race ./...'], [receipt('/usr/bin/go test -race ./...')]), ['go test -race ./...'])
        self.assertEqual(match(['go test ./...'], [receipt('go test ./... -run Selected')]), [])
        for locked_cmd, executed in [
                ('go test -count=2 ./...', 'go test -count=1 ./...'),
                ('npx vitest tests/a.test.js --strict', 'npx vitest tests/a.test.js'),
                ('make test', 'make test --grep selected'),
                ('python3 -m pytest tests/test_one.py', 'python3 -m pytest tests/test_one.py -m slow'),
                ('python3 -m unittest -q tests/test_one.py', 'python3 -m unittest tests/test_one.py')]:
            with self.subTest(locked=locked_cmd, executed=executed):
                self.assertEqual(match([locked_cmd], [receipt(executed)]), [])
        self.assertEqual(match(['python3 -m unittest tests.test_one'],
                              [receipt('python3.14 -B -m unittest -v tests/test_one.py')]),
                         ['python3 -m unittest tests.test_one'])
        self.assertEqual(match(['python3 -m unittest'], [receipt(actual)]), [])
        self.assertEqual(match(['python3 -m unittest'], [receipt('/opt/bin/python3.14 -B -m unittest -v')]), ['python3 -m unittest'])

    def test_boundary_absolute_paths_workspace_roots_and_symlink_are_safe(self):
        from tatai.core.orchestration.delegation_runtime import detect_steward_boundary_violation as check
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'workspace'
            root.mkdir()
            slice_root = Path(tmp) / 'slice'
            slice_root.mkdir()
            alias = Path(tmp) / 'alias'
            alias.symlink_to(root, target_is_directory=True)
            allowed = [str(root / 'src/target.py'), str(root / 'tests/test_other.py'),
                str(root / 'src/target.py') + ' (已删除/还原)',
                '`' + str(alias / 'src/target.py') + '`', str(slice_root / 'src/target.py')]
            self.assertEqual(check(allowed, ['src/target.py'], cwd=str(alias),
                                   workspace_roots=(str(slice_root), str(root))), [])
            denied = [str(root / 'src/other.py'), '/Users/foo/other_repo/tests/test_outside.py',
                str(root / '../tests/test_escape.py'), '../tests/test_escape.py',
                str(root / 'src/target.py') + '\0', 'src/target.py\0']
            self.assertEqual(check(denied, ['src/target.py'], cwd=str(root)), denied)
            self.assertEqual(check([str(root / 'src/target.py')], ['src/target.py']), [])
            (root / 'linked').symlink_to(Path(tmp), target_is_directory=True)
            escaped = str(root / 'linked/tests/test_outside.py')
            self.assertEqual(check([escaped], ['src'], cwd=str(root)), [escaped])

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


class MilestonePolicyPrimitivesTests(unittest.TestCase):
    def handoff_args(self):
        return dict(team_cfg={'mode': 'dynamic'}, current_role_id='chief', coord_id='chief',
                    steward_active=False, steward_handoffs=0,
                    locked_spec=json.dumps(dict(file_boundaries=['src/feature.py'],
                                                verify_commands=['python3 -B -m unittest'])),
                    wave_code_count=1, wave_failed=False, merge_failed=False,
                    unanswered_followups=[], cancel_tasks=[], design_confirm_requested=False,
                    turn_read_only=False, has_blocking_review=False)

    def test_auto_handoff_requires_every_gate(self):
        from tatai.core.orchestration.delegation_runtime import can_auto_handoff_steward
        args = self.handoff_args()
        allowed, reason, contract = can_auto_handoff_steward(**args)
        self.assertTrue(allowed)
        self.assertEqual(reason, '')
        self.assertEqual(contract['file_boundaries'], ['src/feature.py'])
        changes = [dict(team_cfg={'mode': 'pipeline'}),
                   dict(team_cfg={'mode': 'dynamic', 'auto_steward_handoff': False}),
                   dict(team_cfg={'mode': 'dynamic', 'execution_steward_enabled': False}),
                   dict(current_role_id='builder'), dict(coord_id=''), dict(steward_active=True),
                   dict(steward_handoffs=1), dict(locked_spec=''),
                   dict(locked_spec=json.dumps({'verify_commands': ['test']})),
                   dict(locked_spec=json.dumps({'file_boundaries': ['src/a.py']})),
                   dict(locked_spec=json.dumps({'file_boundaries': ['src/a.py'],
                                                'verify_commands': ['  ']})),
                   dict(wave_code_count=0), dict(wave_failed=True), dict(merge_failed=True),
                   dict(unanswered_followups=['question']), dict(cancel_tasks=['node']),
                   dict(design_confirm_requested=True), dict(turn_read_only=True),
                   dict(has_blocking_review=True)]
        for change in changes:
            with self.subTest(change=change):
                allowed, reason, contract = can_auto_handoff_steward(**dict(args, **change))
                self.assertFalse(allowed)
                self.assertTrue(reason)
                self.assertIn('file_boundaries', contract)
        allowed, _, _ = can_auto_handoff_steward(**dict(args, locked_spec=
            '文件边界：src/feature.py\n验收命令：python3 -B -m unittest'))
        self.assertTrue(allowed)

    def test_self_repair_prompt_is_bounded_and_preserves_evidence(self):
        from tatai.core.orchestration.delegation_runtime import build_chunk_self_repair_prompt
        text = build_chunk_self_repair_prompt('修复本块', 'AssertionError: expected 42',
                                             repair_round=2, max_rounds=2,
                                             file_boundaries=['src/feature.py'])
        for required in ('2/2', 'AssertionError: expected 42', 'src/feature.py',
                         '禁止弱化断言', '上游契约矛盾', '阻塞', '回升'):
            self.assertIn(required, text)
        for current, maximum in ((0, 2), (3, 2), (1, 3), (True, 2)):
            with self.assertRaises(ValueError):
                build_chunk_self_repair_prompt('', '', repair_round=current, max_rounds=maximum)

    def test_project_verify_strict_readonly_and_idempotent_normalization(self):
        from tatai.core.orchestration.delegation_runtime import normalize_project_post_deploy_verify as norm
        steps = [dict(id='health', mode='research', brief='核对健康状态', permission_mode='standard', verify='tests'),
                 dict(id='review', mode='review', brief='检查回执', depends_on=['health'])]
        normalized, error = norm(steps)
        self.assertEqual(error, '')
        self.assertEqual(len(normalized), 2)
        for item in normalized:
            self.assertEqual(item['permission_mode'], 'read_only')
            self.assertEqual(item['verify'], 'none')
        self.assertEqual(norm(normalized), (normalized, ''))
        self.assertEqual(norm([]), ([], ''))
        self.assertEqual(steps[0]['permission_mode'], 'standard')
        for bad in (None, {}, ['bad'], [dict(mode='ops', brief='check')],
                    [dict(mode='code', brief='check')], [dict(brief='check')],
                    [dict(mode='research', brief='')], [dict(mode='review', brief='x', unknown=True)],
                    [dict(mode='research', brief='x')] * 7,
                    [dict(id='a', mode='research', brief='x', depends_on=['missing'])],
                    [dict(id='a', mode='research', brief='x', depends_on=['b']),
                     dict(id='b', mode='review', brief='x', depends_on=['a'])]):
            with self.subTest(bad=bad):
                output, error = norm(bad)
                self.assertEqual(output, [])
                self.assertTrue(error)

    def test_project_verify_storage_and_existing_database_migration(self):
        from tatai.storage.stores import WorktreeStore
        from tatai.storage import db, schema
        with tempfile.TemporaryDirectory() as tmp:
            store = WorktreeStore(Path(tmp) / 'data')
            repo = (Path(tmp) / 'repo').resolve()
            self.assertEqual(store.get_repo_post_deploy_verify(repo),
                             dict(repo_root=str(repo), enabled=False, steps=[], updated_at=0.0))
            # Create a genuine previous-version database without writing user data.
            with patch.object(db, 'SCHEMA_VERSION', 7), patch.object(db, 'MIGRATIONS', schema.MIGRATIONS[:-1]):
                with db.open_db(store.data_dir) as conn:
                    self.assertEqual(db.read_schema_version(conn), 7)
            self.assertFalse(store.get_repo_post_deploy_verify(repo)['enabled'])
            steps = [dict(mode='research', brief='检查版本')]
            store.set_repo_post_deploy_verify(repo / '..' / 'repo', True, steps)
            saved = store.get_repo_post_deploy_verify(repo)
            self.assertTrue(saved['enabled'])
            self.assertIsInstance(saved['updated_at'], float)
            self.assertEqual(saved['steps'][0]['permission_mode'], 'read_only')
            self.assertEqual(saved['steps'][0]['verify'], 'none')
            for _ in range(2):
                with db.open_db(store.data_dir) as conn:
                    self.assertEqual(db.read_schema_version(conn), schema.SCHEMA_VERSION)
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM worktree_repo_post_deploy_verify').fetchone()[0], 1)
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM schema_migrations WHERE version=8').fetchone()[0], 1)
            self.assertEqual(store.get_repo_post_deploy_verify(repo)['steps'], saved['steps'])
            with self.assertRaises(ValueError):
                store.set_repo_post_deploy_verify(repo, True, [dict(mode='ops', brief='restart')])
            self.assertEqual(store.get_repo_post_deploy_verify(repo), saved)
            store.set_repo_post_deploy_verify(repo, False, [])
            self.assertFalse(store.get_repo_post_deploy_verify(repo)['enabled'])
            self.assertEqual(store.get_repo_post_deploy_verify(repo)['steps'], [])


class StructuredStewardContractTests(unittest.TestCase):
    handoff_args = MilestonePolicyPrimitivesTests.handoff_args

    def test_ephemeral_paths_preserve_production_boundaries_in_temp_worktrees(self):
        from tatai.core.orchestration.delegation_runtime import detect_steward_boundary_violation as check
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            root.mkdir()
            artifacts = ['.ui-audit/output.json', 'doc-fetch-resources/page.html',
                         '.pytest_cache/state', '__pycache__/module.pyc', '.mypy_cache/state',
                         '.ruff_cache/state', '.cache/log', '.tmp/run.log', 'src/cache.pyc',
                         'nested/.ui-audit/log.json']
            self.assertEqual(check(artifacts + [str(root / p) for p in artifacts],
                                   ['src/owned.py'], cwd=str(root)), [])
            self.assertEqual(check(['  `'+ str(root / '.cache/log') +' (已删除/还原)`  '],
                                   ['src/owned.py'], cwd=str(root)), [])
            production = ['src/not_owned.py', str(root / 'src/not_owned.py'),
                          '/Users/foo/other_repo/app.py', '/Users/foo/other_repo/.cache/app.py',
                          '../.cache/escape.py', str(root / '../.cache/escape.py')]
            self.assertEqual(check(production, ['src/owned.py'], cwd=str(root)), production)
            self.assertEqual(check([str(root / 'src/owned.py')], [str(root / 'src/owned.py')],
                                   cwd=str(root)), [])
            (root / 'escape').symlink_to(Path(tmp), target_is_directory=True)
            escaped = str(root / 'escape/.cache/log')
            self.assertEqual(check([escaped], ['src'], cwd=str(root)), [escaped])

    def test_system_temporary_roots_are_filtered_before_normalization(self):
        from tatai.core.orchestration.delegation_runtime import detect_steward_boundary_violation as check
        temporary = ['/tmp/run.log', '/private/tmp/run.log', '/var/tmp/run.log',
                     '/private/var/tmp/run.log', '/var/folders/a/run.log',
                     '/private/var/folders/a/run.log', '/dev/shm/run.log',
                     str(Path(tempfile.gettempdir()) / 'run.log')]
        self.assertEqual(check(temporary, ['src/owned.py']), [])
        self.assertEqual(check(['/tmp-not-temporary/app.py'], ['src']), ['/tmp-not-temporary/app.py'])
        with patch('tatai.core.orchestration.delegation_runtime.os.path.realpath',
                   side_effect=lambda p: '/Users/foo/app.py' if p == '/tmp/link/app.py' else p):
            self.assertEqual(check(['/tmp/link/app.py'], ['src']), ['/tmp/link/app.py'])

    def test_json_and_fenced_json_contracts_are_normalized(self):
        from tatai.core.orchestration.delegation_runtime import extract_spec_contract as extract
        with tempfile.TemporaryDirectory() as tmp:
            payload = dict(file_boundaries=[str(Path(tmp) / 'src/a.py'), 'src/a.py', '../escape.py', 2],
                           verify_commands=['  run tests  ', '', 'run tests', None])
            expected = dict(file_boundaries=['src/a.py'], verify_commands=['run tests'])
            for text in (json.dumps(payload), '说明\n```json\n' + json.dumps(payload) + '\n```\n尾注',
                         '```json\n{bad}\n```\n```json\n' + json.dumps(payload) + '\n```'):
                self.assertEqual(extract(text, workspace_roots=(tmp,)), expected)
        for invalid in (None, {}, '调研 src/a.py', '普通说明包含文件边界 src/a.py', '```json\n{bad}\n```'):
            self.assertEqual(extract(invalid), dict(file_boundaries=[], verify_commands=[]))

    def test_named_markdown_sections_align_with_dispatch_contract(self):
        from tatai.core.orchestration.delegation_runtime import extract_spec_contract as extract
        boundaries = ('文件边界', '改动边界', '修改边界', '边界', 'file_boundaries', 'File boundaries')
        commands = ('验收命令', '验证命令', '必测命令', '测试命令', 'verify_commands')
        for title, verify in itertools.product(boundaries, commands):
            text = ('## **' + title + ' (Wave 1)**\n- `src/a.py`，`src/b.py`\n'
                    '### **' + verify + '（阶段验收）**\n- `python3 -B -m unittest`\n'
                    '1. `make test-py`\n- ``\n## 其他说明\n调研 src/unowned.py')
            with self.subTest(title=title, verify=verify):
                self.assertEqual(extract(text), dict(file_boundaries=['src/a.py', 'src/b.py'],
                                                    verify_commands=['python3 -B -m unittest', 'make test-py']))
        self.assertEqual(extract('**边界**：src/a.py\n**必测命令（阶段验收）**：`run tests`'),
                         dict(file_boundaries=['src/a.py'], verify_commands=['run tests']))
        self.assertEqual(extract('文件边界：src/a.py\n必测命令：\n```sh\nrun tests\n```'),
                         dict(file_boundaries=['src/a.py'], verify_commands=['run tests']))
        self.assertEqual(extract('**文件边界**\n- src/a.py\n**其他要求**\nsrc/no.py'),
                         dict(file_boundaries=['src/a.py'], verify_commands=[]))
        self.assertEqual(extract('边界：src/a.py\n必测命令：run test --'),
                         dict(file_boundaries=['src/a.py'], verify_commands=['run test --']))
        self.assertEqual(extract('**边界** (Wave 1)：src/a.py\n**必测命令**（阶段验收）：`run tests`'),
                         dict(file_boundaries=['src/a.py'], verify_commands=['run tests']))

    def test_multistage_named_sections_keep_paths_and_complete_commands(self):
        from tatai.core.orchestration.delegation_runtime import extract_spec_contract as extract
        text = """文件边界：
- 阶段 1（并发分片 A）：`a.py`, `b.py`
- Slice A: `src/a.py`、`src/b.py`（说明）
- `tatai/core/teams.py`：说明
- 阶段 2：
  - `src/c.py`，`src/d.py`
接口契约与红线：
- tuple[dict, str]
必测命令：
- 阶段 1 必测：
  - 最终验收：`python3 -B -m unittest`（阶段验收）
- `env FOO=a:b pytest`
- env FOO=a:b pytest -q
**其他说明**
- 不可混入
"""
        self.assertEqual(extract(text), dict(
            file_boundaries=['a.py', 'b.py', 'src/a.py', 'src/b.py', 'tatai/core/teams.py', 'src/c.py', 'src/d.py'],
            verify_commands=['python3 -B -m unittest', 'env FOO=a:b pytest', 'env FOO=a:b pytest -q']))

    def test_contract_priority_fills_only_missing_fields(self):
        from tatai.core.orchestration.delegation_runtime import resolve_steward_contract as resolve
        inputs = dict(published_spec=dict(file_boundaries=['src/a.py']),
                      wave_file_boundaries=['src/block.py'], wave_verify_commands=['run block'])
        self.assertEqual(resolve(**inputs),
                         (dict(file_boundaries=['src/a.py'], verify_commands=['run block']),
                          'published_spec+wave_delegations'))
        inputs['locked_spec'] = '边界：src/old.py\n必测命令：run integration'
        self.assertEqual(resolve(**inputs),
                         (dict(file_boundaries=['src/a.py'], verify_commands=['run integration']),
                          'published_spec+locked_spec'))
        inputs['published_spec']['verify_commands'] = ['run global']
        self.assertEqual(resolve(**inputs)[0]['verify_commands'], ['run global'])
        inputs.pop('locked_spec')
        inputs['published_spec'].pop('verify_commands')
        inputs['blackboard'] = dict(constraints=['verify: run board'])
        self.assertEqual(resolve(**inputs)[1], 'published_spec+blackboard')

    def test_blackboard_extraction_is_explicit_ordered_and_nonmutating(self):
        from tatai.core.orchestration.context_store import extract_blackboard_contract as extract
        board = dict(contracts=[' boundary: src/a.py ', 'boundary: src/a.py', 'boundary:',
                                '普通 src/no.py', 4, 'boundary: src/b.py'],
                     constraints=['verify: run tests', 'verify: run tests', 'verify:', '别跑 tests'])
        before = json.dumps(board)
        self.assertEqual(extract(board), dict(file_boundaries=['src/a.py', 'src/b.py'],
                                             verify_commands=['run tests']))
        self.assertEqual(json.dumps(board), before)
        for value in (None, [], dict(contracts='boundary: src/a.py', constraints=None)):
            self.assertEqual(extract(value), dict(file_boundaries=[], verify_commands=[]))

    def test_resolve_contract_uses_field_priority_in_stable_order(self):
        from tatai.core.orchestration.delegation_runtime import resolve_steward_contract as resolve
        with tempfile.TemporaryDirectory() as tmp:
            contract, source = resolve(
                published_spec=dict(spec=dict(file_boundaries=[str(Path(tmp) / 'src/a.py')],
                                               verify_commands=['run a'])),
                locked_spec=json.dumps(dict(file_boundaries=['src/a.py', 'src/b.py'], verify_commands=['run b'])),
                blackboard=dict(contracts=['boundary: src/c.py'], constraints=['verify: run c'],
                                spec_text='文件边界：src/d.py\n验收命令：run d',
                                contract='文件边界：src/e.py\n验收命令：run e'),
                wave_file_boundaries=['src/f.py', 'src/a.py'], wave_verify_commands=['run f', 'run a'], cwd=tmp)
            self.assertEqual(contract['file_boundaries'], ['src/a.py'])
            self.assertEqual(contract['verify_commands'], ['run a'])
            self.assertEqual(source, 'published_spec')
        self.assertEqual(resolve(), (dict(file_boundaries=[], verify_commands=[]), 'none'))
        for key, extra, expected in (
                ('published', dict(published_spec=dict(file_boundaries=['src/a.py'], verify_commands=['run'])), 'published_spec'),
                ('locked', dict(locked_spec='边界：src/a.py\n必测命令：run'), 'locked_spec'),
                ('board', dict(blackboard=dict(contracts=['boundary: src/a.py'], constraints=['verify: run'])), 'blackboard'),
                ('wave', dict(wave_file_boundaries=['src/a.py'], wave_verify_commands=['run']), 'wave_delegations')):
            with self.subTest(source=key):
                self.assertEqual(resolve(**extra)[1], expected)

    def test_full_gate_diagnostics_and_backward_compatible_wrapper(self):
        from tatai.core.orchestration.delegation_runtime import evaluate_auto_handoff_steward as evaluate
        from tatai.core.orchestration.delegation_runtime import can_auto_handoff_steward as can_handoff
        args = self.handoff_args()
        result = evaluate(**args)
        self.assertTrue(result['allowed'])
        self.assertEqual(result['blocking_reasons'], [])
        self.assertEqual(result['spec_source'], 'locked_spec')
        self.assertEqual(can_handoff(**args), (result['allowed'], result['reason'], result['contract']))
        failed = dict(args, team_cfg=dict(mode='pipeline', auto_steward_handoff=False, execution_steward_enabled=False),
                      current_role_id='builder', steward_active=True, steward_handoffs=1, locked_spec='',
                      wave_code_count=0, wave_failed=True, merge_failed=True, unanswered_followups=['q'],
                      cancel_tasks=['n'], design_confirm_requested=True, turn_read_only=True, has_blocking_review=True)
        result = evaluate(**failed)
        self.assertFalse(result['allowed'])
        self.assertEqual(result['reason'], 'not_dynamic')
        self.assertEqual(result['blocking_reasons'], ['not_dynamic', 'auto_handoff_disabled', 'steward_disabled',
                         'not_senior_controller', 'steward_active', 'already_handed_off', 'missing_file_boundaries',
                         'missing_verify_commands', 'no_code_wave', 'wave_failed', 'merge_failed',
                         'unanswered_followups', 'canceled_tasks', 'design_confirmation_pending', 'read_only_turn',
                         'blocking_review'])
        wave = dict(args, locked_spec='', wave_file_boundaries=['src/feature.py'], wave_verify_commands=['run'])
        self.assertTrue(can_handoff(**wave)[0])

    def test_uncovered_production_boundary_prevents_halfway_handoff(self):
        from tatai.core.orchestration.delegation_runtime import evaluate_auto_handoff_steward as evaluate
        args = dict(self.handoff_args(), locked_spec=json.dumps(dict(
                    file_boundaries=['src/a.py', 'src/b.py', 'tests/test_feature.py', 'tests'], verify_commands=['run'])))
        self.assertTrue(evaluate(**args)['allowed'])  # Old callers have no coverage gate.
        result = evaluate(**args, covered_paths=['src/a.py'])
        self.assertEqual(result['reason'], 'incomplete_spec_boundaries')
        self.assertEqual(result['uncovered_boundaries'], ['src/b.py'])
        self.assertEqual(evaluate(**args, covered_paths=[])['uncovered_boundaries'], ['src/a.py', 'src/b.py'])
        for paths in (['src'], ['src/a.py', 'src/b.py'], ['src/a.py/child', 'src/b.py']):
            self.assertTrue(evaluate(**args, covered_paths=paths)['allowed'])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(evaluate(**args, covered_paths=[str(Path(tmp) / 'src/a.py'), 'src/b.py'], cwd=tmp)['allowed'])
        result = evaluate(**dict(args, wave_failed=True), covered_paths=['src/a.py'])
        self.assertEqual(result['blocking_reasons'], ['wave_failed', 'incomplete_spec_boundaries'])
        self.assertEqual(result['reason'], 'wave_failed')

    def test_read_published_spec_uses_session_scoping_and_run_envelope(self):
        from tatai.core.orchestration.context_store import read_published_spec
        from tatai.core.orchestration.contracts import RunRecord
        from tatai.core.orchestration.store import OrchestrationStore
        with tempfile.TemporaryDirectory() as tmp:
            store = OrchestrationStore(str(Path(tmp) / 'state.db'))
            try:
                spec = dict(file_boundaries=['src/a.py'], verify_commands=['run'])
                store.create_run(RunRecord('run', 'session', spec=spec))
                store.create_run(RunRecord('other', 'foreign', spec=spec))
                for run_id in ('', 'run'):
                    self.assertEqual(read_published_spec(store, 'session', run_id),
                                     dict(kind='spec', run_id='run', spec=spec))
                self.assertEqual(read_published_spec(store, 'empty')['spec'], {})
                with self.assertRaises(PermissionError):
                    read_published_spec(store, 'session', 'other')
                with self.assertRaises(KeyError):
                    read_published_spec(store, 'session', 'missing')
                with self.assertRaises(ValueError):
                    read_published_spec(store, '../invalid')
            finally:
                store.close()

    def test_published_spec_filters_active_records_and_epoch_without_changing_envelope(self):
        from tatai.core.orchestration.context_store import read_published_spec
        from tatai.core.orchestration.contracts import RunRecord, RunStatus
        from tatai.core.orchestration.store import OrchestrationStore
        with tempfile.TemporaryDirectory() as tmp:
            store = OrchestrationStore(str(Path(tmp) / 'state.db'))
            try:
                spec = dict(file_boundaries=['src/a.py'])
                for status in (RunStatus.COMPLETED, RunStatus.CANCELED, RunStatus.FAILED, RunStatus.RUNNING):
                    run_id = status.value
                    store.create_run(RunRecord(run_id, 'session', status=status, spec=spec))
                    store._db.execute('UPDATE orch_runs SET updated_at=? WHERE run_id=?',
                                      (10 if status == RunStatus.RUNNING else 20, run_id))
                store._db.commit()
                expected = dict(kind='spec', run_id='running', spec=spec)
                self.assertEqual(read_published_spec(store, 'session', active_only=True), expected)
                self.assertEqual(read_published_spec(store, 'session', active_only=True, min_updated_at=10), expected)
                self.assertEqual(read_published_spec(store, 'session', active_only=True, min_updated_at=11),
                                 dict(kind='spec', run_id='', spec={}))
                self.assertEqual(read_published_spec(store, 'session', 'completed', active_only=True, min_updated_at=30),
                                 dict(kind='spec', run_id='completed', spec=spec))
                self.assertTrue(read_published_spec(store, 'session')['spec'])
            finally:
                store.close()

    def test_dispatch_optional_verify_commands_validation(self):
        task = dict(task_kind='code', side_effect_class='local_isolated_write', brief='implement')
        def validate(value):
            return control_mcp.validate_tool_call('tower_dispatch_tasks', dict(tasks=[value]),
                                                  is_team_session=True, is_coordinator=True)[0]
        self.assertNotIn('verify_commands', control_mcp.TASK_SCHEMA['required'])
        self.assertTrue(validate(task))
        self.assertTrue(validate(dict(task, verify_commands=['run tests'])))
        self.assertTrue(validate(dict(task, verify_commands=[])))
        self.assertFalse(validate(dict(task, verify_commands='run tests')))
        self.assertFalse(validate(dict(task, verify_commands=[1])))


class StructuredVerificationTests(unittest.TestCase):
    def test_extract_preserves_order_and_deduplicates_envelopes(self):
        from tatai.core.orchestration.delegation_runtime import extract_structured_verifications as extract
        a, b = dict(command='a', exit_code=0), dict(command='b', exit_code=0)
        self.assertEqual(extract(dict(reply_meta=dict(structured_verifications=[a, None],
            structured_verification=b), verifications=[b, a], verification=a)), [a, b])
        self.assertEqual(extract(None), [])
        self.assertEqual(extract(dict(reply_meta='malformed', verification='text')), [])

    def test_single_composite_and_failed_commands(self):
        from tatai.core.orchestration.delegation_runtime import match_verified_commands as match
        ok = lambda command: dict(command=command, exit_code=0, failed_count=0)
        self.assertEqual(match(['test a && test b', 'test c'], [ok('test a'), ok('test b')]),
                         ['test a && test b'])
        self.assertEqual(match(['test a', 'test b', 'test a; test b'], [ok(' test  a && test b ')]),
                         ['test a', 'test b', 'test a; test b'])
        for receipt in [dict(command='test a', exit_code=1), dict(command='test a', exit_code=0, failed_count=1),
                        dict(command='test a'), dict(command='test a', exit_code=False)]:
            self.assertEqual(match(['test a'], [receipt]), [])
        self.assertEqual(match(['test a'], [ok('test ab')]), [])
        self.assertEqual(match(['test a'], [ok('echo "test a; test b"')]), [])
        self.assertEqual(match(['echo "a;b"'], [ok('echo "a;b"')]), ['echo "a;b"'])
        self.assertEqual(match(['a && b'], [ok('a'), ok('b'), ok('a')]), ['a && b'])
        self.assertEqual(match(['a && b'], [ok('a')]), [])

    def test_steward_prompt_requires_structured_multi_command_receipt(self):
        from tatai.core.orchestration.delegation_runtime import build_steward_handoff_prompt
        prompt = build_steward_handoff_prompt('task', dict(id='lead'), 'spec',
                                             dict(verify_commands=['a', 'b']))
        for text in ('verify_commands', 'tower_submit_result', 'verifications=[...]',
                     'status="ok"', 'status="failed"', '"blocked"', 'command/exit_code',
                     'return_to_coordinator=True', '禁止未交付直接结束回合'):
            self.assertIn(text, prompt)


class StewardContractTests(unittest.TestCase):
    handoff_args = MilestonePolicyPrimitivesTests.handoff_args

    def test_compact_json_spec_preserves_structure_and_never_slices_json(self):
        from tatai.core.orchestration import steward_contract as contract
        structured = dict(file_boundaries=['src/a.py', 'src/b.py'], files=['src/c.py'],
                          scope=['src'], scope_paths=['src/d.py'], verify_commands=['test a'],
                          verify_cmd='test b', slices=[dict(files=['src/e.py'])],
                          milestones=[dict(status='pending')], remaining_waves=['next'],
                          next_waves=['later'], pending_waves=2, remaining_milestones=['final'],
                          return_to_coordinator=True, auto_steward_handoff=False)
        payload = dict(structured, essence='说明"\\' * 2200, invariants=['约束' * 3000],
                       notes='备注' * 5000, custom_structure={'key': ['value']})
        for text in (json.dumps(payload, ensure_ascii=False),
                     '说明\n```json\n' + json.dumps(payload) + '\n```\n结尾'):
            self.assertTrue(contract.spec_looks_like_json(text))
            compact = contract.compact_json_spec_text(text)
            self.assertLessEqual(len(compact), 4000)
            result = json.loads(compact)
            for key, value in structured.items():
                self.assertEqual(result[key], value)
            self.assertEqual(result['custom_structure'], payload['custom_structure'])
        small = dict(file_boundaries=['src/a.py'])
        self.assertEqual(json.loads(contract.compact_json_spec_text(json.dumps(small))), small)
        # Structure may legitimately exceed the advisory budget: never discard it.
        huge = dict(file_boundaries=['src/' + 'x' * 5000], remaining_waves=['next'])
        self.assertEqual(json.loads(contract.compact_json_spec_text(json.dumps(huge))), huge)
        self.assertEqual(json.loads(contract.compact_json_spec_text(json.dumps(small), limit=1)), small)
        for text in ('plain text', '{broken', '[]', 'null', '```json\n{bad\n```', None):
            self.assertEqual(contract.compact_json_spec_text(text), '')
        self.assertTrue(contract.spec_looks_like_json('  {bad'))
        self.assertTrue(contract.spec_looks_like_json('text ```JSON\n{}\n```'))
        self.assertFalse(contract.spec_looks_like_json('plain text'))

    def test_corrupt_locked_json_fails_closed_even_with_wave_fallback(self):
        from tatai.core.orchestration.delegation_runtime import evaluate_auto_handoff_steward as evaluate
        args = dict(self.handoff_args(), wave_file_boundaries=['src/feature.py'],
                    wave_verify_commands=['test'])
        for text in (' {"file_boundaries": [', 'prose\n```json\n{bad\n```'):
            result = evaluate(**dict(args, locked_spec=text))
            self.assertFalse(result['allowed'])
            self.assertIn('unparseable_locked_spec', result['blocking_reasons'])
        self.assertTrue(evaluate(**dict(args, locked_spec='plain contract'))['allowed'])
        valid = '```json\n' + args['locked_spec'] + '\n```'
        self.assertTrue(evaluate(**dict(args, locked_spec=valid))['allowed'])

    def test_pending_waves_structured_values_and_all_sources(self):
        from tatai.core.orchestration import steward_contract as contract
        from tatai.core.orchestration.delegation_runtime import evaluate_auto_handoff_steward as evaluate
        declarations = [dict(auto_steward_handoff=False), dict(return_to_coordinator=True)]
        for key in ('remaining_waves', 'next_waves', 'pending_waves', 'remaining_milestones'):
            declarations.extend({key: value} for value in (['next'], ('next',), {'next': 1}, 'next', 1))
            for value in ([], (), {}, '', 0, -1, True, False, None, 0.5):
                self.assertFalse(contract.spec_has_pending_waves({key: value}))
        declarations.extend(dict(milestones=[dict(status=status)])
                            for status in ('pending', ' PLANNED ', 'todo', 'deferred', 'next'))
        declarations.extend([dict(milestones=[dict(completed=False)]),
                             dict(milestones=[dict(current=False)])])
        args = self.handoff_args()
        for declaration in declarations:
            self.assertTrue(contract.spec_has_pending_waves(declaration))
            self.assertTrue(contract.spec_has_pending_waves({'spec': declaration}))
            sources = [dict(published_spec=declaration), dict(published_spec={'spec': declaration}),
                       dict(blackboard=declaration), dict(blackboard={'spec': declaration})]
            if not any(isinstance(v, tuple) for v in declaration.values()):
                sources.extend([dict(locked_spec=json.dumps(dict(json.loads(args['locked_spec']), **declaration))),
                                dict(blackboard={'spec_text': json.dumps(declaration)}),
                                dict(blackboard={'contract': json.dumps({'spec': declaration})}),
                                dict(blackboard={'contract': declaration})])
            for source in sources:
                with self.subTest(declaration=declaration, source=source):
                    result = evaluate(**dict(args, **source))
                    self.assertFalse(result['allowed'])
                    self.assertIn('pending_waves_remaining', result['blocking_reasons'])
        for value in (None, [], 'remaining_waves: 1', {},
                      dict(return_to_coordinator=False, auto_steward_handoff=True),
                      dict(milestones=[None, 'pending', dict(status='done', completed=True, current=True)])):
            self.assertFalse(contract.spec_has_pending_waves(value))

    def test_steward_ownership_return_complete_boolean_truth_table(self):
        from tatai.core.orchestration.steward_contract import should_return_steward_without_delivery as check
        keys = ('steward_active', 'has_delivery_tag', 'turn_has_code_changes',
                'worktree_expects_delivery', 'turn_read_only', 'is_internal_control_turn')
        for values in itertools.product((False, True), repeat=len(keys)):
            options = dict(zip(keys, values))
            for current, steward in (('builder', 'builder'), ('chief', 'builder'), ('', ''), ('', 'builder')):
                expected = bool(values[0] and not values[1] and values[2] and values[3]
                                and not values[4] and not values[5] and current and current == steward)
                self.assertIs(check(current_role_id=current, steward_role_id=steward, **options), expected)
        self.assertTrue(check(steward_active=True, current_role_id='builder', steward_role_id='builder',
                              has_delivery_tag=False, turn_has_code_changes=True, worktree_expects_delivery=True))

    def test_mcp_explicit_return_remaining_waves_and_escalation_schema(self):
        def validate(name, arguments, coordinator=True):
            return control_mcp.validate_tool_call(name, arguments, is_team_session=True,
                                                  is_coordinator=coordinator)[0]
        spec = dict(essence='goal', invariants=['safe'], root_cause_or_exception='cause',
                    file_boundaries=['src/a.py'], verify_commands=['test'])
        self.assertTrue(validate('tower_publish_spec', dict(spec, return_to_coordinator=True, remaining_waves=['next'])))
        self.assertTrue(validate('tower_publish_spec', dict(spec, return_to_coordinator=False, remaining_waves=[])))
        for invalid in ('true', 1, None):
            self.assertFalse(validate('tower_publish_spec', dict(spec, return_to_coordinator=invalid)))
            self.assertFalse(validate('tower_submit_result', dict(status='ok', summary='green',
                                                                  return_to_coordinator=invalid), False))
            task = dict(task_kind='code', side_effect_class='local_isolated_write', brief='work', escalate=invalid)
            self.assertFalse(validate('tower_dispatch_tasks', dict(tasks=[task])))
        self.assertFalse(validate('tower_publish_spec', dict(spec, remaining_waves=1)))
        self.assertFalse(validate('tower_publish_spec', dict(spec, remaining_waves=[1])))
        for flag in (False, True):
            self.assertTrue(validate('tower_submit_result', dict(status='ok', summary='green',
                                                                 return_to_coordinator=flag), False))
            task = dict(task_kind='code', side_effect_class='local_isolated_write', brief='work', escalate=flag)
            self.assertTrue(validate('tower_dispatch_tasks', dict(tasks=[task])))

    def test_control_projection_explicit_return_and_escalation_are_opt_in(self):
        cfg = dict(mode='dynamic', coordinator_role='chief', roles=[role('chief'), role('builder')])
        def intent(kind, payload):
            return SimpleNamespace(kind=SimpleNamespace(value=kind), run_id='run', payload=payload)
        for flag in (None, False, True, 'true', 1):
            output = dict(status='ok', summary='green', verifications=[dict(command='test', exit_code=0)])
            if flag is not None:
                output['return_to_coordinator'] = flag
            out = bridge.project_control_intents([intent('submit_result', {'receipt': {'outputs': output}})], cfg)
            self.assertEqual(out.get('steward_return_to_coordinator', False), flag is True)
            if flag is not True:
                self.assertNotIn('steward_return_to_coordinator', out)
            self.assertEqual(out['structured_verifications'], output['verifications'])
        for flag in (None, False, True):
            task = dict(id='x', target_role='builder', task_kind='code',
                        side_effect_class='local_isolated_write', brief='work', escalation_reason='need decision')
            expected = dict(action_mode='code', escalation_reason='need decision')
            if flag is not None:
                task['escalate'] = expected['escalate'] = flag
            with patch.object(bridge, '_store', return_value=MagicMock()), \
                    patch.object(bridge.state_machine, 'select_ready_nodes', return_value=[SimpleNamespace(node_id='node')]):
                out = bridge.project_control_intents([intent('dispatch', dict(tasks=[task], task_nodes={'x': 'node'}))], cfg)
            self.assertEqual(out['delegations'][0][-1], expected)
        spec = dict(return_to_coordinator=True, remaining_waves=['second'])
        out = bridge.project_control_intents([intent('publish_spec', {'spec': spec})], cfg)
        self.assertEqual(json.loads(out['spec_text']), spec)


class DualNamespaceBoundaryTests(unittest.TestCase):
    def test_external_files_directories_and_mixed_workspace_boundaries(self):
        from tatai.core.orchestration.delegation_runtime import detect_steward_boundary_violation as check
        external = '/tmp-ext/doc-writing-guard'
        with tempfile.TemporaryDirectory() as tmp:
            paths = ['src/owned.py', str(Path(tmp) / 'src/owned.py'),
                     external + '/hooks.json', external + '/plugin.json', '/tmp-ext/skill.md']
            bounds = ['src/owned.py', external, '/tmp-ext/skill.md']
            self.assertEqual(check(paths, bounds, cwd=tmp), [])
            denied = [external + '-other/hooks.json', '/tmp-ext/skill.md.other',
                      '/tmp-ext/tests/test_outside.py', '/tmp-ext/.cache/app.py', '/',
                      '/tmp-ext/../skill.md', '/tmp-ext/skill.md\0', 'src/../owned.py', '.cache/a:b', '.cache/a\\b']
            self.assertEqual(check(denied, bounds, cwd=tmp), denied)

    def test_home_expansion_and_cleaning_keep_external_identity(self):
        from tatai.core.orchestration import steward_contract as paths
        from tatai.core.orchestration.delegation_runtime import detect_steward_boundary_violation as check
        with patch('os.path.expanduser', side_effect=lambda p: p.replace('~', '/tmp-ext/home', 1)):
            self.assertEqual(check(['/tmp-ext/home/skill.md'], ['~/skill.md']), [])
            self.assertEqual(check(['~/skill.md'], ['/tmp-ext/home/skill.md']), [])
            self.assertEqual(check(['~/.cache/log'], ['src']), ['~/.cache/log'])
            self.assertEqual(paths.canonical_boundary_path(' `"~/skill.md" (已删除/还原)` ',
                                                           allow_external=True),
                             ('ext', '/tmp-ext/home/skill.md'))
        with patch('os.path.expanduser', side_effect=lambda p: p):
            self.assertEqual(paths.canonical_boundary_path('~/skill.md', allow_external=True), ('', ''))
        for value in ('', '.', '/', '../x', '/a/../x', 'a:b', 'a\\b', 'a\0b'):
            self.assertEqual(paths.canonical_boundary_path(value, allow_external=True), ('', ''))
        self.assertFalse(paths.boundary_path_matches('ext', '/x', 'rel', '/x'))
        self.assertFalse(paths.boundary_path_matches('ext', '/x-other/a', 'ext', '/x'))
        self.assertEqual(paths.canonical_boundary_path('/tmp-ext/a'), ('', ''))

    def test_symlinks_cannot_acquire_test_cache_or_directory_authority(self):
        from tatai.core.orchestration.delegation_runtime import detect_steward_boundary_violation as check
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'workspace'
            root.mkdir()
            (root / 'linked').symlink_to('/tmp-ext/outside', target_is_directory=True)
            for suffix in ('tests/test_outside.py', '.cache/log'):
                for path in (str(root / 'linked' / suffix), 'linked/' + suffix):
                    self.assertEqual(check([path], ['src', 'linked'], cwd=str(root)), [path])
        mapping = {'/tmp-ext/guard/link.py': '/tmp-ext/outside/file.py'}
        with patch('tatai.core.orchestration.delegation_runtime.os.path.realpath',
                   side_effect=lambda p: mapping.get(p, p)):
            self.assertEqual(check(['/tmp-ext/guard/link.py'], ['/tmp-ext/guard']),
                             ['/tmp-ext/guard/link.py'])

    def test_contract_sources_and_handoff_preserve_external_coverage(self):
        from tatai.core.orchestration.delegation_runtime import (
            extract_spec_contract, resolve_steward_contract, evaluate_auto_handoff_steward as evaluate)
        external = '/tmp-ext/doc-writing-guard'
        spec = dict(file_boundaries=['src/a.py', external, '/tmp-ext/tests/test_outside.py'],
                    verify_commands=['run'])
        encoded = json.dumps(spec)
        self.assertEqual(extract_spec_contract(encoded), spec)
        self.assertEqual(extract_spec_contract('文件边界：' + external + '\n验收命令：run'),
                         dict(file_boundaries=[external], verify_commands=['run']))
        for source in (dict(locked_spec=encoded), dict(published_spec={'spec': spec}),
                       dict(wave_file_boundaries=spec['file_boundaries'], wave_verify_commands=['run']),
                       dict(blackboard={'contract': encoded})):
            self.assertEqual(resolve_steward_contract(**source)[0], spec)
        args = dict(MilestonePolicyPrimitivesTests().handoff_args(), locked_spec=encoded)
        result = evaluate(**args, covered_paths=['src', external + '/hooks.json'])
        self.assertEqual(result['uncovered_boundaries'], ['/tmp-ext/tests/test_outside.py'])
        self.assertTrue(evaluate(**args, covered_paths=['src', external + '/plugin.json',
                                                     '/tmp-ext/tests/test_outside.py'])['allowed'])
        self.assertFalse(evaluate(**args, covered_paths=['src', external + '-other/hooks.json'])['allowed'])

    def test_namespace_coverage_and_workspace_aliases(self):
        from tatai.core.orchestration import steward_contract as paths
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            root.mkdir()
            alias = Path(tmp) / 'alias'
            alias.symlink_to(root, target_is_directory=True)
            self.assertTrue(paths.path_covered_by_boundaries(str(alias / 'src/a.py'), ['src'],
                                                            workspace_roots=[str(root)]))
            self.assertFalse(paths.path_covered_by_boundaries('/tmp-ext/tests/a.py', ['tests']))
            self.assertTrue(paths.path_covered_by_boundaries('/tmp-ext/tests/a.py', ['/tmp-ext/tests']))


if __name__ == '__main__':
    unittest.main()
