"""Dependency identity contracts exercised through isolated parser, MCP and turns.

All workers are in-process fakes; no host CLI, installation or main checkout.
"""
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import teams, team_orchestrator as engine
from tatai.core.orchestration import runtime_bridge as bridge
from tatai.core.orchestration.contracts import RunRecord, TaskNode, NodeStatus
from tests.test_team_sticky_mention import TeamTurnSandbox
from tests import test_universal_delegation_runtime_e2e as helpers


def tag(attrs, brief='执行工单', target='builder'):
    return f'<tower-delegate to="{target}" {attrs}>{brief}</tower-delegate>'


def parse(text):
    return teams.parse_delegations_with_diagnostics(text, [helpers.RuntimeE2ETests.flat_runtime_config(None)['roles'][1]],
        include_fresh=True, include_verify=True, include_parallel=True, include_routing=True)


def invalid_batches():
    return [
        ('missing_dependency', tag('id="next" depends_on="gone"'), 'gone'),
        ('missing_dependency', tag('id="lost"', target='missing') + tag('id="next" depends_on="lost"'), 'lost'),
        ('duplicate_task_id', tag('id="same"') * 2, 'same'),
        ('ambiguous_dependency', tag('slice="shared"') * 2 + tag('id="next" depends_on="shared"'), 'shared'),
        ('self_dependency', tag('id="self" depends_on="self"'), 'self'),
        ('dependency_cycle', tag('id="A" depends_on="B"') + tag('id="B" depends_on="A"'), 'A'),
    ]


class DependencyBoundaryTests(unittest.TestCase):
    def test_long_identity_with_and_without_slice_and_mixed_lookup(self):
        long_id = 'long_' + 'x' * 80
        for label in ('', 'slice="display"'):
            with self.subTest(label=label):
                items, errors = parse(tag(f'id="{long_id}" {label}') + tag(f'id="next" depends_on="{long_id}"'))
                self.assertFalse(errors)
                self.assertEqual(items[0][6]['task_id'], long_id)
                self.assertEqual(items[0][6]['slice'], 'display' if label else long_id[:40])
                self.assertEqual(teams.resolve_delegation_dependency_graph(items)['deps_by_index'], [[], [0]])
        items, errors = parse(tag('id="first" slice="legacy"') + tag('id="second" slice="other"')
                              + tag('id="last" depends_on="legacy,second"'))
        self.assertFalse(errors)
        self.assertEqual(teams.resolve_delegation_dependency_graph(items)['deps_by_index'], [[], [], [0, 1]])
        # Explicit identity wins over another node's matching display label.
        items, _ = parse(tag('id="first"') + tag('slice="first"') + tag('depends_on="first"'))
        self.assertEqual(teams.resolve_delegation_dependency_graph(items)['deps_by_index'][-1], [0])

    def test_invalid_ids_are_diagnosed_not_truncated(self):
        for value in ('a b', 'a,b', 'a;b', 'a，b', 'a；b', 'x' * 129):
            with self.subTest(value=value):
                items, errors = parse(tag(f'id="{value}"'))
                self.assertFalse(items)
                self.assertEqual(errors[0]['code'], 'invalid_task_id')
                self.assertIn('id', errors[0]['reason'])
        items, errors = parse(tag(f'id="{"x" * 128}"'))
        self.assertFalse(errors)
        self.assertEqual(len(items[0][6]['task_id']), 128)

    def test_illegal_graph_diagnostics_are_specific_chinese(self):
        for code, text, name in invalid_batches():
            with self.subTest(code=code, text=text):
                items, _ = parse(text)
                graph = teams.resolve_delegation_dependency_graph(items)
                self.assertFalse(graph['ok'])
                reason = next(d['reason'] for d in graph['diagnostics'] if d['code'] == code)
                self.assertIn(name, reason)
                self.assertRegex(reason, r'[\u4e00-\u9fff]')
                self.assertIn('当前批次可用', reason)
        items, _ = parse(tag('slice="shared"') * 2)
        self.assertTrue(teams.resolve_delegation_dependency_graph(items)['ok'])

    def test_review_dependency_survives_both_preexecution_transforms(self):
        items, errors = parse(tag('id="review_exact" slice="review-display" mode="review"')
                              + tag('id="verify" mode="ops" depends_on="review_exact"'))
        self.assertFalse(errors)
        with patch.object(engine, '_turn_changed_files_since', return_value=[f'src/{i}.py' for i in range(100)]) as files, \
                patch.object(engine.review_guard, 'plan_review_shards_by_diff_budget') as planner, \
                patch.object(engine.runtime_bridge, 'cancel_dispatch_nodes') as cancel, \
                patch.object(engine.teams, 'append_ledger_entry') as ledger:
            expanded = engine._expand_oversized_review_delegations(items, root_sid='root', turn_start_seq=0,
                cwd='/tmp', turn_start_head='', review_history={})
            kept, deferred, notices = engine._deflect_unsolicited_sync_reviews('root', expanded,
                changed_files=['src/a.py'], cwd='/tmp', turn_start_head='')
        self.assertEqual(kept, items)
        self.assertIs(kept[0], items[0])
        self.assertFalse(deferred)
        self.assertFalse(notices)
        files.assert_not_called()
        planner.assert_not_called()
        cancel.assert_not_called()
        ledger.assert_not_called()
        self.assertEqual(teams.resolve_delegation_dependency_graph(kept)['deps_by_index'], [[], [0]])

    def test_checkpoint_json_roundtrip_restores_identity_and_label(self):
        items, _ = parse(tag('id="exact_identity" slice="display-label" scope="src/a.py"')
                         + tag('id="next" slice="next-label" depends_on="exact_identity"'))
        saved = json.loads(json.dumps([engine._serialize_delegation_item(item) for item in items]))
        restored = [(items[i][0], s['brief'], s['allow_cli_fallback'], s.get('effort_override'),
                     s.get('force_fresh', False), s.get('verify_mode'),
                     engine._normalize_parallel_meta(s), engine._normalize_routing_meta(s.get('routing_meta')))
                    for i, s in enumerate(saved)]
        self.assertEqual([i[6] for i in restored], [i[6] for i in items])
        self.assertEqual(teams.resolve_delegation_dependency_graph(restored)['deps_by_index'], [[], [0]])

    def test_mcp_numeric_identity_does_not_collide_with_anonymous_index_one(self):
        task = dict(task_kind='code', side_effect_class='local_isolated_write', brief='work')
        intent = bridge._translate('tower_dispatch_tasks', {'tasks': [dict(task, id='1'), task,
            dict(task, id='next', depends_on=['1'])]}, dict(run_id='run', node_id='', role_id='lead', token='token'))
        nodes = intent.payload['nodes']
        self.assertEqual(len({n['node_id'] for n in nodes}), 3)
        self.assertEqual(len(intent.payload['task_nodes']), 3)
        self.assertEqual(nodes[2]['deps'], [nodes[0]['node_id']])
        self.assertNotEqual(nodes[1]['node_id'], nodes[0]['node_id'])

    def test_mcp_canceled_upstream_prunes_all_descendants_for_both_causes(self):
        cfg = helpers.RuntimeE2ETests.flat_runtime_config(None)
        cfg['roles'].append(dict(cfg['roles'][1], id='manual', mention='manual', manual_only=True))
        base = dict(task_kind='code', side_effect_class='local_isolated_write', brief='work')
        for cause in ('manual_only', 'no_capable_role'):
            with self.subTest(cause=cause):
                bad = dict(base, id='bad', target_role='manual') if cause == 'manual_only' else dict(base, id='bad', task_kind='research')
                tasks = [dict(base, id='leaf', target_role='builder', depends_on=['middle']),
                         dict(base, id='middle', target_role='builder', depends_on=['bad']), bad,
                         dict(base, id='good', target_role='builder')]
                intent = bridge._translate('tower_dispatch_tasks', dict(tasks=tasks),
                    dict(run_id='run', node_id='', role_id='lead', token='token'))
                # Return only the canceled root to exercise projection's own transitive closure.
                bad_id = intent.payload['task_nodes']['bad']
                with patch.object(bridge, '_store', return_value=MagicMock()), \
                        patch.object(bridge.state_machine, 'select_ready_nodes', return_value=[SimpleNamespace(node_id=intent.payload['task_nodes']['good'])]), \
                        patch.object(bridge, 'cancel_dispatch_nodes', return_value=[bad_id]) as cancel:
                    out = bridge.project_control_intents([intent], cfg)
                self.assertEqual([n['task_id'] for n in out['dag_nodes']], ['good'])
                self.assertEqual([d[6]['task_id'] for d in out['delegations']], ['good'])
                self.assertFalse(out['has_dependencies'])
                self.assertEqual(cancel.call_args.kwargs['reason'], cause)
                self.assertEqual(sum(d.get('code') == 'canceled_dependency' for d in out['delegation_diagnostics']), 2)


class DependencyTurnTests(TeamTurnSandbox, unittest.TestCase):
    install_config = helpers.RuntimeE2ETests.install_config
    run_inline = helpers.RuntimeE2ETests.run_inline
    flat_runtime_config = helpers.RuntimeE2ETests.flat_runtime_config

    def setUp(self):
        super().setUp()
        self.board.read_markers = {}
        self.enterContext(patch.object(engine, '_is_codex_cli_available', return_value=True))
        self.enterContext(patch.object(engine.app_server_bridge, 'resolve_aiden_model_availability',
            side_effect=lambda model, **kw: dict(available=True, reason='', model=model, provider=model.partition('/')[0])))
        self.enterContext(patch.object(engine.app_server_bridge, 'resolve_aiden_gemini_route', return_value=dict(available=True)))

    def ledger(self, kind):
        return [e for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == kind]

    def test_incident_parallel_code_then_ops_precise_handoff_and_labels(self):
        cfg = self.flat_runtime_config()
        cfg['roles'].append(dict(cfg['roles'][1], id='builder2', mention='builder2', name='builder2'))
        self.install_config(cfg)
        issued = False
        barrier = threading.Barrier(2, timeout=5)
        finished = set()
        lock = threading.Lock()
        def execute(role, prompt, instruction, *args, **kwargs):
            nonlocal issued
            if role['id'] == 'lead':
                if issued: return ('已核验并完成。<tower-no-proposal/>', None)
                issued = True
                return (tag('id="fix_hook_gate" slice="hook-gate" mode="code" scope="src/hook.py"', '修复 hook')
                    + tag('id="fix_async_review" slice="async-review" mode="code" scope="src/review.py"', '修复 review', target='builder2')
                    + tag('id="verify" mode="ops" depends_on="fix_hook_gate, fix_async_review"', '核验', target='sensor'), None)
            if role['id'] in ('builder', 'builder2'):
                barrier.wait()
                with lock: finished.add(role['id'])
                return (f'evidence-{role["id"]} 定向通过', None)
            self.assertEqual(finished, {'builder', 'builder2'})
            self.assertEqual(instruction, '核验')
            for anchor in ('evidence-builder', 'evidence-builder2', 'fix_hook_gate', 'fix_async_review', 'node_receipt'):
                self.assertIn(anchor, prompt)
            return ('下游验收通过。', None)
        worker = Mock(side_effect=execute)
        self.run_inline(worker, prompt='修复并核验', request_id='incident')
        self.assertEqual(self.state()['last_turn_outcome'], 'completed')
        self.assertEqual(sorted(c.args[0]['id'] for c in worker.call_args_list), ['builder', 'builder2', 'lead', 'lead', 'sensor'])
        labels = {e['meta'].get('slice_label') for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'handoff'}
        self.assertTrue({'hook-gate', 'async-review'} <= labels)
        stats = self.ledger('dag_execution_summary')[-1]['meta']
        self.assertEqual(stats['dep_edge_count'], 2)
        self.assertEqual(stats['targeted_handoff_count'], 1)

    def test_long_and_mixed_dependency_names_execute_with_precise_handoff(self):
        long_id = 'task_' + 'z' * 80
        for attrs, dependency in ((f'id="{long_id}"', long_id),
                                  (f'id="{long_id}" slice="short"', long_id),
                                  ('id="exact" slice="legacy"', 'legacy')):
            with self.subTest(attrs=attrs):
                self.install_config(self.flat_runtime_config())
                issued = False
                def execute(role, prompt, instruction, *args, **kwargs):
                    nonlocal issued
                    if role['id'] == 'lead':
                        if issued: return ('已完成。<tower-no-proposal/>', None)
                        issued = True
                        return (tag(attrs + ' mode="code"', '上游')
                                + tag(f'id="next" mode="ops" depends_on="{dependency}"', '下游', target='sensor'), None)
                    if role['id'] == 'builder': return ('唯一上游证据', None)
                    self.assertIn('唯一上游证据', prompt)
                    self.assertIn(long_id if dependency == long_id else 'exact', prompt)
                    self.assertEqual(instruction, '下游')
                    return ('核验通过', None)
                worker = Mock(side_effect=execute)
                self.run_inline(worker, prompt='执行并核验')
                self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], ['lead', 'builder', 'sensor', 'lead'])
                self.assertEqual(self.state()['last_turn_outcome'], 'completed')
                self.assertFalse(self.ledger('delegation_parse_rejected'))

    def test_all_illegal_graphs_retry_then_execute_corrected_batch(self):
        for code, malformed, name in invalid_batches():
            with self.subTest(code=code, malformed=malformed):
                self.install_config(self.flat_runtime_config())
                leads = []
                workers = []
                def execute(role, prompt, instruction, *args, **kwargs):
                    if role['id'] == 'lead':
                        leads.append(instruction)
                        if len(leads) == 1: return (malformed, None)
                        if len(leads) == 2:
                            self.assertIn(name, instruction)
                            self.assertIn('重新下发', instruction)
                            return (tag('id="fixed" mode="code"'), None)
                        return ('已完成。<tower-no-proposal/>', None)
                    workers.append(role['id'])
                    self.assertEqual(len(leads), 2, '非法批次不得部分执行')
                    return ('修复通过', None)
                self.run_inline(Mock(side_effect=execute), prompt='完成修复')
                self.assertEqual(workers, ['builder'])
                self.assertEqual(self.state()['last_turn_outcome'], 'completed')
                rejected = self.ledger('delegation_parse_rejected')
                self.assertEqual(len(rejected), 1)
                self.assertIn(code, [d['code'] for d in rejected[0]['meta']['parse_diagnostics']])
                self.assertNotIn('Invalid task dependency graph', str(self.state()))

    def test_all_illegal_graphs_retry_limit_checkpoint_and_resume(self):
        for code, malformed, name in invalid_batches():
            with self.subTest(code=code, malformed=malformed):
                self.install_config(self.flat_runtime_config())
                worker = Mock(return_value=(malformed, None))
                self.run_inline(worker, prompt='完成修复')
                self.assertEqual(worker.call_count, engine._DELEGATION_PARSE_REJECTION_LIMIT + 1)
                self.assertTrue(all(c.args[0]['id'] == 'lead' for c in worker.call_args_list))
                cp = self.state()['checkpoint']
                self.assertEqual(cp['kind'], 'delegation_parse_error')
                self.assertIn(code, [d['code'] for d in cp['parse_diagnostics']])
                self.assertIn(name, cp['reason'])
                self.assertNotIn('Invalid task dependency graph', cp['reason'])
                repaired = Mock(side_effect=[(tag('id="fixed"'), None), ('定向通过', None), ('已完成。<tower-no-proposal/>', None)])
                self.run_inline(repaired, prompt='', resume_checkpoint=True)
                self.assertEqual([c.args[0]['id'] for c in repaired.call_args_list], ['lead', 'builder', 'lead'])
                self.assertEqual(self.state()['last_turn_outcome'], 'completed')
                self.assertIsNone(self.state()['checkpoint'])

    def test_unrelated_parse_failure_keeps_independent_work_and_warning(self):
        self.install_config(self.flat_runtime_config())
        worker = Mock(side_effect=[(tag('id="good"') + tag('id="bad"', target='missing'), None),
                                  ('独立工单通过', None), ('独立工单完成，另有派单失败。<tower-no-proposal/>', None)])
        self.run_inline(worker, prompt='完成修复')
        self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], ['lead', 'builder', 'lead'])
        self.assertIn('派单解析失败', worker.call_args_list[-1].args[2])
        self.assertIn('独立工单通过', worker.call_args_list[-1].args[2])
        self.assertEqual(len(self.ledger('delegation_parse_warning')), 1)
        self.assertFalse(self.ledger('delegation_parse_rejected'))

    def test_mcp_cross_wave_completed_upstream_passes_turn_topology(self):
        self.install_config(self.flat_runtime_config())
        run_id = self.sid + ':cross-wave'
        with bridge.closing(bridge._store()) as store:
            store.create_run(RunRecord(run_id, self.sid))
            store.add_nodes(run_id, [TaskNode('upstream', status=NodeStatus.COMPLETED)])
        items, _ = parse(tag('id="downstream" mode="ops" depends_on="upstream"'))
        item = (dict(self.cfg['roles'][2], _orch_node_id='downstream', action_mode='ops'), *items[0][1:])
        projection = dict(delegations=[item], dag_nodes=[dict(node_id='downstream', task_id='downstream',
            depends_on=['upstream'], delegation=item, task=dict(task_kind='ops'))], has_dependencies=True,
            delegation_diagnostics=[], cancel_tasks=[], spec_text='', design_confirm_requested=False,
            design_confirm_summary='', step_status=None, step_progress='', verdict=None, verdict_reason='', async_handoff=None, probe_directive=None)
        intent = SimpleNamespace(kind=SimpleNamespace(value='dispatch'))
        leads = 0
        def execute(role, prompt, instruction, *args, **kwargs):
            nonlocal leads
            if role['id'] == 'lead':
                leads += 1
                return ('派单' if leads == 1 else '已完成。<tower-no-proposal/>', None)
            return ('跨波次验证通过', None)
        # Exercise the real turn's MCP projection intake and topological admission;
        # the completed node is real, only the transport envelope is substituted.
        original = engine._execute_role_step
        def step(*args, **kwargs):
            res = original(*args, **kwargs)
            if args[3]['id'] == 'lead' and leads == 1:
                res['orchestration_run_id'] = run_id
            return res
        with patch.object(bridge, 'finish_current_step', side_effect=[[intent], [], []]), \
                patch.object(bridge, 'project_control_intents', return_value=projection), \
                patch.object(engine, '_execute_role_step', side_effect=step):
            worker = Mock(side_effect=execute)
            self.run_inline(worker, prompt='跨波次核验')
        self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], ['lead', 'sensor', 'lead'])
        self.assertFalse(self.ledger('delegation_parse_rejected'))
        self.assertEqual(self.state()['last_turn_outcome'], 'completed')
        self.assertEqual(bridge.completed_node_ids(run_id), {'upstream', 'downstream'})


if __name__ == '__main__':
    unittest.main()
