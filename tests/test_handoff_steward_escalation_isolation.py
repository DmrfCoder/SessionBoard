"""First-principles tests for upward escalation vs downward steward handoff isolation."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from tatai import paths
from tatai.core import team_orchestrator as engine, teams
from tatai.core.orchestration import control_mcp, runtime_bridge as bridge
from tatai.core.orchestration.contracts import NodeStatus, RunRecord, TaskNode
from tatai.core.orchestration.store import OrchestrationStore
from tests.test_universal_delegation_runtime_e2e import RuntimeSandbox


def _tiered_cfg():
    return {
        'mode': 'dynamic',
        'name': 'tiered',
        'entry_role': '2-2',
        'coordinator_role': '3-1',
        'auto_steward_handoff': False,
        'orchestration_control_enabled': True,
        'roles': [
            {'id': '3-1', 'name': '架构总控', 'mention': '3-1', 'level': '3-1',
             'host': 'claude', 'model': 'fable', 'permission_mode': 'write',
             'can_delegate': True, 'enabled': True},
            {'id': '2-2', 'name': '方向骨干', 'mention': '2-2', 'level': '2-2',
             'host': 'claude', 'model': 'fable', 'permission_mode': 'write',
             'can_delegate': True, 'enabled': True},
            {'id': '2-1', 'name': '资深研发', 'mention': '2-1', 'level': '2-1',
             'host': 'codex', 'model': 'gpt-5', 'permission_mode': 'write',
             'action_mode': 'code', 'can_delegate': False, 'enabled': True},
            {'id': '1-2', 'name': '查证助手', 'mention': '1-2', 'level': '1-2',
             'host': 'antigravity', 'model': 'gemini', 'permission_mode': 'read_only',
             'action_mode': 'research', 'can_delegate': False, 'enabled': True},
        ],
    }


class TestHandoffStewardEscalationIsolation(RuntimeSandbox, unittest.TestCase):
    def test_static_mcp_schema_and_dispatch_validation_separate_escalate_and_steward(self):
        props = control_mcp.TASK_SCHEMA['properties']
        self.assertIn('description', props['escalate'])
        self.assertIn('description', props['handoff_steward'])

        def validate(tasks):
            return control_mcp.validate_tool_call(
                'tower_dispatch_tasks', {'tasks': tasks},
                is_team_session=True, is_coordinator=True,
            )

        # Mutually exclusive flags must fail fast.
        ok, res = validate([dict(
            task_kind='code', side_effect_class='local_isolated_write',
            brief='x', escalate=True, handoff_steward=True,
        )])
        self.assertFalse(ok)
        self.assertEqual(res['error'], 'validation_failed')

        # Escalation must be a single task without dependencies.
        ok, _ = validate([dict(
            task_kind='plan', side_effect_class='read_only_idempotent',
            brief='up', escalate=True, depends_on=['a'],
        )])
        self.assertFalse(ok)
        ok, _ = validate([
            dict(id='a', task_kind='plan', side_effect_class='read_only_idempotent', brief='up', escalate=True),
            dict(id='b', task_kind='research', side_effect_class='read_only_idempotent', brief='r'),
        ])
        self.assertFalse(ok)
        ok, _ = validate([dict(
            task_kind='plan', side_effect_class='read_only_idempotent',
            brief='up', target_role='3-1', escalate=True,
        )])
        self.assertTrue(ok)

        # Downward steward handoff must reject read-only / plan / research / review tasks.
        for bad_task in (
            dict(task_kind='plan', side_effect_class='local_isolated_write', brief='plan', handoff_steward=True),
            dict(task_kind='plan', side_effect_class='read_only_idempotent', brief='plan', handoff_steward=True),
            dict(task_kind='research', side_effect_class='read_only_idempotent', brief='r', handoff_steward=True),
            dict(task_kind='review', side_effect_class='read_only_idempotent', brief='rev', handoff_steward=True),
            dict(task_kind='code', side_effect_class='read_only_idempotent', brief='c', handoff_steward=True),
        ):
            with self.subTest(bad_task=bad_task):
                ok, res = validate([bad_task])
                self.assertFalse(ok)
                self.assertEqual(res['error'], 'validation_failed')

        # Writable execution task remains valid statically.
        ok, _ = validate([dict(
            task_kind='code', side_effect_class='local_isolated_write',
            brief='execute', handoff_steward=True,
        )])
        self.assertTrue(ok)

    def test_resolve_execution_steward_role_rejects_higher_or_coordinator_explicit_target(self):
        cfg = _tiered_cfg()
        # Frontline 2-2 cannot pick senior coordinator 3-1 as a downward execution steward.
        self.assertIsNone(teams.resolve_execution_steward_role(cfg, '2-2', explicit_role_id='3-1'))
        # Junior 2-1 cannot pick higher rank 2-2.
        self.assertIsNone(teams.resolve_execution_steward_role(cfg, '2-1', explicit_role_id='2-2'))
        # Senior coordinator 3-1 CAN pick 2-1 or 2-2.
        self.assertEqual(teams.resolve_execution_steward_role(cfg, '3-1', explicit_role_id='2-1')['id'], '2-1')
        self.assertEqual(teams.resolve_execution_steward_role(cfg, '3-1', explicit_role_id='2-2')['id'], '2-2')
        # Frontline 2-2 CAN pick subordinate 2-1.
        self.assertEqual(teams.resolve_execution_steward_role(cfg, '2-2', explicit_role_id='2-1')['id'], '2-1')

    def test_invoke_control_fails_fast_without_creating_ghost_pending_nodes(self):
        self.install_config(_tiered_cfg())
        data_dir = paths.DATA_DIR
        # 1. Frontline 2-2 tries handoff_steward=True toward 3-1 -> must fail fast, 0 nodes created.
        env_22 = bridge.begin_step_control_session(
            self.sid, '2-2', is_coordinator=True, run_id=f'{self.sid}:req1',
        )
        tok_22 = env_22['TOWER_TEAM_STEP_TOKEN']
        res = bridge.invoke_control(tok_22, 'tower_dispatch_tasks', {'tasks': [{
            'id': 'wrong-handoff', 'target_role': '3-1', 'task_kind': 'code',
            'side_effect_class': 'local_isolated_write', 'brief': 'take over',
            'handoff_steward': True, 'scope_paths': ['src/a.py'],
        }]}, data_dir=data_dir)
        self.assertFalse(res['ok'])
        self.assertEqual(res['error'], 'validation_failed')
        self.assertIn('escalate', json.dumps(res, ensure_ascii=False))
        with closing(OrchestrationStore(data_dir / 'orchestration.sqlite3')) as store:
            self.assertEqual(store.list_nodes(f'{self.sid}:req1'), [])

        # 2. Frontline 2-2 tries escalate=True toward non-coordinator 2-1 -> fail fast.
        res = bridge.invoke_control(tok_22, 'tower_dispatch_tasks', {'tasks': [{
            'id': 'bad-esc', 'target_role': '2-1', 'task_kind': 'plan',
            'side_effect_class': 'read_only_idempotent', 'brief': 'esc',
            'escalate': True,
        }]}, data_dir=data_dir)
        self.assertFalse(res['ok'])
        with closing(OrchestrationStore(data_dir / 'orchestration.sqlite3')) as store:
            self.assertEqual(store.list_nodes(f'{self.sid}:req1'), [])

        # 3. Frontline 2-2 corrects to escalate=True toward 3-1 -> accepted cleanly!
        res = bridge.invoke_control(tok_22, 'tower_dispatch_tasks', {'tasks': [{
            'id': 'good-esc', 'target_role': '3-1', 'task_kind': 'plan',
            'side_effect_class': 'read_only_idempotent', 'brief': 'design',
            'escalate': True,
        }]}, data_dir=data_dir)
        self.assertTrue(res['ok'])
        self.assertEqual(len(res['accepted_node_ids']), 1)

        # 4. Coordinator 3-1 tries handoff_steward=True without spec/boundaries -> fail fast, 0 nodes!
        env_31 = bridge.begin_step_control_session(
            self.sid, '3-1', is_coordinator=True, run_id=f'{self.sid}:req2',
        )
        tok_31 = env_31['TOWER_TEAM_STEP_TOKEN']
        res = bridge.invoke_control(tok_31, 'tower_dispatch_tasks', {'tasks': [{
            'id': 'no-spec', 'target_role': '2-1', 'task_kind': 'code',
            'side_effect_class': 'local_isolated_write', 'brief': 'build',
            'handoff_steward': True,
        }]}, data_dir=data_dir)
        self.assertFalse(res['ok'])
        self.assertIn('file_boundaries', json.dumps(res, ensure_ascii=False))
        with closing(OrchestrationStore(data_dir / 'orchestration.sqlite3')) as store:
            self.assertEqual(store.list_nodes(f'{self.sid}:req2'), [])

        # 5. Coordinator 3-1 tries escalate=True -> fail fast!
        res = bridge.invoke_control(tok_31, 'tower_dispatch_tasks', {'tasks': [{
            'id': 'coord-esc', 'target_role': '2-1', 'task_kind': 'plan',
            'side_effect_class': 'read_only_idempotent', 'brief': 'esc',
            'escalate': True,
        }]}, data_dir=data_dir)
        self.assertFalse(res['ok'])

        # 6. Coordinator 3-1 publishes spec first, then handoff_steward=True -> succeeds!
        pub = bridge.invoke_control(tok_31, 'tower_publish_spec', {
            'essence': 'auto sync',
            'invariants': ['no silent loss'],
            'root_cause_or_exception': 'none',
            'file_boundaries': ['src/sync.py'],
            'verify_commands': ['pytest tests/test_sync.py'],
        }, data_dir=data_dir)
        self.assertTrue(pub['ok'])
        res = bridge.invoke_control(tok_31, 'tower_dispatch_tasks', {'tasks': [{
            'id': 'with-spec', 'target_role': '2-1', 'task_kind': 'code',
            'side_effect_class': 'local_isolated_write', 'brief': 'build',
            'handoff_steward': True,
        }]}, data_dir=data_dir)
        self.assertTrue(res['ok'])

    def test_e2e_frontline_upward_steward_tag_escalates_cleanly_without_breaking_chain(self):
        self.install_config(_tiered_cfg())

        def execute(role, prompt, *args, **kwargs):
            if role['id'] == '2-2':
                return ('线上密钥已写入，移交架构设计。<tower-delegate to="3-1" handoff="steward">请设计自动同步方案</tower-delegate>', None)
            return ('@3-1 已接管并给出架构方案。<tower-no-proposal/>', None)

        worker = Mock(side_effect=execute)
        self.run_inline(worker, prompt='按建议写入密钥并推进自动同步', request_id='req-upward-tag')
        called_roles = [c.args[0]['id'] for c in worker.call_args_list]
        self.assertEqual(called_roles, ['2-2', '3-1'])
        entries = teams.list_ledger_entries(self.sid)
        self.assertFalse(any(e['meta'].get('kind') == 'steward_handoff_rejected' for e in entries))
        self.assertTrue(any(e['entry_kind'] == 'handoff' and e['meta'].get('escalated') for e in entries))

    def test_e2e_downward_steward_rejection_suppresses_false_draft_cancels_nodes_and_allows_recovery(self):
        cfg = _tiered_cfg()
        cfg['entry_role'] = '3-1'
        self.install_config(cfg)
        step_num = {'3-1': 0}
        prompts_seen = []

        def execute(role, prompt, *args, **kwargs):
            if role['id'] == '3-1':
                step_num['3-1'] += 1
                prompts_seen.append(prompt)
                if step_num['3-1'] == 1:
                    return (
                        '已经交给 @2-1 执行领班统筹。\n'
                        '<tower-delegate to="2-1" handoff="steward">实现自动同步</tower-delegate>',
                        None,
                    )
                return (
                    '<tower-spec>{"essence":"auto sync","file_boundaries":["src/sync.py"],"verify_commands":["pytest"]}</tower-spec>\n'
                    '契约已锁定，正式下交 @2-1。\n'
                    '<tower-delegate to="2-1" handoff="steward">按契约实现并验收</tower-delegate>',
                    None,
                )
            return ('@2-1 执行领班已完成编码和验收。<tower-step-status>ok</tower-step-status>', None)

        worker = Mock(side_effect=execute)
        self.run_inline(worker, prompt='实现自动同步', request_id='req-steward-recover')
        called_roles = [c.args[0]['id'] for c in worker.call_args_list]
        self.assertEqual(called_roles, ['3-1', '3-1', '2-1'])
        entries = teams.list_ledger_entries(self.sid)
        role_replies = [e['text'] for e in entries if e['entry_kind'] == 'role_reply']
        # False rejected draft must NEVER leak to user-visible role_reply ledger.
        self.assertFalse(any('已经交给 @2-1 执行领班统筹' in text for text in role_replies))
        # Recovery prompt must explain the cancellation and allow retrying after locking spec.
        self.assertIn('不会展示给用户', prompts_seen[1])
        self.assertTrue(any(e['meta'].get('kind') == 'steward_handoff_rejected' for e in entries))
        self.assertTrue(any(e['meta'].get('steward_handoff') for e in entries))

    def test_e2e_mcp_frontline_self_corrects_on_fail_fast_and_hands_off_to_architect(self):
        self.install_config(_tiered_cfg())
        mcp_errors = []

        def execute(role, prompt, *args, **kwargs):
            env = bridge.current_control_env()
            token = env.get('TOWER_TEAM_STEP_TOKEN')
            if role['id'] == '2-2':
                self.assertTrue(token)
                # Simulate model initially picking handoff_steward=True toward 3-1 (exact req_mydwkcer bug).
                bad = bridge.invoke_control(token, 'tower_dispatch_tasks', {'tasks': [{
                    'id': 'snaptrade-autosync', 'target_role': '3-1', 'task_kind': 'plan',
                    'side_effect_class': 'local_isolated_write', 'brief': '设计自动同步方案',
                    'handoff_steward': True,
                }]})
                mcp_errors.append(bad)
                # Model immediately self-corrects in the same step to escalate=True!
                good = bridge.invoke_control(token, 'tower_dispatch_tasks', {'tasks': [{
                    'id': 'snaptrade-autosync', 'target_role': '3-1', 'task_kind': 'plan',
                    'side_effect_class': 'read_only_idempotent', 'brief': '设计自动同步方案',
                    'escalate': True,
                }]})
                self.assertTrue(good['ok'])
                return ('线上密钥已写入，已升级交给 @3-1 统筹方案与开发。', None)
            return ('@3-1 已接管并给出自动同步架构方案。<tower-no-proposal/>', None)

        worker = Mock(side_effect=execute)
        self.run_inline(worker, prompt='按建议写入密钥并推进自动同步', request_id='req-mcp-recover')
        self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], ['2-2', '3-1'])
        self.assertEqual(len(mcp_errors), 1)
        self.assertFalse(mcp_errors[0]['ok'])
        with closing(OrchestrationStore(paths.DATA_DIR / 'orchestration.sqlite3')) as store:
            nodes = store.list_nodes(f'{self.sid}:req-mcp-recover')
            # Zero canceled ghost nodes!
            self.assertFalse(any(n.status == NodeStatus.CANCELED for n in nodes))
            self.assertTrue(any(n.role_id == '3-1' and n.status == NodeStatus.COMPLETED for n in nodes))

    def test_finalize_turn_run_records_audit_event_for_unexecuted_pending_nodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with closing(OrchestrationStore(data_dir / 'orchestration.sqlite3')) as store:
                store.create_run(RunRecord('root:req-orphan', 'root', coordinator_role='2-2'))
                store.add_nodes('root:req-orphan', [TaskNode('orphan-1', role_id='3-1', status=NodeStatus.PENDING)])
            bridge.finalize_turn_run('root', 'req-orphan', outcome='completed', data_dir=data_dir)
            with closing(OrchestrationStore(data_dir / 'orchestration.sqlite3')) as store:
                node = store.get_node('orphan-1')
                self.assertEqual(node.status, NodeStatus.CANCELED)
                self.assertEqual(node.error, 'turn_settled_unexecuted')
                events = store.list_events('root:req-orphan')
                self.assertTrue(any(
                    e.event_kind == 'node_canceled' and e.node_id == 'orphan-1'
                    and e.payload.get('reason') == 'turn_settled_unexecuted'
                    for e in events
                ))

    def test_escalate_without_target_role_resolves_to_coordinator_and_design_confirm_cancels_dispatch(self):
        self.install_config(_tiered_cfg())
        data_dir = paths.DATA_DIR
        env = bridge.begin_step_control_session(
            self.sid, '2-2', is_coordinator=True, run_id=f'{self.sid}:req-esc-default',
        )
        tok = env['TOWER_TEAM_STEP_TOKEN']
        res = bridge.invoke_control(tok, 'tower_dispatch_tasks', {'tasks': [{
            'id': 'esc-default', 'task_kind': 'plan',
            'side_effect_class': 'read_only_idempotent', 'brief': '请架构总控接管',
            'escalate': True,
        }]}, data_dir=data_dir)
        self.assertTrue(res['ok'])
        intents = bridge.finish_step_control_session(tok, f'{self.sid}:req-esc-default')
        projected = bridge.project_control_intents(intents, self.cfg)
        self.assertEqual(len(projected['delegations']), 1)
        self.assertEqual(projected['delegations'][0][0]['id'], '3-1')
        self.assertTrue(projected['delegations'][0][-1]['escalate'])

        # Concurrent dispatch + design_confirm cancels the pending dispatch node immediately.
        env2 = bridge.begin_step_control_session(
            self.sid, '3-1', is_coordinator=True, run_id=f'{self.sid}:req-dc',
        )
        tok2 = env2['TOWER_TEAM_STEP_TOKEN']
        d_res = bridge.invoke_control(tok2, 'tower_dispatch_tasks', {'tasks': [{
            'id': 'build-1', 'target_role': '2-1', 'task_kind': 'code',
            'side_effect_class': 'local_isolated_write', 'brief': '编码',
        }]}, data_dir=data_dir)
        self.assertTrue(d_res['ok'])
        w_res = bridge.invoke_control(tok2, 'tower_wait_or_confirm', {
            'kind': 'design_confirm', 'summary': '请先确认方案',
        }, data_dir=data_dir)
        self.assertTrue(w_res['ok'])
        intents2 = bridge.finish_step_control_session(tok2, f'{self.sid}:req-dc')
        projected2 = bridge.project_control_intents(intents2, self.cfg)
        self.assertEqual(projected2['delegations'], [])
        with closing(OrchestrationStore(data_dir / 'orchestration.sqlite3')) as store:
            node = store.get_node(d_res['accepted_node_ids'][0])
            self.assertEqual(node.status, NodeStatus.CANCELED)
            self.assertEqual(node.error, 'design_confirm_paused')


if __name__ == '__main__':
    unittest.main()
