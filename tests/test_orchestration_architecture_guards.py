"""Mechanical anti-regression gates for the host-neutral orchestration core."""
import ast
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import eval_team_health
from tatai.core import prompts, teams
from tatai.core.orchestration import policy, control_mcp
from tatai.core.orchestration.contracts import (
    DeliveryState, NodeStatus, RecoveryAction, RunRecord, RunStatus, SideEffectClass, TaskNode)
from tatai.core.orchestration.store import OrchestrationStore
from tatai.core.orchestration.state_machine import plan_recovery, can_auto_merge_or_deploy

ROOT = Path(__file__).resolve().parents[1] / 'tatai/core/orchestration'
BRIDGE_OR_INIT = frozenset({'__init__', 'runtime_bridge'})
REQUIRED_KERNEL_MODULES = frozenset({
    'contracts', 'store', 'state_machine', 'cow_worktree', 'control_mcp',
    'policy', 'context_store', 'dag_executor', 'trace', 'desktop_auth',
    'effectiveness',
})
NO_RE_EXCLUDED = frozenset({'policy'})
FORBIDDEN = ('tatai.hosts', 'tatai.core.team_orchestrator', 'tatai.core.teams',
             'app_server_bridge', 'claude_launch', 'antigravity_launch', 'antigravity_app_sidecar')


def discover_kernel_modules():
    return tuple(sorted(
        path.stem for path in ROOT.glob('*.py') if path.stem not in BRIDGE_OR_INIT
    ))


def imported_modules(tree):
    result = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # Resolve relative imports from tatai.core.orchestration as well.
            base = '.'.join(('tatai', 'core', 'orchestration')[:4-node.level]) if node.level else ''
            module = '.'.join(part for part in (base, node.module) if part)
            result.append(module)
            result.extend(module + '.' + alias.name for alias in node.names)
    return result


class ArchitectureGuards(unittest.TestCase):
    def test_dependency_direction_and_size(self):
        modules = discover_kernel_modules()
        self.assertTrue(
            REQUIRED_KERNEL_MODULES.issubset(set(modules)),
            f'Missing expected orchestration kernel modules: {sorted(REQUIRED_KERNEL_MODULES - set(modules))}',
        )
        all_py_stems = {path.stem for path in ROOT.glob('*.py')} - BRIDGE_OR_INIT
        self.assertEqual(set(modules), all_py_stems)
        for name in modules:
            source = (ROOT / (name + '.py')).read_text()
            tree = ast.parse(source)
            with self.subTest(module=name):
                self.assertLessEqual(len(source.splitlines()), 650)
                for module in imported_modules(tree):
                    self.assertFalse(any(module == p or module.startswith(p + '.') for p in FORBIDDEN), module)
                    if name not in NO_RE_EXCLUDED:
                        self.assertNotIn('re', module.split('.'))
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.assertLessEqual(node.end_lineno - node.lineno + 1, 120, node.name)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str):
                        self.assertNotIn(node.value.lower(),
                                         ('codex', 'claude', 'antigravity', '3-1', '2-2', '2-1', '1-2'))
                        self.assertNotIn('<tower-', node.value)
                        self.assertFalse(node.value.lower().startswith(
                            ('gpt-', 'gemini-', 'claude-', 'neon-', 'aiden_gw/')), node.value)
        bridge_source = (ROOT / 'runtime_bridge.py').read_text()
        bridge_tree = ast.parse(bridge_source)
        self.assertLessEqual(len(bridge_source.splitlines()), 600)
        for node in ast.walk(bridge_tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertLessEqual(node.end_lineno - node.lineno + 1, 120, f'runtime_bridge.{node.name}')

    def test_import_scanner_cannot_bypass_relative_or_from_imports(self):
        for source, target in [('from .. import teams', 'tatai.core.teams'),
                               ('from tatai import hosts', 'tatai.hosts'),
                               ('from . import re', 'tatai.core.orchestration.re')]:
            self.assertIn(target, imported_modules(ast.parse(source)))

    def test_prompt_lifecycle_budget(self):
        for context in ({'is_cold_session': True}, {'session_rotated': True},
                        {'compaction_count': 2, 'last_injected_compaction_count': 1}):
            static = policy.build_lifecycle_context(**context)['static_rules']
            self.assertGreater(len(static), 0)
            self.assertLessEqual(len(static), 1200)
        self.assertEqual(policy.build_lifecycle_context(
            compaction_count=2, last_injected_compaction_count=2)['static_rules'], '')

    def test_outer_compact_prompt_budget_and_hot_zero_overhead(self):
        self.assertEqual(teams.COMPACT_PROMPT_RULES_VERSION, '8')
        config = teams.tiered_dev_preset()
        cases = [('3-1', dict(is_coordinator=True)), ('2-2', dict(is_coordinator=True)),
                 ('2-2', dict(action_mode='review')), ('2-1', dict(action_mode='code')),
                 ('1-2', dict(action_mode='ops')), ('operator', {}), ('qa', {})]
        cases += [(role['id'], {}) for role in config['roles']]
        for role_id, options in cases:
            with self.subTest(role=role_id, options=options):
                role = next(r for r in config['roles'] if r['id'] == role_id)
                state = dict(enabled=True, blackboard_text='', blackboard_version=0,
                             is_cold_session=True, rules_version=teams.COMPACT_PROMPT_RULES_VERSION,
                             visual_rules_version=teams.COMPACT_VISUAL_RULES_VERSION)
                with patch.object(teams, 'list_ledger_entries', return_value=[]), \
                        patch.object(teams, 'supports_interactive_archive_binding', return_value=False):
                    prompt, _ = teams.build_worker_prompt_with_delta(
                        'outer-guard', config, role, 'task', lifecycle_state=state, **options)
                    self.assertGreater(len(state['static_rules']) + state['outer_rules_chars'], 0)
                    self.assertLessEqual(len(state['static_rules']), policy.COLD_RULES_CHAR_BUDGET)
                    self.assertLessEqual(state['outer_rules_chars'], teams.OUTER_COMPACT_RULES_CHAR_BUDGET)
                    self.assertEqual(teams.OUTER_COMPACT_RULES_CHAR_BUDGET, 750)
                    self.assertNotIn('<tower-', state['static_rules'])
                    # Transport envelopes and role/task payloads are not static rules.
                    rules = teams.compact_static_rules_for_role(
                        role, rules_injected=True, is_coordinator=options.get('is_coordinator', False),
                        is_first_line=role_id == '2-2',
                        is_review_step=options.get('action_mode') == 'review',
                        action=options.get('action_mode', ''))
                    if state['visual_guidance_injected']:
                        rules.append(prompts.compact_visual_guidance_text())
                    if options.get('is_coordinator'):
                        rules.append(teams._COMPACT_SCHEDULE_WATCH_RULE)
                    self.assertEqual(state['outer_rules_chars'], sum(map(len, rules)))
                    coordinator = options.get('is_coordinator', False)
                    self.assertEqual('<tower-no-proposal/>' in ''.join(rules),
                                     coordinator and role_id == '3-1')
                    self.assertTrue(all(rule in prompt for rule in rules))
                    self.assertEqual('摸底合并为 1–2 次批量只读' in prompt,
                                     coordinator and role_id == '3-1')
                    self.assertEqual('2–3 个轻重均衡小片并发' in prompt,
                                     coordinator and role_id == '3-1')
                    self.assertEqual('同类读查与改码合并批量完成' in prompt,
                                     options.get('action_mode') in ('code', 'ops') or role_id == 'qa')
                    if coordinator and role_id == '2-2':
                        for required in ('≤4 生产文件/≤2 子系统', '在改码或长耗时执行前',
                                         '禁先硬扛再撞线移交', '派低阶并发取证', '原生子代理默认关闭'):
                            self.assertIn(required, prompt)
                    if coordinator and role_id == '3-1':
                        for required in ('充裕额度可写角色', '同角色多槽并发',
                                         '无活跃 <tower-spec>', '显式附 verify_cmd'):
                            self.assertIn(required, prompt)
                    state['is_cold_session'] = False
                    hot, _ = teams.build_worker_prompt_with_delta(
                        'outer-guard', config, role, 'task', lifecycle_state=state, **options)
                    self.assertEqual(state['static_rules'], '')
                    self.assertEqual(state['outer_rules_chars'], 0)
                    self.assertTrue(all(rule not in hot for rule in rules))

    def test_cold_review_rules_have_one_nonblocking_contract(self):
        for obsolete in ('自动合回或部署优先自动审查', '异步审查 CLEAN 前禁止自动合回或部署'):
            self.assertNotIn(obsolete, policy._COLD_RULES)
        for required in ('常规改动定向自测达标即收口', '非阻塞后台审查',
                         '仅实锤 P0/P1 拦回', '仅用户明令或高危并发安全核心大改才主路径派同步审查'):
            self.assertIn(required, policy._COLD_RULES)
        self.assertLessEqual(len(policy._COLD_RULES), policy.COLD_RULES_CHAR_BUDGET)

    def test_health_gate_each_dimension_blocks(self):
        base = {'end_to_end_with_rework_ms': 100, 'gemini_scarce': 100, 'defect_escape_rate': .1}
        self.assertTrue(eval_team_health.evaluate_rollout_gate(base, base)['ok'])
        for key, value in [('end_to_end_with_rework_ms', 106), ('gemini_scarce', 106),
                           ('defect_escape_rate', .12)]:
            gate = eval_team_health.evaluate_rollout_gate(base, dict(base, **{key: value}))
            self.assertFalse(gate['ok'])
            self.assertEqual([r['metric'] for r in gate['regressions']], [key])

    def test_external_unknown_and_exception_pause(self):
        def broken(node):
            raise RuntimeError('probe failed')
        for probe in (lambda node: 'unknown', broken):
            with tempfile.TemporaryDirectory() as tmp:
                store = OrchestrationStore(str(Path(tmp) / 'state.db'))
                try:
                    store.create_run(RunRecord('run', 'root'))
                    store.add_nodes('run', [TaskNode('external', side_effect_class=SideEffectClass.EXTERNAL_SIDE_EFFECT,
                                                     idempotency_key='unique', status=NodeStatus.RUNNING)])
                    decision = plan_recovery(store, 'run', probe_fn=probe)[0]
                    self.assertEqual(decision.action, RecoveryAction.PAUSE_FOR_HUMAN)
                    self.assertEqual(store.get_node('external').status, NodeStatus.PAUSED_NEEDS_HUMAN)
                finally:
                    store.close()

    def test_review_states_cannot_merge_or_deploy(self):
        for state in (DeliveryState.PREVIEW_PENDING_REVIEW, DeliveryState.BLOCKED_BY_REVIEW):
            self.assertFalse(can_auto_merge_or_deploy(RunRecord(
                'run', 'root', status=RunStatus.COMPLETED, delivery_state=state))[0])
        self.assertEqual(policy.classify_review_tier(['src/auth.py']), 'async_gated_merge')
        self.assertEqual(policy.classify_review_tier(['src/basic.py'], auto_merge_or_deploy_planned=True),
                         'async_gated_merge')
        self.assertEqual(policy.classify_review_tier([], force_sync_blocking=True), 'sync_blocking')

    def test_nonteam_tools_are_hidden_and_calls_denied(self):
        for coordinator in (True, False):
            self.assertEqual(control_mcp.tools_for_context(is_team_session=False,
                                                          is_coordinator=coordinator), [])
            for tool in control_mcp.ORCHESTRATION_TOOLS:
                self.assertFalse(control_mcp.validate_tool_call(tool['name'], {}, is_team_session=False,
                                                               is_coordinator=coordinator)[0])
            called = []
            server = control_mcp.OrchestrationMCPServer(lambda *args: called.append(args),
                step_token='token', is_team_session=False, is_coordinator=coordinator)
            response = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                      'params': {'name': 'tower_publish_spec', 'arguments': {}}})
            self.assertTrue(response['result']['isError'])
            self.assertEqual(called, [])
