"""Unit tests for lossless GPT token optimizations (Plans 1, 2, 3) and health telemetry."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import eval_team_health
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import team_orchestrator, teams
from tatai.web import handler as web_handler


class _IsolatedOptimizationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
            patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
        ]
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self):
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _setup_worker(
        self,
        root_sid: str,
        role_id: str,
        *,
        worker_sid: str,
        cursor_seq: int = 1,
        ctx_tokens: int = 0,
        ctx_window: int = 200_000,
        total_tokens: int = 0,
        compaction_count: int = 0,
    ):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        role = next(r for r in teams.active_roles(cfg) if r['id'] == role_id)
        now = time.time()
        self.board.sessions[root_sid] = {
            'session_id': root_sid,
            'provider': 'antigravity',
            'cwd': str(self.workspace),
            'status': 'running',
        }
        self.board.sessions[worker_sid] = {
            'session_id': worker_sid,
            'provider': role['host'],
            'cwd': str(self.workspace),
            'status': 'completed',
            'context_tokens': ctx_tokens,
            'context_window': ctx_window,
            'total_tokens': total_tokens,
            'compaction_count': compaction_count,
            'last_activity_at': now,
            'updated_at': now,
        }
        teams.bind_worker_session(root_sid, role_id, worker_sid, role['host'], worker_sid)
        if cursor_seq > 0:
            teams.advance_worker_cursor(root_sid, role_id, cursor_seq)
        return cfg, role


class Plan1RoutineOpsEffortTests(_IsolatedOptimizationTestCase):
    def test_direct_1_2_ops_deterministic_routine_uses_low_and_persists_meta(self):
        cfg = teams.tiered_dev_preset()
        roles = {r['id']: r for r in teams.active_roles(cfg)}

        for brief in (
            '跑全量单测并回报结果',
            '执行 pytest 回归测试',
            '构建并打包客户端产物，校验哈希与验签',
            '批跑 wave 3 脚本并 commit/push',
        ):
            item = (roles['1-2'], brief, False, None, False, None, {}, {'action_mode': 'ops'})
            routed = team_orchestrator._route_dynamic_delegation(item, '3-1', '2-2', team_cfg=cfg)
            self.assertEqual(routed['id'], '1-2')
            self.assertEqual(routed['effort'], 'low', msg=brief)
            self.assertEqual(routed.get('ops_effort_optimized'), 'low', msg=brief)

        # Verify ledger persistence via _execute_role_attempt
        root_sid = 'plan1-ledger-persist'
        teams.enable_team_session(root_sid, teams.validate_team_config(cfg), virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        routed_step = team_orchestrator._route_dynamic_delegation(
            (roles['1-2'], '跑全量单测', False, None, False, None, {}, {'action_mode': 'ops'}),
            '3-1', '2-2', team_cfg=cfg,
        )
        turn_seq = teams.append_ledger_entry(root_sid, 'user', '运行测试')
        res = team_orchestrator._execute_role_attempt(
            self.board, root_sid, cfg, routed_step, '跑全量单测',
            turn_start_seq=turn_seq,
            worker_executor=lambda _r, _p, _i: ('单测通过', 'ops-w-1'),
            stop_event=Event(),
        )
        self.assertEqual(res['reply_meta'].get('ops_effort_optimized'), 'low')
        self.assertEqual(res['reply_meta'].get('effort'), 'low')
        replies = [e for e in teams.list_ledger_entries(root_sid) if e['entry_kind'] == 'role_reply']
        self.assertEqual(replies[-1]['meta'].get('ops_effort_optimized'), 'low')

    def test_1_2_ops_preserves_medium_on_debug_revision_explicit_or_demotion_and_2_1_code_stays_high(self):
        cfg = teams.tiered_dev_preset()
        roles = {r['id']: r for r in teams.active_roles(cfg)}

        # Debugging / root-cause signals stay medium
        for brief in (
            '排查单测失败根因并分析日志',
            '定位报错原因并复现异常',
            'debug pytest stacktrace and investigate root cause',
        ):
            item = (roles['1-2'], brief, False, None, False, None, {}, {'action_mode': 'ops'})
            routed = team_orchestrator._route_dynamic_delegation(item, '3-1', '2-2', team_cfg=cfg)
            self.assertEqual(routed['effort'], 'medium', msg=brief)
            self.assertNotIn('ops_effort_optimized', routed, msg=brief)

        # Revision stays medium
        rev_item = (roles['1-2'], '重跑单测验证修复', False, None, False, None, {}, {'action_mode': 'ops'})
        routed_rev = team_orchestrator._route_dynamic_delegation(
            rev_item, '3-1', '2-2', team_cfg=cfg, is_revision=True,
        )
        self.assertEqual(routed_rev['effort'], 'medium')
        self.assertNotIn('ops_effort_optimized', routed_rev)

        # Explicit effort_override='medium' stays medium
        exp_item = (roles['1-2'], '跑全量单测', False, 'medium', False, None, {}, {'action_mode': 'ops'})
        routed_exp = team_orchestrator._route_dynamic_delegation(exp_item, '3-1', '2-2', team_cfg=cfg)
        self.assertEqual(routed_exp['effort'], 'medium')
        self.assertNotIn('ops_effort_optimized', routed_exp)

        # 2-1:ops demotion to 1-2 keeps medium (backward-compatibility contract)
        demoted_item = (roles['2-1'], '运行部署脚本并跑单测', False, None, False, None, {}, {'action_mode': 'ops'})
        routed_demoted = team_orchestrator._route_dynamic_delegation(demoted_item, '3-1', '2-2', team_cfg=cfg)
        self.assertEqual(routed_demoted['id'], '1-2')
        self.assertEqual(routed_demoted.get('ops_demoted_from'), '2-1')
        self.assertEqual(routed_demoted['effort'], 'medium')
        self.assertNotIn('ops_effort_optimized', routed_demoted)

        # 2-1:code defaults to medium on first round (never downgraded to ops low) and escalates to high on rework
        code_item = (roles['2-1'], '修改核心实现并跑单测', False, None, False, None, {}, {'action_mode': 'code'})
        routed_code = team_orchestrator._route_dynamic_delegation(code_item, '3-1', '2-2', team_cfg=cfg)
        self.assertEqual(routed_code['id'], '2-1')
        self.assertEqual(routed_code['effort'], 'medium')
        self.assertNotIn('ops_effort_optimized', routed_code)
        routed_rework = team_orchestrator._route_dynamic_delegation(
            code_item, '3-1', '2-2', team_cfg=cfg, is_rework=True,
        )
        self.assertEqual(routed_rework['effort'], 'high')
        self.assertTrue(routed_rework.get('rework_effort_escalated'))


class Plan2OpsQaLeanRotationTests(_IsolatedOptimizationTestCase):
    def test_qa_and_1_2_ops_rotate_on_90k_ctx_or_3m_total_and_reuse_when_small(self):
        # 1. qa within same turn rotates when ctx_tokens >= 90_000
        sid_qa = 'plan2-qa-ctx'
        cfg_qa, role_qa = self._setup_worker(
            sid_qa, 'qa', worker_sid='qa-w-1', cursor_seq=5, ctx_tokens=90_000, total_tokens=200_000,
        )
        turn_qa = teams.append_ledger_entry(sid_qa, 'user', '执行验收')
        teams.advance_worker_cursor(sid_qa, 'qa', turn_qa + 1)
        res_qa = team_orchestrator._execute_role_attempt(
            self.board, sid_qa, cfg_qa, role_qa, '继续真机验收',
            turn_start_seq=turn_qa,
            worker_executor=lambda _r, _p, _i: ('验收完成', 'qa-w-fresh'),
            stop_event=Event(),
        )
        self.assertEqual(res_qa['worker_sid'], 'qa-w-fresh')
        self.assertTrue(res_qa['reply_meta'].get('session_rotated'))
        self.assertEqual(res_qa['reply_meta'].get('rotation_reason'), 'ops_qa_lean_context_rotate')

        # 2. 1-2:ops within same turn rotates when total_tokens >= 3_000_000
        sid_ops = 'plan2-ops-total'
        cfg_ops, role_ops = self._setup_worker(
            sid_ops, '1-2', worker_sid='ops-w-1', cursor_seq=5, ctx_tokens=50_000, total_tokens=3_000_000,
        )
        ops_role = dict(role_ops, action_mode='ops')
        turn_ops = teams.append_ledger_entry(sid_ops, 'user', '跑批量检查')
        teams.advance_worker_cursor(sid_ops, '1-2', turn_ops + 1)
        res_ops = team_orchestrator._execute_role_attempt(
            self.board, sid_ops, cfg_ops, ops_role, '跑第二批单测',
            turn_start_seq=turn_ops,
            worker_executor=lambda _r, _p, _i: ('通过', 'ops-w-fresh'),
            stop_event=Event(),
        )
        self.assertEqual(res_ops['worker_sid'], 'ops-w-fresh')
        self.assertTrue(res_ops['reply_meta'].get('session_rotated'))
        self.assertEqual(res_ops['reply_meta'].get('rotation_reason'), 'ops_qa_lean_context_rotate')

        # 3. Small context + total_tokens does NOT rotate (warm reuse preserved)
        sid_small = 'plan2-small-reuse'
        cfg_s, role_s = self._setup_worker(
            sid_small, '1-2', worker_sid='ops-w-small', cursor_seq=5, ctx_tokens=40_000, total_tokens=500_000,
        )
        ops_small = dict(role_s, action_mode='ops')
        turn_s = teams.append_ledger_entry(sid_small, 'user', '小上下文Ops')
        teams.advance_worker_cursor(sid_small, '1-2', turn_s + 1)
        res_small = team_orchestrator._execute_role_attempt(
            self.board, sid_small, cfg_s, ops_small, '继续跑单测',
            turn_start_seq=turn_s,
            worker_executor=lambda _r, _p, _i: ('通过', 'ops-w-small'),
            stop_event=Event(),
        )
        self.assertEqual(res_small['worker_sid'], 'ops-w-small')
        self.assertFalse(res_small['reply_meta'].get('session_rotated'))
        self.assertIsNone(res_small['reply_meta'].get('rotation_reason'))


class Plan3DisjointCodeSliceFreshTests(_IsolatedOptimizationTestCase):
    def test_2_1_code_rotates_on_disjoint_slice_with_high_effort_and_turn_spec(self):
        root_sid = 'plan3-disjoint'
        cfg, role_21 = self._setup_worker(
            root_sid, '2-1', worker_sid='code-w-1', cursor_seq=1, ctx_tokens=95_000, ctx_window=200_000,
        )
        code_role = dict(role_21, action_mode='code')
        turn_seq = teams.append_ledger_entry(root_sid, 'user', '并行或分片修改两个独立模块')
        teams.append_ledger_entry(
            root_sid, 'spec', '接口契约：保持向后兼容', role_id='3-1',
        )
        prev_seq = teams.append_ledger_entry(
            root_sid, 'role_reply', '完成模块A', role_id='2-1',
            meta={
                'is_coordinator': False,
                'action_mode': 'code',
                'scope_paths': ['module_a.py'],
                'changed_files': ['module_a.py'],
            },
        )
        teams.advance_worker_cursor(root_sid, '2-1', prev_seq)

        captured_specs = []
        captured_efforts = []
        orig_builder = teams.build_worker_prompt_with_delta

        def spy_builder(*args, **kwargs):
            captured_specs.append(kwargs.get('turn_spec'))
            return orig_builder(*args, **kwargs)

        def fake_exec(role, _prompt, _instr):
            captured_efforts.append(role.get('effort'))
            return '完成模块B', 'code-w-fresh'

        with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=spy_builder):
            res = team_orchestrator._execute_role_attempt(
                self.board, root_sid, cfg, code_role, '修改 module_b.py',
                turn_start_seq=turn_seq,
                scope_paths=['module_b.py'],
                worker_executor=fake_exec,
                stop_event=Event(),
            )

        self.assertEqual(res['worker_sid'], 'code-w-fresh')
        self.assertTrue(res['reply_meta'].get('session_rotated'))
        self.assertEqual(res['reply_meta'].get('rotation_reason'), 'disjoint_code_slice_fresh')
        self.assertEqual(res['reply_meta'].get('effort'), 'high')
        self.assertEqual(captured_efforts, ['high'])
        self.assertEqual(captured_specs, ['接口契约：保持向后兼容'])

    def test_2_1_code_reuses_warm_context_on_overlapping_slice(self):
        root_sid = 'plan3-overlap'
        cfg, role_21 = self._setup_worker(
            root_sid, '2-1', worker_sid='code-w-1', cursor_seq=1, ctx_tokens=95_000, ctx_window=200_000,
        )
        code_role = dict(role_21, action_mode='code')
        turn_seq = teams.append_ledger_entry(root_sid, 'user', '继续修改同一模块')
        prev_seq = teams.append_ledger_entry(
            root_sid, 'role_reply', '第一阶段完成', role_id='2-1',
            meta={
                'is_coordinator': False,
                'action_mode': 'code',
                'scope_paths': ['module_a.py'],
                'changed_files': ['module_a.py'],
            },
        )
        teams.advance_worker_cursor(root_sid, '2-1', prev_seq)

        res = team_orchestrator._execute_role_attempt(
            self.board, root_sid, cfg, code_role, '继续完善 module_a.py',
            turn_start_seq=turn_seq,
            scope_paths=['module_a.py'],
            worker_executor=lambda _r, _p, _i: ('继续完成', 'code-w-1'),
            stop_event=Event(),
        )

        self.assertEqual(res['worker_sid'], 'code-w-1')
        self.assertFalse(res['reply_meta'].get('session_rotated'))
        self.assertIsNone(res['reply_meta'].get('rotation_reason'))


class TelemetryAlignmentTests(unittest.TestCase):
    def test_eval_team_health_counts_and_renders_optimization_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, 'teams.sqlite3')
            conn = sqlite3.connect(db_path)
            conn.execute(
                'CREATE TABLE team_sessions ('
                'root_session_id TEXT PRIMARY KEY, config_json TEXT NOT NULL, '
                'state_json TEXT NOT NULL, updated_at REAL NOT NULL)'
            )
            conn.execute(
                'CREATE TABLE team_ledger ('
                'seq INTEGER PRIMARY KEY AUTOINCREMENT, root_session_id TEXT NOT NULL, '
                'entry_kind TEXT NOT NULL, role_id TEXT, text TEXT NOT NULL, '
                'meta_json TEXT, created_at REAL NOT NULL)'
            )
            base_ts = eval_team_health.parse_timestamp('2026-12-08 10:00:00')
            assert base_ts is not None
            conn.execute(
                'INSERT INTO team_sessions VALUES(?, ?, ?, ?)',
                ('s1', json.dumps({'id': 'tiered-dev'}), json.dumps({'status': 'idle'}), base_ts),
            )
            entries = [
                ('s1', 'user', None, '执行任务', None, base_ts),
                ('s1', 'role_reply', '1-2', '单测通过', json.dumps({
                    'action_mode': 'ops', 'ops_effort_optimized': 'low',
                    'session_rotated': True, 'rotation_reason': 'ops_qa_lean_context_rotate',
                    'turn_metrics': {'duration_ms': 10_000, 'input_tokens': 1_000},
                }), base_ts + 10),
                ('s1', 'role_reply', '2-1', '切片B完成', json.dumps({
                    'action_mode': 'code',
                    'session_rotated': True, 'rotation_reason': 'disjoint_code_slice_fresh',
                    'turn_metrics': {'duration_ms': 20_000, 'input_tokens': 2_000},
                }), base_ts + 30),
            ]
            conn.executemany(
                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
                'VALUES(?, ?, ?, ?, ?, ?)',
                entries,
            )
            conn.commit()
            conn.close()

            report = eval_team_health.run_evaluation(
                db_path=db_path,
                preset='tiered-dev',
                current_start_str='2026-12-08 09:50:00',
                current_end_str='2026-12-08 10:10:00',
                baseline_hours=0.0,
            )
            l1 = report['current']['layer1_pyramid']
            l2 = report['current']['layer2_efficiency']
            self.assertEqual(l1['ops_low_effort_count'], 1)
            self.assertEqual(l2['ops_qa_lean_rotations_count'], 1)
            self.assertEqual(l2['disjoint_code_rotations_count'], 1)

            md = eval_team_health.render_markdown(report)
            self.assertIn('运维低档优化 (`ops_effort_optimized=low`) 1 次', md)
            self.assertIn('运维/QA瘦身轮换 (`ops_qa_lean_context_rotate`) 1 次', md)
            self.assertIn('独立切片编码轮换 (`disjoint_code_slice_fresh`) 1 次', md)


if __name__ == '__main__':
    unittest.main()
