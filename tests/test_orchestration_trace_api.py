"""Tests for P1-1 node-level waterfall trace kernel and authenticated HTTP trace API."""
from __future__ import annotations

import ast
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts
from tatai import identity, paths
from tatai.core import board as core_board
from tatai.core import teams
from tatai.core.orchestration import context_store, desktop_auth, runtime_bridge, trace
from tatai.core.orchestration.contracts import (
    DeliveryState, NodeStatus, RunRecord, RunStatus, SideEffectClass, StepReceipt, TaskKind, TaskNode,
)
from tatai.core.orchestration.store import OrchestrationStore
from tatai.web import auth as web_auth
from tatai.web import handler as web_handler
from tatai.web import routes as web_routes
from tatai.web.handlers import antigravity as antigravity_handlers
from tatai.web.handlers import claude as claude_handlers
from tatai.web.handlers import followups as followup_handlers


SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd801'
OTHER_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd802'
MISSING_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd899'


class TraceKernelTests(unittest.TestCase):
    def test_node_telemetry_prefers_step_metrics_over_accumulated_turn(self):
        tm = {'segment_count': 3, 'duration_ms': 9000, 'tokens': 900,
              'input_tokens': 700, 'output_tokens': 200, 'cache_read_tokens': 500,
              'step_duration_ms': 120, 'step_input_tokens': 100,
              'step_output_tokens': 20, 'step_cache_read_tokens': 40,
              'usage': {'input_tokens': 700, 'output_tokens': 200, 'cached_input_tokens': 500}}
        result = {'reply_meta': {'turn_metrics': tm}}
        telemetry = runtime_bridge._extract_node_telemetry(result, {}, 1.0, 3.0)
        self.assertEqual((telemetry['duration_ms'], telemetry['input_tokens'],
                          telemetry['output_tokens'], telemetry['cached_input_tokens']), (120, 140, 20, 40))
        self.assertEqual(result['reply_meta']['turn_metrics']['duration_ms'], 9000)
        tm.update(step_input_tokens=2000, step_cache_read_tokens=100000)
        telemetry = runtime_bridge._extract_node_telemetry(result, {}, 1.0, 3.0)
        self.assertEqual((telemetry['input_tokens'], telemetry['cached_input_tokens']), (102000, 100000))
        for step_fields, expected in (({'step_input_tokens': 2000}, (2000, 0)),
                                      ({'step_cache_read_tokens': 100000}, (100000, 100000))):
            partial = {k: v for k, v in tm.items() if not k.startswith('step_')}
            partial.update(step_fields)
            telemetry = runtime_bridge._extract_node_telemetry({'reply_meta': {'turn_metrics': partial}}, {}, 1.0, 3.0)
            self.assertEqual((telemetry['input_tokens'], telemetry['cached_input_tokens']), expected)
        for key in ('step_duration_ms', 'step_input_tokens', 'step_output_tokens', 'step_cache_read_tokens'):
            tm[key] = 0
        telemetry = runtime_bridge._extract_node_telemetry(result, {}, 1.0, 3.0)
        self.assertEqual([telemetry[k] for k in ('duration_ms', 'input_tokens', 'output_tokens', 'cached_input_tokens')], [0] * 4)

    def test_multisegment_telemetry_uses_raw_step_usage_and_legacy_fallbacks(self):
        accumulated = {'segment_count': 2, 'duration_ms': 9000,
                       'usage': {'input_tokens': 900, 'output_tokens': 300, 'cached_input_tokens': 600}}
        raw = {'input_tokens': 100, 'output_tokens': 20, 'cached_input_tokens': 40}
        for location in ('meta', 'result'):
            result = {'reply_meta': {'turn_metrics': accumulated}}
            (result['reply_meta'] if location == 'meta' else result)['usage'] = raw
            telemetry = runtime_bridge._extract_node_telemetry(result, {}, 1.0, 3.0)
            self.assertEqual((telemetry['input_tokens'], telemetry['output_tokens'],
                              telemetry['cached_input_tokens']), (100, 20, 40))
        telemetry = runtime_bridge._extract_node_telemetry({'reply_meta': {'turn_metrics': {
            'duration_ms': 75, 'usage': raw}}}, {}, 1.0, 3.0)
        self.assertEqual((telemetry['duration_ms'], telemetry['input_tokens']), (75, 100))
        self.assertEqual(runtime_bridge._extract_node_telemetry({}, {}, 1.0, 3.0)['duration_ms'], 2000)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = OrchestrationStore(self.root / 'orchestration.sqlite3')
        self.addCleanup(self.store.close)

    def test_parallel_and_dependency_waterfall_aggregation(self):
        base_t = 1700000000.0
        self.store.create_run(RunRecord(
            run_id='run-old',
            root_session_id=SID,
            status=RunStatus.COMPLETED,
            delivery_state=DeliveryState.VERIFIED_DELIVERABLE,
            coordinator_role='lead',
            created_at=base_t - 50.0,
            updated_at=base_t - 40.0,
        ))
        self.store.create_run(RunRecord(
            run_id='run-new',
            root_session_id=SID,
            status=RunStatus.COMPLETED,
            delivery_state=DeliveryState.VERIFIED_DELIVERABLE,
            coordinator_role='lead',
            created_at=base_t,
            updated_at=base_t + 3.0,
        ))

        handoff = context_store.write_handoff_pack(
            self.store,
            SID,
            artifacts_root=self.root / 'artifacts',
            run_id='run-new',
            from_role='worker-a',
            to_role='reviewer',
            brief='实现并发瀑布图核心算法并补充测试',
            raw_reply='完整回复内容',
            changed_files=['tatai/core/orchestration/trace.py'],
            verified_facts=['所有单测通过'],
        )
        context_store.update_blackboard(
            self.store,
            SID,
            {'goals': ['补齐节点级瀑布追踪'], 'decisions': ['采用半开区间扫描线算并发峰值']},
            updated_by='lead',
        )

        long_summary = 'x' * 300
        self.store.add_nodes('run-new', [
            TaskNode(
                node_id='n1',
                role_id='worker-a',
                task_kind=TaskKind.CODE,
                side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
                status=NodeStatus.COMPLETED,
                session_mode='fresh',
                started_at=base_t + 0.0,
                finished_at=base_t + 1.0,
                duration_ms=1000,
                input_tokens=1000,
                cached_input_tokens=600,
                output_tokens=200,
                model='model-alpha',
                host='host-alpha',
                attempt=2,
                rotation_reason='new_task_boundary',
                handoff_id=handoff['handoff_id'],
                control_channel='desktop_mcp',
                receipt=StepReceipt(node_id='n1', summary=long_summary),
            ),
            TaskNode(
                node_id='n2',
                role_id='worker-b',
                task_kind=TaskKind.CODE,
                side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE,
                status=NodeStatus.COMPLETED,
                started_at=base_t + 0.2,
                finished_at=base_t + 1.4,
                duration_ms=1200,
                input_tokens=2000,
                cached_input_tokens=1000,
                output_tokens=300,
                model='model-beta',
                host='host-beta',
                attempt=1,
                control_channel='cli_mcp',
                receipt=StepReceipt(node_id='n2', summary='完成切片 B'),
            ),
            TaskNode(
                node_id='n3',
                deps=['n1', 'n2'],
                role_id='reviewer',
                task_kind=TaskKind.REVIEW,
                side_effect_class=SideEffectClass.READ_ONLY_IDEMPOTENT,
                status=NodeStatus.COMPLETED,
                receipt=StepReceipt(
                    node_id='n3',
                    summary='发现一处边界问题',
                    verdict='ALERT',
                    outputs={
                        '_telemetry': {
                            'started_at': base_t + 1.4,
                            'finished_at': base_t + 2.0,
                            'duration_ms': 600,
                            'input_tokens': 1000,
                            'cached_input_tokens': 400,
                            'output_tokens': 100,
                            'model': 'model-rev',
                            'host': 'host-rev',
                            'control_channel': 'legacy_tags',
                        }
                    },
                ),
            ),
        ])

        result = trace.build_session_trace(self.store, SID, max_runs=10)
        self.assertEqual(result['root_session_id'], SID)
        self.assertEqual([r['run_id'] for r in result['runs']], ['run-new', 'run-old'])

        run = result['runs'][0]
        self.assertEqual(run['total_duration_ms'], 2000)
        summary = run['summary']
        self.assertEqual(summary['node_count'], 3)
        self.assertEqual(summary['rework_count'], 1)
        self.assertEqual(summary['total_input_tokens'], 4000)
        self.assertEqual(summary['total_cached_input_tokens'], 2000)
        self.assertEqual(summary['total_output_tokens'], 600)
        self.assertAlmostEqual(summary['cache_hit_ratio'], 0.5, places=4)
        self.assertEqual(summary['parallel_peak'], 2)
        self.assertEqual(summary['control_channels'], {
            'desktop_mcp': 1,
            'cli_mcp': 1,
            'legacy_tags': 1,
            'none': 0,
        })

        spans = run['spans']
        self.assertEqual([s['node_id'] for s in spans], ['n1', 'n2', 'n3'])
        self.assertEqual([s['control_channel'] for s in spans], ['desktop_mcp', 'cli_mcp', 'legacy_tags'])
        self.assertEqual([s['offset_ms'] for s in spans], [0, 200, 1400])
        self.assertEqual([s['duration_ms'] for s in spans], [1000, 1200, 600])
        self.assertAlmostEqual(spans[0]['cache_hit_ratio'], 0.6, places=4)
        self.assertEqual(spans[0]['handoff_id'], handoff['handoff_id'])
        self.assertEqual(len(spans[0]['summary']), 240)
        self.assertTrue(spans[0]['summary'].endswith('...'))
        # n3 fell back to receipt.outputs['_telemetry']
        self.assertEqual(spans[2]['model'], 'model-rev')
        self.assertEqual(spans[2]['host'], 'host-rev')
        self.assertEqual(spans[2]['verdict'], 'ALERT')
        self.assertEqual(spans[2]['deps'], ['n1', 'n2'])

        # Blackboard & compact handoffs
        self.assertEqual(result['blackboard']['version'], 1)
        self.assertEqual(result['blackboard']['updated_by'], 'lead')
        self.assertEqual(result['blackboard']['fields']['goals'], ['补齐节点级瀑布追踪'])
        self.assertEqual(len(result['handoffs']), 1)
        self.assertEqual(result['handoffs'][0]['handoff_id'], handoff['handoff_id'])
        self.assertNotIn('artifact_path', result['handoffs'][0])

    def test_empty_session_returns_empty_runs_safely(self):
        result = trace.build_session_trace(self.store, OTHER_SID)
        self.assertEqual(result['runs'], [])
        self.assertEqual(result['handoffs'], [])
        self.assertEqual(result['blackboard']['version'], 0)
        self.assertEqual(set(result['blackboard']['fields'].keys()), set(context_store.BLACKBOARD_KEYS))

    def test_runtime_bridge_records_all_control_channels(self):
        desktop_auth.reset_for_tests()
        self.addCleanup(desktop_auth.reset_for_tests)
        with patch.object(paths, 'DATA_DIR', self.root):
            board = Mock(sessions={SID: {'native_session_id': 'native-root'}}, token='tok')
            team_cfg = {
                'mode': 'dynamic',
                'orchestration_control_enabled': True,
                'roles': [
                    {'id': 'lead', 'mention': 'lead', 'can_delegate': True, 'action_mode': 'plan'},
                    {'id': 'dev', 'mention': 'dev', 'action_mode': 'code', 'permission_mode': 'write'},
                ],
            }

            @runtime_bridge.controlled_step
            def fake_step(board, root_sid, team_cfg, role, root_req_id='req-ch',
                          dynamic_controller=False, allow_delegation=False, mode='none'):
                env = runtime_bridge.current_control_env()
                token = env['TOWER_TEAM_STEP_TOKEN']
                if mode == 'desktop_mcp':
                    ok, ticket, err = desktop_auth.mint_call_ticket(root_sid, action='publish_spec')
                    self.assertTrue(ok, err)
                    consumed = desktop_auth.consume_call_ticket(ticket, expected_action='publish_spec')
                    self.assertEqual(consumed, token)
                    res = runtime_bridge.invoke_control(consumed, 'tower_publish_spec', {
                        'essence': '验证桌面 MCP 通道遥测',
                        'invariants': ['control_channel 如实落库'],
                        'root_cause_or_exception': 'none',
                        'file_boundaries': ['tatai/core/orchestration/runtime_bridge.py'],
                        'verify_commands': ['make test-py T="tests/test_orchestration_trace_api.py"'],
                    })
                    self.assertTrue(res['ok'], res)
                    # Simulate team_orchestrator calling finish_current_step() inside the wrapped step.
                    runtime_bridge.finish_current_step()
                    return {'clean_reply': '已发布规格', 'reply_meta': {}}
                if mode == 'cli_mcp':
                    res = runtime_bridge.invoke_control(token, 'tower_submit_result', {'status': 'ok', 'summary': '完成'})
                    self.assertTrue(res['ok'])
                    return {'clean_reply': '完成', 'reply_meta': {}}
                if mode == 'legacy_tags':
                    return {'clean_reply': '旧标签交接', 'verdict': 'PASS', 'reply_meta': {'step_status': 'ok'}}
                return {'clean_reply': '普通文本回复', 'reply_meta': {}}

            lead = dict(team_cfg['roles'][0], _orch_node_id='node-desktop')
            dev_cli = dict(team_cfg['roles'][1], _orch_node_id='node-cli')
            dev_legacy = dict(team_cfg['roles'][1], _orch_node_id='node-legacy')
            dev_none = dict(team_cfg['roles'][1], _orch_node_id='node-none')

            fake_step(board, SID, team_cfg, lead, dynamic_controller=True, allow_delegation=True, mode='desktop_mcp')
            fake_step(board, SID, team_cfg, dev_cli, mode='cli_mcp')
            fake_step(board, SID, team_cfg, dev_legacy, mode='legacy_tags')
            fake_step(board, SID, team_cfg, dev_none, mode='none')

            # Verify desktop_auth cleaned up after step finished
            tr = trace.build_session_trace(self.store, SID, max_runs=5)
            self.assertEqual(len(tr['runs']), 1)
            by_id = {s['node_id']: s['control_channel'] for s in tr['runs'][0]['spans']}
            self.assertEqual(by_id, {
                'node-desktop': 'desktop_mcp',
                'node-cli': 'cli_mcp',
                'node-legacy': 'legacy_tags',
                'node-none': 'none',
            })
            self.assertEqual(tr['runs'][0]['summary']['control_channels'], {
                'desktop_mcp': 1,
                'cli_mcp': 1,
                'legacy_tags': 1,
                'none': 1,
            })

    def test_trace_module_satisfies_architecture_guards(self):
        trace_path = Path(__file__).resolve().parents[1] / 'tatai/core/orchestration/trace.py'
        source = trace_path.read_text(encoding='utf-8')
        tree = ast.parse(source)
        self.assertLessEqual(len(source.splitlines()), 650)
        forbidden = ('tatai.hosts', 'tatai.core.team_orchestrator', 'tatai.core.teams')
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, 're')
                    self.assertFalse(any(alias.name.startswith(p) for p in forbidden))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ''
                self.assertNotEqual(mod, 're')
                self.assertFalse(any(mod.startswith(p) for p in forbidden))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertLessEqual(node.end_lineno - node.lineno + 1, 120, node.name)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotIn('<tower-', node.value)
                self.assertNotIn(node.value.lower(), ('codex', 'claude', 'antigravity', '3-1', '2-2', '2-1', '1-2'))


class TraceApiHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        values = {
            'DATA_DIR': self.folder,
            'READ_MARKERS_FILE': self.folder / 'read-markers.json',
            'FOLLOWUP_REQUESTS_FILE': self.folder / 'followup-requests.json',
            'CREATED_THREADS_FILE': self.folder / 'created-threads.json',
            'UPLOADS_DIR': self.folder / 'uploads',
            'DRAFTS_DIR': self.folder / 'uploads' / '.drafts',
        }
        for name, value in values.items():
            p = patch.object(paths, name, value)
            p.start()
            self.addCleanup(p.stop)
        for p in [
            patch.object(session_hosts, 'DATA_DIR', self.folder),
            patch.object(session_hosts, 'DB', self.folder / 'hosts.sqlite3'),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(session_hosts, 'owner', return_value={'provider': 'codex'}),
            patch.object(session_hosts, 'status', return_value={}),
            patch.object(core_board, 'observation_boundary', return_value=1),
            patch.object(web_routes, 'relay_health', return_value={'connected': False}),
            patch.object(web_routes, 'relay_connected', return_value=False),
            patch.object(web_routes, 'read_enabled', return_value=False),
            patch.object(followup_handlers, 'read_enabled', return_value=False),
            patch.object(claude_handlers, 'read_enabled', return_value=False),
            patch.object(antigravity_handlers, 'read_enabled', return_value=False),
        ]:
            p.start()
            self.addCleanup(p.stop)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)

        web_auth.set_auth_enforce(True, data_dir=self.folder)
        self.cookie = f'{identity.COOKIE_SESSION}={self.board.auth.issue_session_cookie_value()}'
        self.board.sessions[SID] = {
            'session_id': SID, 'title': '编队会话', 'status': 'completed',
            'updated_at': 1, 'last_activity_at': 1, 'created_by_board': True,
        }
        self.board.sessions[OTHER_SID] = {
            'session_id': OTHER_SID, 'title': '老会话', 'status': 'completed',
            'updated_at': 1, 'last_activity_at': 1, 'created_by_board': True,
        }
        self.board.available_models = Mock(return_value=[])
        self.board.available_usage_limits = Mock(return_value={'windows': []})
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=3)

    def _get(self, path, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('GET', path, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw.decode('utf-8')) if raw else {}
        finally:
            conn.close()

    def test_auth_and_guest_isolation_enforced(self):
        # Unauthenticated rejected with 401
        status, _ = self._get(f'/api/sessions/{SID}/team/trace')
        self.assertEqual(status, 401)

        # Share guest rejected with 403 even on its own shared session
        share = self.board.share_store().create(SID, mode='view')
        guest_headers = {
            web_auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.SHARE_GUEST_PRINCIPAL_VALUE,
            web_auth.HEADER_SHARE_ID: share.share_id_str,
        }
        status, _ = self._get(f'/api/sessions/{SID}/team/trace', headers=guest_headers)
        self.assertEqual(status, 403)
        status, _ = self._get(f'/api/sessions/{OTHER_SID}/team/trace', headers=guest_headers)
        self.assertEqual(status, 403)

        # Unknown session returns 404 for authenticated owner
        status, _ = self._get(f'/api/sessions/{MISSING_SID}/team/trace', headers={'Cookie': self.cookie})
        self.assertEqual(status, 404)

    def test_orchestration_trace_and_handoff_session_isolation(self):
        store = OrchestrationStore(self.folder / 'orchestration.sqlite3')
        try:
            store.create_run(RunRecord('run-1', SID, status=RunStatus.COMPLETED, coordinator_role='lead'))
            store.add_nodes('run-1', [
                TaskNode('node-1', role_id='dev', status=NodeStatus.COMPLETED,
                         started_at=100.0, finished_at=101.5, duration_ms=1500,
                         input_tokens=500, cached_input_tokens=250, output_tokens=80,
                         receipt=StepReceipt(node_id='node-1', summary='实现接口')),
            ])
            h_own = context_store.write_handoff_pack(
                store, SID, artifacts_root=self.folder / 'artifacts',
                run_id='run-1', from_role='dev', to_role='lead', brief='交接摘要',
            )
            h_other = context_store.write_handoff_pack(
                store, OTHER_SID, artifacts_root=self.folder / 'artifacts',
                run_id='run-other', from_role='dev', to_role='lead', brief='跨会话私密交接',
            )
        finally:
            store.close()

        auth_h = {'Cookie': self.cookie}
        status, body = self._get(f'/api/sessions/{SID}/team/trace', headers=auth_h)
        self.assertEqual(status, 200)
        self.assertTrue(body['ok'])
        self.assertEqual(body['source'], 'orchestration')
        self.assertEqual(len(body['runs']), 1)
        self.assertEqual(body['runs'][0]['summary']['total_input_tokens'], 500)
        self.assertEqual(body['legacy_spans'], [])

        # Own handoff succeeds
        status, h_body = self._get(
            f"/api/sessions/{SID}/team/trace?handoff_id={h_own['handoff_id']}",
            headers=auth_h,
        )
        self.assertEqual(status, 200)
        self.assertEqual(h_body['handoff']['brief'], '交接摘要')

        # Cross-session handoff returns 403
        status, err_body = self._get(
            f"/api/sessions/{SID}/team/trace?handoff_id={h_other['handoff_id']}",
            headers=auth_h,
        )
        self.assertEqual(status, 403)
        self.assertEqual(err_body.get('error'), 'forbidden')

        # Missing handoff returns 404
        status, _ = self._get(
            f'/api/sessions/{SID}/team/trace?handoff_id=ho_nonexistent',
            headers=auth_h,
        )
        self.assertEqual(status, 404)

        # Invalid max_runs returns 400
        status, _ = self._get(f'/api/sessions/{SID}/team/trace?max_runs=0', headers=auth_h)
        self.assertEqual(status, 400)

    def test_legacy_ledger_fallback_when_no_orch_runs(self):
        cfg = teams.tiered_dev_preset()
        teams.enable_team_session(OTHER_SID, cfg)
        teams.append_ledger_entry(
            OTHER_SID,
            'role_reply',
            '完成了老会话步骤一',
            role_id='2-1',
            meta={
                'role_name': '独立研发',
                'host': 'codex',
                'model': 'gpt-5',
                'phase_label': '开发实现',
                'turn_metrics': {
                    'duration_ms': 2500,
                    'usage': {
                        'input_tokens': 1200,
                        'cached_input_tokens': 300,
                        'output_tokens': 150,
                    },
                },
            },
        )
        status, body = self._get(f'/api/sessions/{OTHER_SID}/team/trace', headers={'Cookie': self.cookie})
        self.assertEqual(status, 200)
        self.assertTrue(body['ok'])
        self.assertEqual(body['source'], 'legacy_ledger')
        self.assertEqual(body['runs'], [])
        self.assertEqual(len(body['legacy_spans']), 1)
        span = body['legacy_spans'][0]
        self.assertEqual(span['source'], 'legacy_ledger')
        self.assertEqual(span['role_id'], '2-1')
        self.assertEqual(span['duration_ms'], 2500)
        self.assertEqual(span['input_tokens'], 1200)
        self.assertEqual(span['cached_input_tokens'], 300)
        self.assertEqual(span['output_tokens'], 150)
        self.assertAlmostEqual(span['cache_hit_ratio'], 0.25, places=4)


if __name__ == '__main__':
    unittest.main()
