"""End-to-end tests for deterministic auto-chained execution in team_orchestrator."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_server_bridge
import confirmation_gate
import eval_team_health
import eval_team_redesign_benchmark
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, team_orchestrator, team_policy, teams
from tatai.web import handler as web_handler


class _AutoChainBaseTestCase(unittest.TestCase):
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
            patch.object(core_board.Board, 'available_models', return_value=[
                {'id': 'gpt-6.2-sol', 'default_effort': 'medium', 'efforts': ['low', 'medium', 'high', 'xhigh']}]),
            patch.object(final_gate, 'resolve_gate_target', return_value={
                'host': 'codex', 'harness': 'cli', 'model': 'aiden_gw/aiu-gpt-6.1-sol', 'effort': 'medium'}),
            patch.object(final_gate, 'evaluate', return_value={
                'verdict': 'PASS', 'summary': '测试隔离复核通过', 'hard_issues': [], 'item_updates': []}),
            patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
            patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
        ]
        for p in self.patches:
            p.start()
        app_server_bridge.clear_aiden_model_cooldowns()
        with team_orchestrator._quota_lock:
            team_orchestrator._quota_exhausted_until.clear()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self):
        self.board.server_close()
        app_server_bridge.clear_aiden_model_cooldowns()
        with team_orchestrator._quota_lock:
            team_orchestrator._quota_exhausted_until.clear()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _init_git_repo(self) -> str:
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME='Test',
            GIT_AUTHOR_EMAIL='test@example.com',
            GIT_COMMITTER_NAME='Test',
            GIT_COMMITTER_EMAIL='test@example.com',
        )
        subprocess.run(['git', '-C', str(self.workspace), 'init', '-q'], check=True, env=env)
        (self.workspace / 'app.py').write_text('def run():\n    return 0\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(self.workspace), 'add', '.'], check=True, env=env)
        subprocess.run(['git', '-C', str(self.workspace), 'commit', '-qm', 'init'], check=True, env=env)
        return subprocess.run(
            ['git', '-C', str(self.workspace), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()

    def _init_tiered_session(self, root_sid: str, *, gate_enabled: bool = True, auto_chain: bool = True):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate'] = {'enabled': gate_enabled}
        cfg['auto_chain'] = auto_chain
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid,
            'provider': 'antigravity',
            'cwd': str(self.workspace),
            'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        return cfg, roles


class AutoChainOrchestratorEndToEndTests(_AutoChainBaseTestCase):
    def test_happy_path_auto_chains_review_with_two_coordinator_calls(self):
        self._init_git_repo()
        sid = 'auto-chain-happy'
        cfg, roles = self._init_tiered_session(sid)
        turn_start_seq = teams.append_ledger_entry(sid, 'user', '修复 app.py 返回值并做代码审查')

        calls = []
        coord_calls = 0

        def fake_exec(role, _prompt, instr):
            nonlocal coord_calls
            rid = role['id']
            mode = role.get('action_mode')
            calls.append((rid, mode, role.get('worker_binding_role_id'), role.get('auto_chained_from')))
            if rid == '2-2' and mode is None:
                coord_calls += 1
                if coord_calls == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="app.py">修改 app.py</tower-delegate>', 'coord-2-2'
                self.assertIn('[@2-1', instr)
                self.assertIn('[@2-2', instr)
                self.assertIn('评审结论：PASS', instr)
                return '已完成修改并通过独立审查，全部收口。', 'coord-2-2'
            if rid == '2-1' and mode == 'code':
                (self.workspace / 'app.py').write_text('def run():\n    return 42\n', encoding='utf-8')
                return '已更新 app.py，Ran 3 tests in 0.1s OK', 'worker-2-1'
            if rid == '2-2' and mode == 'review':
                self.assertEqual(role['permission_mode'], 'read_only')
                self.assertEqual(role.get('worker_binding_role_id'), '2-2#review')
                self.assertEqual(role.get('auto_chained_from'), 'code_wave')
                return '<tower-verdict status="PASS">核验通过</tower-verdict>', 'worker-2-2-review'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        with patch.object(final_gate, 'classify_gate_mode', return_value='light'), \
             patch.object(final_gate, 'should_run_final_gate', return_value=True), \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': '终验通过', 'hard_issues': [], 'item_updates': [],
             }) as mock_gate:
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, roles['2-2'], '修复 app.py 返回值并做代码审查',
                user_goal='修复 app.py 返回值并做代码审查', turn_start_seq=turn_start_seq,
                turn_user_text='修复 app.py 返回值并做代码审查', worker_executor=fake_exec, stop_event=Event(),
            )

        self.assertEqual(outcome, 'completed')
        self.assertEqual(coord_calls, 2)
        mock_gate.assert_called_once()
        self.assertEqual(calls, [
            ('2-2', None, None, None),
            ('2-1', 'code', None, None),
            ('2-2', 'review', '2-2#review', 'code_wave'),
            ('2-2', None, None, None),
        ])

        entries = teams.list_ledger_entries(sid, after_seq=turn_start_seq)
        auto_handoffs = [
            e for e in entries
            if e['entry_kind'] == 'handoff' and (e.get('meta') or {}).get('auto_chained_from')
        ]
        self.assertEqual(len(auto_handoffs), 1)
        self.assertEqual(auto_handoffs[0]['meta']['auto_chained_from'], 'code_wave')
        self.assertEqual(auto_handoffs[0]['meta']['to_mention'], '2-2')
        review_replies = [
            e for e in entries
            if e['entry_kind'] == 'role_reply' and (e.get('meta') or {}).get('action_mode') == 'review'
        ]
        self.assertEqual(len(review_replies), 1)
        self.assertEqual(review_replies[0]['meta'].get('auto_chained_from'), 'code_wave')
        guard_entries = [e for e in entries if (e.get('meta') or {}).get('missing_independent_review_guard')]
        self.assertEqual(guard_entries, [])

    def test_auto_rework_loop_chains_revise_rework_rereview_with_zero_middle_coord_wakeups(self):
        self._init_git_repo()
        sid = 'auto-chain-rework'
        cfg, roles = self._init_tiered_session(sid)
        turn_start_seq = teams.append_ledger_entry(sid, 'user', '修复 app.py 边界条件并做代码审查')

        calls = []
        coord_calls = 0
        code_round = 0
        review_round = 0

        def fake_exec(role, _prompt, instr):
            nonlocal coord_calls, code_round, review_round
            rid = role['id']
            mode = role.get('action_mode')
            calls.append((rid, mode, role.get('auto_chained_from')))
            if rid == '3-1' and mode is None:
                coord_calls += 1
                if coord_calls == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="app.py">修改 app.py</tower-delegate>', 'coord-3-1'
                self.assertIn('评审结论：REVISE', instr)
                self.assertIn('评审结论：PASS', instr)
                return '返工与复审均已通过，交付完成。', 'coord-3-1'
            if rid == '2-1' and mode == 'code':
                code_round += 1
                if code_round == 1:
                    (self.workspace / 'app.py').write_text('def run(x=0):\n    return x\n', encoding='utf-8')
                    return '第 1 轮修改 app.py 完成，Ran 2 tests OK', 'worker-2-1'
                self.assertEqual(role.get('auto_chained_from'), 'review_revise')
                self.assertIn('返回值不能为负数', instr)
                (self.workspace / 'app.py').write_text('def run(x=0):\n    return max(0, x)\n', encoding='utf-8')
                return '已按审查意见修复负数边界，Ran 4 tests OK', 'worker-2-1'
            if rid == '2-2' and mode == 'review':
                review_round += 1
                self.assertEqual(role.get('auto_chained_from'), 'code_wave')
                if review_round == 1:
                    return '<tower-verdict status="REVISE">返回值不能为负数，请用 max(0, x)</tower-verdict>', 'worker-2-2-rev'
                return '<tower-verdict status="PASS">复审通过，负数边界已修复</tower-verdict>', 'worker-2-2-rev'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        with patch.object(final_gate, 'classify_gate_mode', return_value='light'), \
             patch.object(final_gate, 'should_run_final_gate', return_value=True), \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': '终验通过', 'hard_issues': [], 'item_updates': [],
             }) as mock_gate:
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, roles['3-1'], '修复 app.py 边界条件并做代码审查',
                user_goal='修复 app.py 边界条件并做代码审查', turn_start_seq=turn_start_seq,
                turn_user_text='修复 app.py 边界条件并做代码审查', worker_executor=fake_exec, stop_event=Event(),
            )

        self.assertEqual(outcome, 'completed')
        self.assertEqual(coord_calls, 2)
        mock_gate.assert_called_once()
        self.assertEqual(calls, [
            ('3-1', None, None),
            ('2-1', 'code', None),
            ('2-2', 'review', 'code_wave'),
            ('2-1', 'code', 'review_revise'),
            ('2-2', 'review', 'code_wave'),
            ('3-1', None, None),
        ])

        entries = teams.list_ledger_entries(sid, after_seq=turn_start_seq)
        auto_sources = [
            e['meta']['auto_chained_from']
            for e in entries
            if e['entry_kind'] == 'handoff' and (e.get('meta') or {}).get('auto_chained_from')
        ]
        self.assertEqual(auto_sources, ['code_wave', 'review_revise', 'code_wave'])

        review_replies = [
            e for e in entries
            if e['entry_kind'] == 'role_reply' and (e.get('meta') or {}).get('action_mode') == 'review'
        ]
        self.assertEqual(len(review_replies), 2)
        self.assertEqual(review_replies[1]['meta'].get('review_round'), 2)
        self.assertTrue(review_replies[1]['meta'].get('review_warm_reuse'))

        # Verify eval_team_redesign_benchmark & eval_team_health count auto_chained_steps == 3
        db_path = self.root / 'eval.sqlite3'
        conn = sqlite3.connect(db_path)
        conn.execute(
            'CREATE TABLE team_sessions (root_session_id TEXT PRIMARY KEY, config_json TEXT NOT NULL, '
            'state_json TEXT NOT NULL, updated_at REAL NOT NULL)'
        )
        conn.execute(
            'CREATE TABLE team_ledger (seq INTEGER PRIMARY KEY AUTOINCREMENT, root_session_id TEXT NOT NULL, '
            'entry_kind TEXT NOT NULL, role_id TEXT, text TEXT NOT NULL, meta_json TEXT, created_at REAL NOT NULL)'
        )
        conn.execute(
            'INSERT INTO team_sessions VALUES (?, ?, ?, ?)',
            (sid, json.dumps(cfg), json.dumps({'status': 'idle'}), 1_700_000_000.0),
        )
        for idx, e in enumerate(teams.list_ledger_entries(sid)):
            conn.execute(
                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (sid, e['entry_kind'], e.get('role_id'), e.get('text') or '', json.dumps(e.get('meta') or {}), 1_700_000_000.0 + idx),
            )
        conn.commit()
        conn.close()

        ro_conn = eval_team_health.open_readonly_db(str(db_path))
        try:
            audit = eval_team_redesign_benchmark.audit_team_session(ro_conn, sid)
        finally:
            ro_conn.close()
        self.assertEqual(audit['critical_path']['auto_chained_steps'], 3)
        self.assertEqual(audit['speed_health']['auto_chained_steps'], 3)
        md = eval_team_redesign_benchmark.render_session_audit_markdown(audit)
        self.assertIn('`auto_chained_steps` (省去主控唤醒) | 3', md)

    def test_safety_fallback_on_coder_test_failure_and_worker_error_and_waiting(self):
        self._init_git_repo()
        for case_name, worker_reply, extra_meta in (
            ('test_failed', '已修改 app.py，pytest FAILED: 1 failed', {}),
            ('step_failed', '已修改 app.py。\n<tower-step-status>failed</tower-step-status>', {}),
            ('step_waiting', '等待外部确认。\n<tower-step-status>waiting</tower-step-status>', {}),
            ('worker_error', '执行异常', {'worker_error': True}),
        ):
            with self.subTest(case=case_name):
                sid = f'auto-chain-fail-{case_name}'
                cfg, roles = self._init_tiered_session(sid)
                turn_start_seq = teams.append_ledger_entry(sid, 'user', '修复并测试')
                calls = []
                coord_instrs = []

                def fake_exec(role, _prompt, instr):
                    rid = role['id']
                    mode = role.get('action_mode')
                    calls.append((rid, mode))
                    if rid == '3-1' and mode is None:
                        coord_instrs.append(instr)
                        if len(coord_instrs) == 1:
                            return '<tower-delegate to="2-1" mode="code" scope="app.py">修改</tower-delegate>', 'c1'
                        return '收到异常状态，先向用户说明情况。', 'c1'
                    if rid == '2-1' and mode == 'code':
                        (self.workspace / 'app.py').write_text('def run():\n    return -1\n', encoding='utf-8')
                        return worker_reply, 'w1'
                    raise AssertionError(f'auto-chain should NOT have run: {rid} {mode}')

                if extra_meta.get('worker_error'):
                    orig_exec = team_orchestrator._execute_role_step

                    def wrap_exec(*args, **kwargs):
                        res = orig_exec(*args, **kwargs)
                        if args[3]['id'] == '2-1':
                            res['reply_meta']['worker_error'] = True
                        return res

                    ctx_patch = patch.object(team_orchestrator, '_execute_role_step', side_effect=wrap_exec)
                else:
                    ctx_patch = patch.object(final_gate, 'should_run_final_gate', return_value=False)

                with ctx_patch, patch.object(final_gate, 'should_run_final_gate', return_value=False):
                    outcome = team_orchestrator._run_dynamic_flow(
                        self.board, sid, cfg, roles['3-1'], '修复并测试',
                        user_goal='修复并测试', turn_start_seq=turn_start_seq,
                        turn_user_text='修复并测试', worker_executor=fake_exec, stop_event=Event(),
                    )
                self.assertEqual(outcome, 'completed')
                self.assertEqual(calls[:3], [('3-1', None), ('2-1', 'code'), ('3-1', None)])
                self.assertFalse(any(m == 'review' for _, m in calls))
                self.assertIn('[@2-1', coord_instrs[1])
                entries = teams.list_ledger_entries(sid, after_seq=turn_start_seq)
                self.assertFalse(any((e.get('meta') or {}).get('auto_chained_from') for e in entries))

    def test_pure_low_risk_asset_edit_skips_forced_auto_review(self):
        self._init_git_repo()
        for case_name, coord_id, scope_str, rel_path, content in (
            ('pure_doc', '2-2', 'docs/guide.md', 'docs/guide.md', '# Guide\n'),
            ('pure_test', '3-1', 'tests/test_app.py', 'tests/test_app.py', 'def test_ok(): pass\n'),
        ):
            with self.subTest(case=case_name):
                sid = f'auto-chain-low-risk-{case_name}'
                cfg, roles = self._init_tiered_session(sid)
                turn_start_seq = teams.append_ledger_entry(sid, 'user', '更新低风险资源')

                calls = []
                coord_calls = 0

                def fake_exec(role, _prompt, _instr):
                    nonlocal coord_calls
                    rid = role['id']
                    mode = role.get('action_mode')
                    calls.append((rid, mode))
                    if rid == coord_id and mode is None:
                        coord_calls += 1
                        if coord_calls == 1:
                            return f'<tower-delegate to="1-2" mode="code" scope="{scope_str}">更新</tower-delegate>', 'c1'
                        return '已完成更新。', 'c1'
                    if rid == '1-2' and mode == 'code':
                        target = self.workspace / rel_path
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(content, encoding='utf-8')
                        return f'已更新 {rel_path}，Ran 1 test OK', 'w1'
                    raise AssertionError(f'unexpected call: {rid} {mode}')

                with patch.object(final_gate, 'evaluate', return_value={
                    'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'item_updates': [],
                }):
                    outcome = team_orchestrator._run_dynamic_flow(
                        self.board, sid, cfg, roles[coord_id], '更新低风险资源',
                        user_goal='更新低风险资源', turn_start_seq=turn_start_seq,
                        turn_user_text='更新低风险资源', worker_executor=fake_exec, stop_event=Event(),
                    )

                self.assertEqual(outcome, 'completed')
                self.assertEqual(coord_calls, 2)
                self.assertEqual(calls, [(coord_id, None), ('1-2', 'code'), (coord_id, None)])

    def test_ordinary_coding_task_without_review_request_skips_sync_auto_review(self):
        self._init_git_repo()
        sid = 'auto-chain-skip-sync-review'
        cfg, roles = self._init_tiered_session(sid)
        turn_start_seq = teams.append_ledger_entry(sid, 'user', '修复 app.py 返回值')

        calls = []
        coord_calls = 0

        def fake_exec(role, _prompt, instr):
            nonlocal coord_calls
            rid = role['id']
            mode = role.get('action_mode')
            calls.append((rid, mode))
            if rid == '2-2' and mode is None:
                coord_calls += 1
                if coord_calls == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="app.py">修改 app.py</tower-delegate>', 'coord-2-2'
                self.assertIn('[@2-1', instr)
                self.assertNotIn('[@2-2', instr)
                return '已完成修改并自测通过，直接交付。', 'coord-2-2'
            if rid == '2-1' and mode == 'code':
                (self.workspace / 'app.py').write_text('def run():\n    return 42\n', encoding='utf-8')
                return '已更新 app.py，Ran 3 tests in 0.1s OK', 'worker-2-1'
            raise AssertionError(f'sync auto-review should NOT have run: {rid} {mode}')

        with patch.object(final_gate, 'classify_gate_mode', return_value='light'), \
             patch.object(final_gate, 'should_run_final_gate', return_value=True), \
             patch.object(final_gate, 'evaluate', return_value={
                 'verdict': 'PASS', 'summary': '终验通过', 'hard_issues': [], 'item_updates': [],
             }) as mock_gate:
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, roles['2-2'], '修复 app.py 返回值',
                user_goal='修复 app.py 返回值', turn_start_seq=turn_start_seq,
                turn_user_text='修复 app.py 返回值', worker_executor=fake_exec, stop_event=Event(),
            )

        self.assertEqual(outcome, 'completed')
        self.assertEqual(coord_calls, 2)
        mock_gate.assert_called_once()
        self.assertEqual(calls, [('2-2', None), ('2-1', 'code'), ('2-2', None)])
        entries = teams.list_ledger_entries(sid, after_seq=turn_start_seq)
        self.assertFalse(any((e.get('meta') or {}).get('auto_chained_from') for e in entries))

        # A legacy sync_auto_review preference cannot force a cold review on an ordinary intermediate wave.
        sid2 = 'auto-chain-cfg-sync-review'
        cfg2, roles2 = self._init_tiered_session(sid2)
        cfg2['sync_auto_review'] = True
        teams.update_team_session_config(sid2, cfg2)
        turn_start_seq2 = teams.append_ledger_entry(sid2, 'user', '修复 app.py 返回值')
        calls2 = []
        coord_calls2 = 0

        def fake_exec2(role, _prompt, instr):
            nonlocal coord_calls2
            rid = role['id']
            mode = role.get('action_mode')
            calls2.append((rid, mode, role.get('auto_chained_from')))
            if rid == '2-2' and mode is None:
                coord_calls2 += 1
                if coord_calls2 == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="app.py">修改 app.py</tower-delegate>', 'coord-2-2'
                self.assertNotIn('评审结论：PASS', instr)
                return '已完成修改并自测通过。', 'coord-2-2'
            if rid == '2-1' and mode == 'code':
                (self.workspace / 'app.py').write_text('def run():\n    return 84\n', encoding='utf-8')
                return '已更新 app.py，Ran 3 tests in 0.1s OK', 'worker-2-1'
            if rid == '2-2' and mode == 'review':
                return '<tower-verdict status="PASS">核验通过</tower-verdict>', 'worker-2-2-review'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        with patch.object(final_gate, 'should_run_final_gate', return_value=False):
            outcome2 = team_orchestrator._run_dynamic_flow(
                self.board, sid2, cfg2, roles2['2-2'], '修复 app.py 返回值',
                user_goal='修复 app.py 返回值', turn_start_seq=turn_start_seq2,
                turn_user_text='修复 app.py 返回值', worker_executor=fake_exec2, stop_event=Event(),
            )
        self.assertEqual(outcome2, 'completed')
        self.assertEqual(calls2, [('2-2', None, None), ('2-1', 'code', None), ('2-2', None, None)])

    def test_auto_chain_false_disables_chaining(self):
        self._init_git_repo()
        sid = 'auto-chain-disabled'
        cfg, roles = self._init_tiered_session(sid, auto_chain=False)
        turn_start_seq = teams.append_ledger_entry(sid, 'user', '修复 app.py 并做代码审查')

        calls = []
        coord_calls = 0

        def fake_exec(role, _prompt, instr):
            nonlocal coord_calls
            rid = role['id']
            mode = role.get('action_mode')
            calls.append((rid, mode))
            if rid == '2-2' and mode is None:
                coord_calls += 1
                if coord_calls == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="app.py">改 app.py</tower-delegate>', 'c1'
                if coord_calls == 2:
                    self.assertIn('[@2-1', instr)
                    return '<tower-delegate to="2-2" mode="review" scope="app.py">手动审查</tower-delegate>', 'c1'
                return '手动审查通过，完成。', 'c1'
            if rid == '2-1' and mode == 'code':
                (self.workspace / 'app.py').write_text('def run():\n    return 9\n', encoding='utf-8')
                return '已更新 app.py，Ran 2 tests OK', 'w1'
            if rid == '2-2' and mode == 'review':
                self.assertIsNone(role.get('auto_chained_from'))
                return '<tower-verdict status="PASS">PASS</tower-verdict>', 'w-rev'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'item_updates': [],
        }):
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, roles['2-2'], '修复 app.py 并做代码审查',
                user_goal='修复 app.py 并做代码审查', turn_start_seq=turn_start_seq,
                turn_user_text='修复 app.py 并做代码审查', worker_executor=fake_exec, stop_event=Event(),
            )

        self.assertEqual(outcome, 'completed')
        self.assertEqual(coord_calls, 3)
        self.assertEqual(calls, [('2-2', None), ('2-1', 'code'), ('2-2', None), ('2-2', 'review'), ('2-2', None)])

    def test_multi_coder_revise_wakes_coordinator_for_arbitration(self):
        self._init_git_repo()
        sid = 'auto-chain-multi-coder'
        cfg, roles = self._init_tiered_session(sid)
        turn_start_seq = teams.append_ledger_entry(sid, 'user', '并行修改两个模块并做代码审查')

        calls = []
        coord_instrs = []

        def fake_exec(role, _prompt, instr):
            rid = role['id']
            mode = role.get('action_mode')
            calls.append((rid, mode, role.get('auto_chained_from')))
            if rid == '3-1' and mode is None:
                coord_instrs.append(instr)
                if len(coord_instrs) == 1:
                    return (
                        '<tower-delegate to="2-1" mode="code" slice="a" scope="mod_a.py">实现 mod_a</tower-delegate>'
                        '<tower-delegate to="1-2" mode="code" slice="b" scope="mod_b.py">实现 mod_b</tower-delegate>'
                    ), 'c1'
                return '已收到两模块审查 REVISE 反馈，交由主控裁决。', 'c1'
            if rid == '2-1' and mode == 'code':
                (self.workspace / 'mod_a.py').write_text('A = 1\n', encoding='utf-8')
                return 'mod_a 完成，Ran 1 test OK', 'w-21'
            if rid == '1-2' and mode == 'code':
                (self.workspace / 'mod_b.py').write_text('B = 1\n', encoding='utf-8')
                return 'mod_b 完成，Ran 1 test OK', 'w-12'
            if rid == '2-2' and mode == 'review':
                return '<tower-verdict status="REVISE">两处接口不匹配，需主控协调</tower-verdict>', 'w-rev'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        with patch.object(final_gate, 'should_run_final_gate', return_value=False):
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, roles['3-1'], '并行修改两个模块并做代码审查',
                user_goal='并行修改两个模块并做代码审查', turn_start_seq=turn_start_seq,
                turn_user_text='并行修改两个模块并做代码审查', worker_executor=fake_exec, stop_event=Event(),
            )

        self.assertEqual(outcome, 'completed')
        self.assertIn('评审结论：REVISE', coord_instrs[1])
        self.assertEqual(len([c for c in calls if c[1] == 'review']), 1)
        self.assertFalse(any(c[2] == 'review_revise' for c in calls))

    def test_second_revise_wakes_coordinator_without_infinite_loop(self):
        self._init_git_repo()
        sid = 'auto-chain-second-revise'
        cfg, roles = self._init_tiered_session(sid)
        turn_start_seq = teams.append_ledger_entry(sid, 'user', '修复复杂逻辑并做代码审查')

        calls = []
        coord_instrs = []
        code_n = 0
        rev_n = 0

        def fake_exec(role, _prompt, instr):
            nonlocal code_n, rev_n
            rid = role['id']
            mode = role.get('action_mode')
            calls.append((rid, mode, role.get('auto_chained_from')))
            if rid == '3-1' and mode is None:
                coord_instrs.append(instr)
                if len(coord_instrs) == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="app.py">修改 app.py</tower-delegate>', 'c1'
                return '二次审查仍 REVISE，主控介入决策。', 'c1'
            if rid == '2-1' and mode == 'code':
                code_n += 1
                (self.workspace / 'app.py').write_text(f'def run():\n    return {code_n}\n', encoding='utf-8')
                return f'第 {code_n} 次修改完成，Ran 2 tests OK', 'w-21'
            if rid == '2-2' and mode == 'review':
                rev_n += 1
                if rev_n == 1:
                    return '<tower-verdict status="REVISE">第 1 次发现边界缺陷</tower-verdict>', 'w-rev'
                return '<tower-verdict status="REVISE">第 2 次仍未通过，请主控拍板</tower-verdict>', 'w-rev'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        with patch.object(final_gate, 'should_run_final_gate', return_value=False):
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, roles['3-1'], '修复复杂逻辑并做代码审查',
                user_goal='修复复杂逻辑并做代码审查', turn_start_seq=turn_start_seq,
                turn_user_text='修复复杂逻辑并做代码审查', worker_executor=fake_exec, stop_event=Event(),
            )

        self.assertEqual(outcome, 'completed')
        self.assertIn('第 2 次仍未通过', coord_instrs[1])
        self.assertEqual(code_n, 2)
        self.assertEqual(rev_n, 2)
        self.assertEqual(calls[:6], [
            ('3-1', None, None),
            ('2-1', 'code', None),
            ('2-2', 'review', 'code_wave'),
            ('2-1', 'code', 'review_revise'),
            ('2-2', 'review', 'code_wave'),
            ('3-1', None, None),
        ])


class PolicyDelegationInOrchestratorTests(_AutoChainBaseTestCase):
    def test_orchestrator_helpers_delegate_to_team_policy(self):
        self.assertTrue(team_orchestrator._is_low_risk_asset_path('logo.svg'))
        self.assertTrue(team_orchestrator._is_low_risk_asset_path('README'))
        self.assertFalse(team_orchestrator._is_low_risk_asset_path('tatai/core/auth.py'))

        role = {'id': '1-2', 'host': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'}
        with patch.object(team_policy, 'resolve_step_route', wraps=team_policy.resolve_step_route) as spy_route, \
             patch.object(team_orchestrator, '_is_codex_cli_available', return_value=True), \
             patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value={
                 'provider': app_server_bridge.AIDEN_GW_PROVIDER,
                 'model': 'aiden_gw/gpt-6.1-sol',
                 'tier': 'aiden_primary',
             }):
            ret = team_orchestrator._apply_aiden_61_dynamic_route(role, action='ops', is_rework=False)
        self.assertIs(ret, role)
        self.assertEqual(role['model'], 'aiden_gw/gpt-6.1-sol')
        spy_route.assert_called_once()




class IntermediateReviewTimingTests(_AutoChainBaseTestCase):
    def _run_wave(self, *, failed=False, high_risk=False, explicit=False, large=False):
        sid = 'timing-wave'
        cfg, roles = self._init_tiered_session(sid)
        seq = teams.append_ledger_entry(sid, 'user', '改动并审查' if explicit else '实现小功能')
        calls, policy_calls = [], []
        original = team_policy.decide_auto_chain_next
        def policy(**kwargs):
            policy_calls.append(kwargs)
            return original(**kwargs)
        def worker(role, *_):
            calls.append((role['id'], role.get('action_mode')))
            if role['id'] == '3-1':
                if len(calls) == 1:
                    scope = ','.join(f'src/{n}.py' for n in range(5)) if large else 'src/a.py'
                    return f'<tower-delegate to="2-1" mode="code" scope="{scope}">实现</tower-delegate>', 'coord'
                return '已完成本轮改动', 'coord'
            if role.get('action_mode') == 'review':
                return '<tower-verdict status="PASS">核验通过</tower-verdict>', 'reviewer'
            for path in ([f'src/{n}.py' for n in range(5)] if large else ['src/a.py']):
                target = self.workspace / path
                target.parent.mkdir(exist_ok=True)
                target.write_text('fixed = True\n')
            return ('Ran 1 tests in 0.01s\nFAILED (failures=1)' if failed
                    else 'Ran 1 tests in 0.01s\nOK'), 'coder'
        with patch.object(team_policy, 'decide_auto_chain_next', new=policy), \
             patch.object(team_policy, 'user_explicitly_requested_code_review', return_value=explicit), \
             patch.object(final_gate, 'has_high_risk_changed_files', return_value=high_risk), \
             patch.object(final_gate, 'has_sensitive_changes', return_value=False):
            outcome = team_orchestrator._run_dynamic_flow(self.board, sid, cfg, roles['3-1'], '实现小功能',
                turn_user_text='实现小功能', turn_start_seq=seq, worker_executor=worker, stop_event=Event())
        self.assertEqual(outcome, 'completed')
        return policy_calls, calls

    def test_small_wave_defers_with_real_policy_and_gate_enabled(self):
        policy_calls, calls = self._run_wave()
        self.assertTrue(policy_calls[0]['defer_intermediate_sync_review'])
        self.assertFalse(any(action == 'review' for _, action in calls))

    def test_explicit_high_risk_and_large_waves_keep_immediate_review(self):
        for options in ({'explicit': True}, {'high_risk': True}, {'large': True}):
            policy_calls, calls = self._run_wave(**options)
            self.assertFalse(policy_calls[0]['defer_intermediate_sync_review'])
            self.assertTrue(any(action == 'review' for _, action in calls))

    def test_failed_code_wave_skips_review_policy(self):
        policy_calls, calls = self._run_wave(failed=True)
        self.assertEqual(policy_calls, [])
        self.assertFalse(any(action == 'review' for _, action in calls))


class DeliveryIndependentReviewTests(_AutoChainBaseTestCase):
    def test_delivery_tags_require_concentrated_current_tree_review_even_when_gate_disabled(self):
        self._init_git_repo()
        sid = 'delivery-concentrated-review'
        cfg, roles = self._init_tiered_session(sid, gate_enabled=False)
        seq = teams.append_ledger_entry(sid, 'user', '实现小功能')
        coordinator_calls, review_calls = [], []
        def worker(role, _prompt, instruction):
            if role['id'] == '3-1':
                coordinator_calls.append(instruction)
                if len(coordinator_calls) == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="src/a.py">实现</tower-delegate>', 'coord'
                if len(coordinator_calls) == 2:
                    return '开发完成，待合回。<tower-merge-to-main />', 'coord'
                if len(coordinator_calls) == 3:
                    self.assertIn('当前代码树', instruction)
                    return '<tower-delegate to="2-2" mode="review" scope="src/a.py">集中独立审查</tower-delegate>', 'coord'
                return '开发完成，待合回。<tower-merge-to-main />', 'coord'
            if role.get('action_mode') == 'review':
                review_calls.append(role['id'])
                return '<tower-verdict status="PASS">核验通过</tower-verdict>', 'reviewer'
            target = self.workspace / 'src/a.py'
            target.parent.mkdir(exist_ok=True)
            target.write_text('fixed = True\n')
            return 'Ran 1 tests in 0.01s\nOK', 'coder'
        with patch.object(final_gate, 'evaluate') as evaluate:
            outcome = team_orchestrator._run_dynamic_flow(self.board, sid, cfg, roles['3-1'], '实现小功能',
                turn_user_text='实现小功能', turn_start_seq=seq, worker_executor=worker, stop_event=Event())
        self.assertEqual(outcome, 'completed')
        self.assertEqual(len(coordinator_calls), 4)
        self.assertEqual(review_calls, ['2-2'])
        evaluate.assert_not_called()


if __name__ == '__main__':
    unittest.main()
