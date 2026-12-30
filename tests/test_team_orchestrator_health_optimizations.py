"""Unit tests for intra-turn coordinator rotation, diff-budget review sharding, and terminal verification guard."""
import json
import os
import sys
import tempfile
from pathlib import Path
from threading import Event
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_server_bridge
import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, review_guard, team_orchestrator, teams
from tatai.web import handler as web_handler
from tatai.core import async_code_review, proposal_review, team_policy
import subprocess


class _IsolatedHealthTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.patches = [
            patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='0'),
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
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self):
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()


class LifecycleReviewRuntimeTests(_IsolatedHealthTestCase):
    def init_session(self, sid='lifecycle-review', *, sync=False):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg.update(auto_chain=False, sync_auto_review=sync)
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(sid, cfg, virtual_root=True)
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                    'cwd': str(self.workspace), 'status': 'running'}
        return cfg, {r['id']: r for r in teams.active_roles(cfg)}

    def git_workspace(self):
        for args in (['init', '-q'], ['config', 'user.email', 'test@example.invalid'],
                     ['config', 'user.name', 'Isolated Test']):
            subprocess.run(['git', *args], cwd=self.workspace, check=True, capture_output=True)
        (self.workspace / 'src').mkdir(exist_ok=True)
        (self.workspace / 'src/service.py').write_text('value = 1\n')
        subprocess.run(['git', 'add', '.'], cwd=self.workspace, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '-qm', 'fixture'], cwd=self.workspace, check=True, capture_output=True)

    def test_review_deflection_snapshot_safety_and_explicit_override(self):
        cfg, roles = self.init_session()
        item = (dict(roles['2-2'], _orch_node_id='review-node'), '核对', False, None, False, None,
                {'scope': ['src/service.py']}, {'action_mode': 'review'})
        for snapshot, expect_deferred in (({'diff_text': '完整差异'}, True),
                                          ({'diff_text': '截断差异', 'truncated': True}, False), ({}, False)):
            with self.subTest(snapshot=snapshot), patch.object(async_code_review, 'capture_diff_snapshot',
                                                               return_value=snapshot), \
                    patch.object(team_orchestrator.runtime_bridge, 'cancel_dispatch_nodes') as cancel:
                kept, deferred, notices = team_orchestrator._deflect_unsolicited_sync_reviews(
                    'lifecycle-review', [item], changed_files=[], cwd=str(self.workspace),
                    turn_start_head='head', orch_run_id='run')
                self.assertEqual(deferred, expect_deferred)
                self.assertEqual(bool(kept), not expect_deferred)
                self.assertEqual(bool(notices), expect_deferred)
                if expect_deferred:
                    cancel.assert_called_once_with('run', ['review-node'], reason='deferred_to_async_review')
                else:
                    cancel.assert_not_called()
        with patch.object(async_code_review, 'capture_diff_snapshot') as capture:
            forced = (*item[:7], {'action_mode': 'review', 'force_sync_review': True})
            kept, deferred, _ = team_orchestrator._deflect_unsolicited_sync_reviews(
                'lifecycle-review', [forced], changed_files=[], cwd=str(self.workspace), turn_start_head='head')
            self.assertEqual(kept, [forced])
            self.assertFalse(deferred)
            capture.assert_not_called()
        parsed = teams.parse_delegations_v4(
            '<tower-delegate to="2-2" mode="review" sync_review="true">高危同步复核</tower-delegate>',
            list(roles.values()))
        self.assertTrue(parsed[0][7]['force_sync_review'])
        self.assertTrue(team_orchestrator._normalize_routing_meta(parsed[0][7])['force_sync_review'])

    def test_no_production_review_is_skipped_before_worker_and_node_is_canceled(self):
        cfg, roles = self.init_session()
        calls = []
        original = team_orchestrator._execute_role_step

        def step(*args, **kwargs):
            result = original(*args, **kwargs)
            if result.get('delegations'):
                d = result['delegations'][0]
                result['delegations'] = [(dict(d[0], _orch_node_id='sync-node'), *d[1:])]
                result['orchestration_run_id'] = 'sync-run'
            return result

        def worker(role, prompt, instruction):
            calls.append(role['id'])
            return ('<tower-delegate to="2-2" mode="review" scope="tests/test_service.py">核对测试</tower-delegate>'
                    if len(calls) == 1 else '已完成定向验证。'), None

        seq = teams.append_ledger_entry('lifecycle-review', 'user', '完成测试调整')
        with patch.object(team_orchestrator, '_execute_role_step', side_effect=step), \
                patch.object(team_orchestrator.runtime_bridge, 'cancel_dispatch_nodes') as cancel:
            outcome = team_orchestrator._run_dynamic_flow(self.board, 'lifecycle-review', cfg, roles['3-1'],
                '完成测试调整', turn_start_seq=seq, turn_user_text='完成测试调整', worker_executor=worker)
        self.assertEqual(outcome, 'completed')
        self.assertEqual(calls, ['3-1', '3-1'])
        cancel.assert_any_call('sync-run', ['sync-node'], reason='unsolicited_sync_review_skipped')
        records = teams.list_ledger_entries('lifecycle-review')
        self.assertTrue(any(e['meta'].get('kind') == 'sync_review_skipped' for e in records))

    def test_complete_production_diff_defers_to_one_background_review_after_tests(self):
        self.git_workspace()
        cfg, roles = self.init_session()
        calls, coordinator_calls = [], 0

        def worker(role, prompt, instruction):
            nonlocal coordinator_calls
            calls.append(role['id'])
            if role['id'] == '3-1':
                coordinator_calls += 1
                if coordinator_calls == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="src/service.py">修改实现并验证</tower-delegate>', None
                if coordinator_calls == 2:
                    return '<tower-delegate to="2-2" mode="review" scope="src/service.py">独立复核</tower-delegate>', None
                return '已完成定向验证。Ran 1 tests in 0.1s\nOK', None
            self.assertEqual(role['id'], '2-1')
            (self.workspace / 'src/service.py').write_text('value = 2\n')
            return '实现已更新。Ran 1 tests in 0.1s\nOK', None

        seq = teams.append_ledger_entry('lifecycle-review', 'user', '直接开始改并验证')
        with patch.object(async_code_review, 'schedule_async_code_review') as schedule:
            outcome = team_orchestrator._run_dynamic_flow(self.board, 'lifecycle-review', cfg, roles['3-1'],
                '直接开始改并验证', user_goal='直接开始改并验证', turn_user_text='直接开始改并验证',
                turn_start_seq=seq, worker_executor=worker)
        self.assertEqual(outcome, 'completed')
        self.assertNotIn('2-2', calls)
        schedule.assert_called_once()
        self.assertEqual(schedule.call_args.kwargs['trigger_reason'], 'deferred_sync_review')
        self.assertIn('src/service.py', schedule.call_args.kwargs['snapshot']['real_code_files'])

    def test_deferred_existing_diff_keeps_scope_until_tested_background_review(self):
        self.git_workspace()
        (self.workspace / 'src/service.py').write_text('value = 2\n')
        cfg, roles = self.init_session()
        calls = []
        def worker(role, prompt, instruction):
            calls.append(role['id'])
            if len(calls) == 1:
                return '<tower-delegate to="2-2" mode="review" scope="src/service.py">核对已有改动</tower-delegate>', None
            return '已验证已有改动。Ran 1 tests in 0.1s\nOK', None
        with patch.object(async_code_review, 'schedule_async_code_review') as schedule:
            outcome = team_orchestrator._run_dynamic_flow(self.board, 'lifecycle-review', cfg, roles['3-1'],
                '完成定向验证', worker_executor=worker)
        self.assertEqual(outcome, 'completed')
        self.assertEqual(calls, ['3-1', '3-1'])
        schedule.assert_called_once()
        self.assertEqual(schedule.call_args.kwargs['trigger_reason'], 'deferred_sync_review')
        self.assertIn('src/service.py', schedule.call_args.kwargs['snapshot']['real_code_files'])

    def test_user_requested_review_and_config_sync_review_are_not_deflected(self):
        for prompt, sync in (('请做代码审查', False), ('核对本轮', True)):
            with self.subTest(prompt=prompt):
                sid = 'explicit-review-' + str(sync)
                cfg, roles = self.init_session(sid, sync=sync)
                calls = []
                def worker(role, full_prompt, instruction):
                    calls.append(role['id'])
                    if len(calls) == 1:
                        return '<tower-delegate to="2-2" mode="review" scope="tests/test_service.py">核对</tower-delegate>', None
                    return '<tower-verdict status="PASS">通过</tower-verdict>', None
                with patch.object(team_orchestrator, '_deflect_unsolicited_sync_reviews') as deflect:
                    outcome = team_orchestrator._run_dynamic_flow(self.board, sid, cfg, roles['3-1'], prompt,
                        turn_user_text=prompt, user_goal=prompt, worker_executor=worker)
                self.assertEqual(outcome, 'completed')
                self.assertIn('2-2', calls)
                deflect.assert_not_called()

    def test_repeated_unsolicited_reviews_fuse_instead_of_running_sync_or_looping(self):
        cfg, roles = self.init_session()
        calls = []
        def worker(role, prompt, instruction):
            calls.append(role['id'])
            return '<tower-delegate to="2-2" mode="review" scope="tests/test_service.py">继续核对</tower-delegate>', None
        outcome = team_orchestrator._run_dynamic_flow(self.board, 'lifecycle-review', cfg, roles['3-1'],
            '完成定向验证', worker_executor=worker)
        self.assertEqual(outcome, 'paused_checkpoint')
        self.assertEqual(calls, ['3-1'] * 3)
        cp = teams.get_team_session('lifecycle-review')['state']['checkpoint']
        self.assertEqual(cp['kind'], 'sync_review_deflection_fuse')
        self.assertEqual(cp['sync_review_deflect_count'], 2)

    def dependency_review_case(self, *, structured, scope, snapshot_mode='complete', test_only=False):
        subprocess.run(['git', 'reset', '--hard', 'HEAD'], cwd=self.workspace, check=True, capture_output=True)
        changed_path = 'tests/test_service.py' if test_only else 'src/service.py'
        target = self.workspace / changed_path
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('value = 1\n')
            subprocess.run(['git', 'add', '.'], cwd=self.workspace, check=True, capture_output=True)
            subprocess.run(['git', 'commit', '-qm', 'test fixture'], cwd=self.workspace, check=True, capture_output=True)
        sid = f"dependency-{structured}-{scope}-{snapshot_mode}-{test_only}"
        cfg, roles = self.init_session(sid)
        calls, dag_outcomes, snapshots, write_positions, verify_positions = [], [], [], [], []
        original_step = team_orchestrator._execute_role_step
        original_dag = team_orchestrator.runtime_bridge.execute_structured_dag
        original_snapshot = async_code_review.capture_diff_snapshot

        def snapshot(cwd, **kwargs):
            # Every policy snapshot must see the just-completed writer, never the pre-write tree.
            self.assertEqual(target.read_text(), 'value = 2\n')
            self.assertIn(changed_path, kwargs['changed_files'])
            snapshots.append(kwargs)
            captured = original_snapshot(cwd, **kwargs)
            if snapshot_mode == 'truncated':
                captured['truncated'] = True
            elif snapshot_mode == 'missing':
                captured['diff_text'] = ''
            return captured

        def step(*args, **kwargs):
            result = original_step(*args, **kwargs)
            if structured and result.get('delegations'):
                items = result['delegations']
                nodes = []
                for idx, item in enumerate(items):
                    item = (dict(item[0], _orch_node_id=f'{sid}-node-{idx}'), *item[1:])
                    nodes.append(dict(node_id=f'{sid}-node-{idx}', delegation=item, ready=idx == 0,
                                      depends_on=[] if idx == 0 else [f'{sid}-node-{idx-1}']))
                result.update(delegations=[nodes[0]['delegation']], has_dependencies=True,
                              orchestration_run_id=sid, dag_nodes=nodes)
            return result

        def dag(*args, **kwargs):
            outcome = original_dag(*args, **kwargs)
            dag_outcomes.append(outcome)
            return outcome

        def worker(role, prompt, instruction):
            calls.append(role['id'])
            if role['id'] == '3-1':
                if calls.count('3-1') == 1:
                    review_scope = f' scope="{changed_path}"' if scope else ''
                    return (f'<tower-delegate to="2-1" mode="code" slice="write" scope="{changed_path}">修改实现</tower-delegate>'
                            f'<tower-delegate to="2-2" mode="review" slice="review" depends_on="write"{review_scope}>独立复核</tower-delegate>'
                            '<tower-delegate to="1-2" mode="ops" slice="verify" depends_on="review">运行定向测试</tower-delegate>'), None
                return '已完成定向验证。Ran 1 tests in 0.1s\nOK', None
            if role.get('action_mode') == 'code' or '修改实现' in instruction:
                write_positions.append(len(calls))
                target.write_text('value = 2\n')
                return '已完成改动。', None
            self.assertEqual(target.read_text(), 'value = 2\n')
            if role['id'] == '2-2':
                return '<tower-verdict status="PASS">同步复核通过</tower-verdict>', None
            self.assertEqual(role['id'], '1-2')
            verify_positions.append(len(calls))
            return 'Ran 1 tests in 0.1s\nOK', None

        seq = teams.append_ledger_entry(sid, 'user', '直接开始改并验证')
        with patch.object(team_orchestrator, '_execute_role_step', side_effect=step), \
                patch.object(team_orchestrator.runtime_bridge, 'execute_structured_dag', side_effect=dag), \
                patch.object(team_orchestrator.runtime_bridge, 'cancel_dispatch_nodes') as cancel, \
                patch.object(async_code_review, 'capture_diff_snapshot', side_effect=snapshot), \
                patch.object(async_code_review, 'schedule_async_code_review') as schedule:
            outcome = team_orchestrator._run_dynamic_flow(self.board, sid, cfg, roles['3-1'],
                '直接开始改并验证', turn_user_text='直接开始改并验证', turn_start_seq=seq, worker_executor=worker)
        self.assertEqual(outcome, 'completed')
        self.assertEqual(len(dag_outcomes), 1)
        self.assertFalse(dag_outcomes[0]['canceled_node_ids'], (calls, dag_outcomes))
        self.assertFalse(dag_outcomes[0]['failed_node_ids'])
        self.assertIn('1-2', calls)  # A legal descendant still runs after a deflected review.
        cancel.assert_not_called()
        deferred = not test_only and snapshot_mode == 'complete'
        self.assertEqual(calls.count('2-2'), 0 if deferred or test_only else 1)
        self.assertLess(write_positions[0], verify_positions[0])
        entries = teams.list_ledger_entries(sid, after_seq=seq)
        kind = 'sync_review_skipped' if test_only else 'sync_review_deferred'
        if deferred or test_only:
            self.assertTrue(any(e['meta'].get('kind') == kind for e in entries))
            review_result = next(r for r in dag_outcomes[0]['results'].values()
                                 if isinstance(r, dict) and r.get('outputs', {}).get('deflected_sync_review'))
            self.assertEqual(review_result['status'], 'completed')
            self.assertEqual(review_result['verdict'], '')
            self.assertEqual(review_result['outputs']['deferred_to_async_review'], deferred)
            self.assertFalse(any(e['entry_kind'] == 'role_reply' and e['role_id'] == '2-2' for e in entries))
        if deferred:
            schedule.assert_called_once()
            self.assertEqual(schedule.call_args.kwargs['trigger_reason'], 'deferred_sync_review')
            self.assertIn(changed_path, schedule.call_args.kwargs['snapshot']['real_code_files'])
            self.assertTrue(snapshots)
        else:
            schedule.assert_not_called()
        if test_only:
            self.assertFalse(snapshots)

    def test_dependency_production_review_defers_after_write_and_keeps_descendants(self):
        self.git_workspace()
        for structured in (True, False):
            for scope in (True, False):
                with self.subTest(structured=structured, scope=scope):
                    self.dependency_review_case(structured=structured, scope=scope)

    def test_dependency_review_preserves_truncated_and_missing_diff_sync_fallback(self):
        self.git_workspace()
        for structured in (True, False):
            for scope in (True, False):
                for mode in ('truncated', 'missing'):
                    with self.subTest(structured=structured, scope=scope, snapshot=mode):
                        self.dependency_review_case(structured=structured, scope=scope, snapshot_mode=mode)

    def test_dependency_test_only_review_skips_without_canceling_descendants(self):
        self.git_workspace()
        for structured in (True, False):
            with self.subTest(structured=structured):
                self.dependency_review_case(structured=structured, scope=True, test_only=True)

    def test_many_sensitive_files_do_not_synthesize_unsolicited_sync_auto_review(self):
        cfg, roles = self.init_session()
        cfg['auto_chain'] = True
        calls = []
        def worker(role, prompt, instruction):
            calls.append(role['id'])
            if len(calls) == 1:
                return '<tower-delegate to="2-1" mode="code">改动五处实现</tower-delegate>', None
            if role['id'] == '2-1':
                for i in range(5):
                    (self.workspace / f'auth_{i}.py').write_text('value = 1\n')
                return 'Ran 5 tests in 0.1s\nOK', None
            return '已完成验证。', None
        with patch.object(team_orchestrator.team_policy, 'decide_auto_chain_next',
                          return_value=None) as decide:
            team_orchestrator._run_dynamic_flow(self.board, 'lifecycle-review', cfg, roles['3-1'],
                '直接开始改并验证', turn_user_text='直接开始改并验证', worker_executor=worker)
        self.assertTrue(decide.called)
        for call in decide.call_args_list:
            self.assertFalse(call.kwargs['explicit_code_review_requested'])
            self.assertTrue(call.kwargs['defer_intermediate_sync_review'])

    def test_internal_callbacks_skip_proposal_review_but_due_structured_watch_is_reviewed(self):
        for trigger, task, internal, draft, expected in (
            ('human', 'post_deploy_report', False, '部署回执已完成。', False),
            ('async_watch', '', True, '任务仍在运行。', False),
            ('gate_rework', '', False, '返修结果已确认。', False),
            ('async_watch', '', False, '下一步方案。<tower-spec>分开执行与验收</tower-spec>', True),
        ):
            with self.subTest(trigger=trigger, task=task, internal=internal):
                sid = 'control-' + trigger + task + str(internal)
                cfg, roles = self.init_session(sid)
                teams.update_team_state(sid, last_turn_trigger_kind=trigger, active_internal_worktree_task=task)
                with patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='1'), \
                        patch.object(proposal_review, 'resolve_proposal_review_target', return_value={'host': 'codex'}), \
                        patch.object(proposal_review, 'evaluate_proposal',
                                     return_value={'status': 'passed', 'verdict': 'PASS'}) as evaluate:
                    team_orchestrator._run_dynamic_flow(self.board, sid, cfg, roles['3-1'], '只汇报当前状态',
                        internal_control_turn=internal, worker_executor=lambda *args: (draft, None))
                self.assertEqual(evaluate.called, expected)

    def test_reject_ledger_and_reply_metadata_store_bounded_reasons(self):
        cfg, roles = self.init_session()
        review = {'status': 'rejected', 'verdict': 'REJECT', 'summary': '摘' * 400,
                  'issues': [{'category': 'unverified_assumption', 'reason': '因' * 250,
                              'excerpt': '文' * 150}] * 6}
        seq = teams.append_ledger_entry('lifecycle-review', 'user', '请给出下一步方案')
        with patch.dict(os.environ, TOWER_PROPOSAL_REVIEW_ENABLED='1'), \
                patch.object(proposal_review, 'resolve_proposal_review_target', return_value={'host': 'codex'}), \
                patch.object(proposal_review, 'evaluate_proposal', return_value=review), \
                patch.object(proposal_review, 'build_proposal_rework_instruction', return_value=''):
            team_orchestrator._run_dynamic_flow(self.board, 'lifecycle-review', cfg, roles['3-1'],
                '请给出下一步方案', turn_start_seq=seq, worker_executor=lambda *args: ('拟拆开执行边界。', None))
        entries = teams.list_ledger_entries('lifecycle-review', after_seq=seq)
        meta = next(e['meta'] for e in entries if e['meta'].get('kind') == 'proposal_review')
        self.assertEqual(len(meta['summary']), 300)
        self.assertEqual(len(meta['issues']), 4)
        self.assertEqual(len(meta['issues'][0]['reason']), 200)
        self.assertEqual(len(meta['issues'][0]['excerpt']), 120)
        reply = next(e['meta']['proposal_review'] for e in entries if e['entry_kind'] == 'role_reply')
        self.assertEqual(reply, {k: v for k, v in meta.items() if k != 'kind'})


class FirstCallLedgerMetricsTests(_IsolatedHealthTestCase):
    def _extract(self, messages, mem_usage=None, **kwargs):
        sid = 'first-call-metrics-worker'
        self.board.sessions[sid] = {'session_id': sid, 'last_turn_usage': mem_usage}
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': messages}):
            return team_orchestrator._extract_step_turn_metrics(
                self.board, sid, duration_ms=17, allow_flush_wait=False, **kwargs)

    def test_transcript_single_message_keeps_first_call_and_ignores_baseline(self):
        first = dict(first_call_input_tokens=300_000, first_call_cache_read_tokens=0,
                     first_call_cache_write_tokens=12_000)
        usage = dict(tokens=620_000, input_tokens=305_000, cache_read_tokens=300_000,
                     cache_write_tokens=12_000, output_tokens=3_000, reasoning_tokens=100, **first)
        messages = [{'role': 'assistant', 'turn_metrics': dict(tokens=999, first_call_input_tokens=999)},
                    {'role': 'assistant', 'turn_metrics': usage}]
        actual = self._extract(messages, baseline_count=1)
        self.assertEqual(actual, dict(duration_ms=17, **usage))

    def test_transcript_merge_latches_first_observed_request_not_sum_or_last(self):
        first = dict(tokens=301_000, input_tokens=300_000, cache_read_tokens=0, output_tokens=1_000,
                     first_call_input_tokens=300_000, first_call_cache_read_tokens=0)
        second = dict(tokens=307_000, input_tokens=5_000, cache_read_tokens=300_000, output_tokens=2_000,
                      first_call_input_tokens=5_000, first_call_cache_read_tokens=300_000,
                      first_call_cache_write_tokens=7)
        actual = self._extract([{'role': 'assistant', 'turn_metrics': first},
                                {'role': 'assistant', 'turn_metrics': second}])
        self.assertEqual(actual, dict(duration_ms=17, tokens=608_000, input_tokens=305_000,
            cache_read_tokens=300_000, output_tokens=3_000,
            first_call_input_tokens=300_000, first_call_cache_read_tokens=0))

    def test_merge_skips_unobserved_entries_but_zero_observation_latches(self):
        for first_fields in ({'first_call_input_tokens': 0, 'first_call_cache_read_tokens': 0},
                             {'first_call_cache_read_tokens': 0}, {'first_call_cache_write_tokens': 3}):
            with self.subTest(first_fields=first_fields):
                messages = [{'role': 'assistant', 'turn_metrics': {'tokens': 10}},
                            {'role': 'assistant', 'turn_metrics': dict(tokens=20, **first_fields)},
                            {'role': 'assistant', 'turn_metrics': dict(tokens=30,
                                first_call_input_tokens=300_000, first_call_cache_read_tokens=0)}]
                self.assertEqual(self._extract(messages), dict(duration_ms=17, tokens=60, **first_fields))

    def test_memory_fallback_keeps_all_first_call_fields_and_total_alias(self):
        usage = dict(input_tokens=305_000, cache_read_tokens=300_000, cache_write_tokens=12_000,
                     output_tokens=3_000, first_call_input_tokens=300_000,
                     first_call_cache_read_tokens=0, first_call_cache_write_tokens=12_000)
        for total_key in ('tokens', 'total_tokens'):
            with self.subTest(total_key=total_key):
                actual = self._extract([], dict(usage, **{total_key: 620_000}))
                self.assertEqual(actual, dict(duration_ms=17, tokens=620_000, **usage))

    def test_legacy_and_invalid_fields_do_not_change_old_structure(self):
        legacy = dict(tokens=11, input_tokens=7, cache_read_tokens=2, cache_write_tokens=0, output_tokens=2)
        for fields in ({}, dict(first_call_input_tokens=True, first_call_cache_read_tokens=-1,
                               first_call_cache_write_tokens=0),
                       dict(first_call_input_tokens='7', first_call_cache_read_tokens=2.0,
                            first_call_cache_write_tokens=-3)):
            with self.subTest(fields=fields):
                usage = dict(legacy, **fields)
                for actual in (self._extract([{'role': 'assistant', 'turn_metrics': usage}]),
                               self._extract([], usage),
                               self._extract([{'role': 'assistant', 'turn_metrics': usage},
                                              {'role': 'assistant', 'turn_metrics': usage}])):
                    self.assertFalse(any(k.startswith('first_call_') for k in actual))
                self.assertEqual(self._extract([], usage), dict(duration_ms=17, **legacy))
        self.assertEqual(self._extract([], None), {'duration_ms': 17})

    def test_transcript_usage_fallback_also_preserves_first_call(self):
        messages = [{'role': 'user', 'text': 'one'},
                    {'role': 'assistant', 'usage': dict(tokens=30, input_tokens=30,
                        first_call_input_tokens=30, first_call_cache_read_tokens=0)},
                    {'role': 'user', 'text': 'two'},
                    {'role': 'assistant', 'usage': dict(tokens=40, input_tokens=4, cache_read_tokens=36,
                        first_call_input_tokens=4, first_call_cache_read_tokens=36)}]
        self.assertEqual(self._extract(messages), dict(duration_ms=17, tokens=70, input_tokens=34,
            cache_read_tokens=36, first_call_input_tokens=30, first_call_cache_read_tokens=0))

    def test_stale_memory_observation_does_not_bypass_existing_usage_guard(self):
        usage = dict(tokens=300_000, input_tokens=300_000,
                     first_call_input_tokens=300_000, first_call_cache_read_tokens=0)
        actual = self._extract([], usage, is_reused_worker=True,
                               pre_usage_sig=team_orchestrator._usage_signature(usage))
        self.assertEqual(actual, {'duration_ms': 17})


class IntraTurnCoordinatorRotationTests(_IsolatedHealthTestCase):
    def _setup_coord(
        self,
        root_sid,
        *,
        worker_sid='coord-worker-1',
        cursor_seq=10,
        ctx_tokens=0,
        idle_age=0.0,
        compaction_count=0,
        last_turn_usage=None,
        virtual_root=True,
    ):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate'] = {
            'enabled': True, 'host': 'codex', 'harness': 'cli', 'model': '', 'effort': 'high', 'max_rejections': 2,
        }
        teams.enable_team_session(root_sid, cfg, virtual_root=virtual_root)
        coord_role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        now = time.time()
        self.board.sessions[root_sid] = {
            'session_id': root_sid,
            'provider': 'antigravity',
            'cwd': str(self.workspace),
            'status': 'running',
        }
        worker_rec = {
            'session_id': worker_sid,
            'provider': coord_role['host'],
            'cwd': str(self.workspace),
            'status': 'completed',
            'context_tokens': ctx_tokens,
            'compaction_count': compaction_count,
            'last_activity_at': now - idle_age,
            'updated_at': now - idle_age,
        }
        if last_turn_usage is not None:
            worker_rec['last_turn_usage'] = last_turn_usage
        self.board.sessions[worker_sid] = worker_rec
        teams.bind_worker_session(root_sid, '3-1', worker_sid, coord_role['host'], worker_sid)
        if cursor_seq > 0:
            teams.advance_worker_cursor(root_sid, '3-1', cursor_seq)
        return cfg, coord_role

    def test_ttl_constant_calibrated_to_540_seconds(self):
        self.assertEqual(team_orchestrator.COORDINATOR_COLD_CACHE_TTL_SECS, 600.0)
        self.assertEqual(team_orchestrator.COORDINATOR_INTRA_TURN_COLD_MIN_TOKENS, 200_000)
        self.assertEqual(team_orchestrator.COORDINATOR_NEW_TURN_ROTATE_CONTEXT_RATIO, 0.78)
        self.assertEqual(team_orchestrator.COORDINATOR_INTRA_TURN_ROTATE_CONTEXT_RATIO, 0.78)
        self.assertEqual(team_orchestrator.COORDINATOR_COLD_MISS_MIN_RATIO, 0.45)
        self.assertEqual(team_orchestrator.COORDINATOR_COLD_MISS_MAX_CACHE_RATIO, 0.25)
        self.assertEqual(team_orchestrator.COORDINATOR_SETTLED_BOUNDARY_WORKING_SET_TOKENS, 150_000)
        self.assertEqual(team_orchestrator.COORDINATOR_NEW_TURN_MAX_WORKING_SET_TOKENS, 220_000)
        self.assertEqual(team_orchestrator.COORDINATOR_INTRA_TURN_MAX_WORKING_SET_TOKENS, 260_000)

    def test_intra_turn_rotates_on_cold_cache_and_preserves_turn_spec(self):
        # Idle expiration proactively rotates before the next expensive request;
        # crossing the intra-turn working-set hard ceiling rotates and preserves turn_spec.
        root_sid = 'intra-cold-cache'
        cfg, coord_role = self._setup_coord(
            root_sid,
            worker_sid='coord-w-intra-cold-cache',
            cursor_seq=0,
            ctx_tokens=210_000,
            idle_age=1200.0,
        )
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '大工程需求')
        spec_seq = teams.append_ledger_entry(
            root_sid, 'spec', '1. 必须保持向后兼容\n2. 只改核心模块', role_id='3-1',
        )
        teams.advance_worker_cursor(root_sid, '3-1', spec_seq)

        res_idle = team_orchestrator._execute_role_attempt(
            self.board, root_sid, cfg, coord_role, '长等待后继续汇总',
            allow_delegation=True,
            dynamic_controller=True,
            turn_start_seq=turn_start_seq,
            worker_executor=lambda _r, _p, _i: ('继续沿用主控', 'coord-w-intra-cold-cache'),
            stop_event=Event(),
        )
        self.assertTrue(res_idle['reply_meta'].get('session_rotated'))
        self.assertEqual(res_idle['reply_meta'].get('rotation_reason'), 'coordinator_idle_cache_expired')
        self.board.sessions['coord-w-intra-cold-cache']['last_activity_at'] = time.time()

        self.board.sessions['coord-w-intra-cold-cache']['context_tokens'] = 400_000
        captured_turn_specs = []
        orig_builder = teams.build_worker_prompt_with_delta

        def spy_builder(*args, **kwargs):
            captured_turn_specs.append(kwargs.get('turn_spec'))
            return orig_builder(*args, **kwargs)

        with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=spy_builder):
            res = team_orchestrator._execute_role_attempt(
                self.board, root_sid, cfg, coord_role, '子角色返回，请继续汇总',
                allow_delegation=True,
                dynamic_controller=True,
                turn_start_seq=turn_start_seq,
                worker_executor=lambda _r, _p, _i: ('继续推进下一步', 'coord-fresh-1'),
                stop_event=Event(),
            )

        self.assertEqual(res['worker_sid'], 'coord-fresh-1')
        self.assertTrue(res['reply_meta'].get('session_rotated'))
        self.assertEqual(res['reply_meta'].get('rotation_reason'), 'coordinator_intra_turn_high_context')
        self.assertEqual(captured_turn_specs, ['1. 必须保持向后兼容\n2. 只改核心模块'])
        latest_coord = [e for e in teams.list_ledger_entries(root_sid) if e['entry_kind'] == 'role_reply'][-1]
        self.assertTrue(latest_coord['meta'].get('session_rotated'))
        self.assertEqual(latest_coord['meta'].get('rotation_reason'), 'coordinator_intra_turn_high_context')

    def test_intra_turn_hard_ceiling_rotates_but_cold_miss_preserves_rebuilt_cache(self):
        # 1. Hard context (>= 78% of 512k = 399,360) even when warm (idle_age = 30s)
        root_hard = 'intra-hard-ctx'
        cfg, coord_role = self._setup_coord(
            root_hard,
            cursor_seq=10,
            ctx_tokens=400_000,
            idle_age=30.0,
        )
        res_hard = team_orchestrator._execute_role_attempt(
            self.board, root_hard, cfg, coord_role, '继续',
            allow_delegation=True, dynamic_controller=True, turn_start_seq=10,
            worker_executor=lambda _r, _p, _i: ('ok', 'coord-fresh-hard'),
            stop_event=Event(),
        )
        self.assertEqual(res_hard['reply_meta'].get('rotation_reason'), 'coordinator_intra_turn_high_context')

        # 2. Empirical cold miss from ledger turn_metrics when ctx_tokens=0 and cache_read > 0 (< 25%)
        root_miss = 'intra-cold-miss'
        cfg2, coord_role2 = self._setup_coord(
            root_miss,
            worker_sid='coord-miss-w',
            cursor_seq=2,
            ctx_tokens=0,
            idle_age=10.0,
        )
        turn_seq = teams.append_ledger_entry(root_miss, 'user', '大任务')
        reply_seq = teams.append_ledger_entry(
            root_miss, 'role_reply', '先派发', role_id='3-1',
            meta={
                'is_coordinator': True,
                'turn_metrics': {
                    'input_tokens': 230_000,
                    'cache_write_tokens': 10_000,
                    'cache_read_tokens': 20_000,  # 240k >= 45% of 512k; 20k / 260k = 7.7% < 25%
                },
            },
        )
        teams.advance_worker_cursor(root_miss, '3-1', reply_seq)

        res_miss = team_orchestrator._execute_role_attempt(
            self.board, root_miss, cfg2, coord_role2, '汇总',
            allow_delegation=True, dynamic_controller=True, turn_start_seq=turn_seq,
            worker_executor=lambda _r, _p, _i: ('ok', 'coord-fresh-miss'),
            stop_event=Event(),
        )
        # A cold first call has already rebuilt the cache: do not discard it mid-batch.
        self.assertFalse(res_miss['reply_meta'].get('session_rotated'))
        self.assertIsNone(res_miss['reply_meta'].get('rotation_reason'))

    def test_million_window_natural_boundary_caps_and_effort_after_rotation(self):
        for task, new_turn, context, settled, reason, expected_effort in (
            ('post_deploy_report', False, 200_000, False, None, 'xhigh'),
            ('post_deploy_report', False, 199_999, False, None, 'xhigh'),
            ('', True, 300_000, True, 'coordinator_settled_boundary_working_set', 'xhigh'),
            ('', True, 220_000, False, 'coordinator_new_turn_high_context', 'xhigh'),
            ('', True, 219_999, False, None, 'xhigh'),
            ('', False, 259_999, False, None, 'xhigh'),
            ('', False, 260_000, False, 'coordinator_intra_turn_high_context', 'xhigh'),
        ):
            with self.subTest(task=task, new_turn=new_turn, context=context, settled=settled):
                sid = 'working-set-' + str(context) + task + str(new_turn)
                cfg, role = self._setup_coord(sid, cursor_seq=0, ctx_tokens=context,
                    last_turn_usage={'input_tokens': 250_000, 'cache_read_tokens': 500_000})
                role = dict(role, host='codex', model='aiden_gw/gemini-4-neon', effort='xhigh')
                self.board.sessions['coord-worker-1'].update(provider='codex', context_window=1_000_000)
                teams.bind_worker_session(sid, '3-1', 'coord-worker-1', 'codex', 'coord-worker-1',
                                          app_model=role['model'])
                old = teams.append_ledger_entry(sid, 'user', '旧批次')
                teams.advance_worker_cursor(sid, '3-1', old)
                if settled:
                    teams.append_ledger_entry(sid, 'system_trigger', '发布终态回执 settled')
                turn = teams.append_ledger_entry(sid, 'user', '继续') if new_turn else old
                teams.update_team_state(sid, turn_read_only=bool(task), active_internal_worktree_task=task)
                efforts = []
                def worker(r, *_):
                    efforts.append(r['effort'])
                    return 'ok', 'coord-after-boundary'
                result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '继续',
                    allow_delegation=True, dynamic_controller=True, turn_start_seq=turn,
                    worker_executor=worker, stop_event=Event())
                self.assertEqual(result['reply_meta'].get('rotation_reason'), reason)
                self.assertEqual(efforts, [expected_effort])
                self.assertEqual(result['reply_meta']['effective_effort'], expected_effort)

    def test_settled_boundary_requires_unread_system_receipt(self):
        sid = 'settled-receipt'
        self._setup_coord(sid)
        old = teams.append_ledger_entry(sid, 'system_trigger', 'settled')
        teams.append_ledger_entry(sid, 'role_reply', '发布终态回执 settled', role_id='3-1')
        self.assertFalse(team_orchestrator._has_settled_deploy_boundary_since(sid, old, {}))
        teams.append_ledger_entry(sid, 'system_trigger', 'done', meta={'worktree_deploy_settled': True})
        self.assertTrue(team_orchestrator._has_settled_deploy_boundary_since(sid, old, {}))
        self.assertFalse(team_orchestrator._has_settled_deploy_boundary_since(
            sid, 999, {'active_internal_worktree_task': 'post_deploy_report'}))

    def test_deploy_callbacks_keep_cache_until_real_new_user_turn_without_losing_boundary(self):
        for context in (150_000, 200_000, 250_000):
            for read_only in (False, True):
                with self.subTest(context=context, read_only=read_only):
                    sid = f'callback-boundary-{context}-{read_only}'
                    cfg, role = self._setup_coord(sid, cursor_seq=0, ctx_tokens=context)
                    role = dict(role, host='codex', model='aiden_gw/gpt-6.1-sol', effort='high')
                    wsid = 'coord-worker-1'
                    self.board.sessions[wsid].update(provider='codex', context_window=1_000_000,
                        last_effective_effort='high')
                    teams.bind_worker_session(sid, role['id'], wsid, 'codex', wsid, app_model=role['model'])
                    old = teams.append_ledger_entry(sid, 'user', '实施')
                    teams.advance_worker_cursor(sid, role['id'], old)
                    settled = teams.append_ledger_entry(sid, 'system_trigger', '部署完成 settled')
                    teams.update_team_state(sid, turn_read_only=read_only,
                        active_internal_worktree_task='post_deploy_report', turn_internal_input=True,
                        last_turn_trigger_kind='worktree_deploy_settled')
                    result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '继续验收',
                        dynamic_controller=True, turn_start_seq=settled,
                        worker_executor=lambda *_: ('验收完成', wsid), stop_event=Event())
                    self.assertFalse(result['reply_meta'].get('session_rotated'))
                    self.assertGreater(teams.get_team_session(sid)['workers'][role['id']]['cursor_seq'], settled)
                    # Restart: no memory floor remains; recover it from the real role receipt.
                    self.board.sessions[wsid].pop('worker_session_start_seq')
                    turn = teams.append_ledger_entry(sid, 'user', '开始新的任务')
                    teams.update_team_state(sid, turn_read_only=False, active_internal_worktree_task=None,
                        turn_internal_input=False, last_turn_trigger_kind='human')
                    result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '新任务',
                        dynamic_controller=True, turn_start_seq=turn,
                        worker_executor=lambda *_: ('开始新批次', 'fresh-' + sid), stop_event=Event())
                    self.assertEqual(result['reply_meta'].get('rotation_reason'),
                        'coordinator_settled_boundary_working_set')
                    fresh = result['worker_sid']
                    self.board.sessions[fresh].update(context_tokens=210_000, context_window=1_000_000)
                    self.board.sessions[fresh].pop('worker_session_start_seq')
                    turn = teams.append_ledger_entry(sid, 'user', '继续当前新批次')
                    result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '继续',
                        dynamic_controller=True, turn_start_seq=turn,
                        worker_executor=lambda *_: ('继续完成', fresh), stop_event=Event())
                    self.assertFalse(result['reply_meta'].get('session_rotated'))

    def test_internal_system_turn_is_not_new_user_boundary(self):
        sid = 'internal-boundary'
        cfg, role = self._setup_coord(sid, cursor_seq=0, ctx_tokens=250_000)
        self.board.sessions['coord-worker-1'].update(context_window=1_000_000)
        teams.append_ledger_entry(sid, 'system_trigger', 'settled')
        turn = teams.append_ledger_entry(sid, 'system_trigger', '继续验收')
        teams.update_team_state(sid, last_turn_trigger_kind='worktree_deploy_settled')
        result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '验收',
            dynamic_controller=True, turn_start_seq=turn,
            worker_executor=lambda *_: ('完成', 'coord-worker-1'), stop_event=Event())
        self.assertFalse(result['reply_meta'].get('session_rotated'))

    def test_report_reply_alone_closes_batch_without_system_trigger_and_survives_restart(self):
        sid = 'report-only-boundary'
        cfg, role = self._setup_coord(sid, cursor_seq=0, ctx_tokens=250_000)
        role = dict(role, host='codex', model='aiden_gw/gpt-6.1-sol', effort='high')
        wsid = 'coord-worker-1'
        self.board.sessions[wsid].update(provider='codex', context_window=1_000_000,
            last_effective_effort='high')
        teams.bind_worker_session(sid, role['id'], wsid, 'codex', wsid, app_model=role['model'])
        old = teams.append_ledger_entry(sid, 'user', '完成部署')
        teams.advance_worker_cursor(sid, role['id'], old)
        teams.update_team_state(sid, turn_read_only=True, turn_internal_input=True,
            active_internal_worktree_task='post_deploy_report')
        report = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '汇报',
            dynamic_controller=True, turn_start_seq=old, root_req_id='report-only-callback',
            worker_executor=lambda *_: ('发布完成', wsid), stop_event=Event())
        self.assertFalse(report['reply_meta'].get('session_rotated'))
        self.assertTrue(report['reply_meta']['post_deploy_report'])
        state = teams.get_team_session(sid)['state']
        self.assertEqual(state['last_settled_deploy_seq'], report['seq'])
        entries = teams.list_ledger_entries(sid)
        self.assertEqual([e['entry_kind'] for e in entries], ['user', 'role_reply'])
        # Ledger-only recovery also works when an older restart lost the state watermark.
        worker = teams.get_team_session(sid)['workers'][role['id']]
        self.assertTrue(team_orchestrator._has_settled_deploy_boundary_since(
            sid, report['seq'], {}, worker=worker))
        teams.update_team_state(sid, last_settled_deploy_seq=0, turn_read_only=False,
            turn_internal_input=False, active_internal_worktree_task=None, last_turn_trigger_kind='human')
        self.board.sessions[wsid].pop('worker_session_start_seq')
        turn = teams.append_ledger_entry(sid, 'user', '下一批任务')
        fresh = 'report-only-fresh'
        result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '新任务',
            dynamic_controller=True, turn_start_seq=turn,
            worker_executor=lambda *_: ('开始新任务', fresh), stop_event=Event())
        self.assertEqual(result['reply_meta'].get('rotation_reason'), 'coordinator_settled_boundary_working_set')
        self.board.sessions[fresh].update(context_tokens=210_000, context_window=1_000_000)
        turn = teams.append_ledger_entry(sid, 'user', '继续新批次')
        result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '继续',
            dynamic_controller=True, turn_start_seq=turn,
            worker_executor=lambda *_: ('继续完成', fresh), stop_event=Event())
        self.assertFalse(result['reply_meta'].get('session_rotated'))

    def test_settled_boundary_uses_worker_floor_and_state_watermark_not_cursor(self):
        sid = 'worker-floor'
        self._setup_coord(sid)
        seq = teams.append_ledger_entry(sid, 'system_trigger', 'settled')
        worker = {'worker_session_id': 'warm', 'worker_session_start_seq': seq - 1}
        self.assertTrue(team_orchestrator._has_settled_deploy_boundary_since(sid, seq + 10, {}, worker=worker))
        self.assertTrue(team_orchestrator._has_settled_deploy_boundary_since(
            sid, seq + 10, {'last_settled_deploy_seq': seq}, worker=worker))
        worker['worker_session_start_seq'] = seq
        self.assertFalse(team_orchestrator._has_settled_deploy_boundary_since(
            sid, seq + 10, {'last_settled_deploy_seq': seq}, worker=worker))

    def test_restart_registration_timestamp_does_not_replace_worker_birth(self):
        sid = 'restart-worker-birth'
        self._setup_coord(sid, cursor_seq=0)
        seq = teams.append_ledger_entry(sid, 'system_trigger', 'settled')
        teams.advance_worker_cursor(sid, '3-1', seq)
        worker = teams.get_team_session(sid)['workers']['3-1']
        self.assertNotIn('created_at', worker)
        self.assertTrue(team_orchestrator._has_settled_deploy_boundary_since(
            sid, seq, {}, worker=worker, wsession={'created_at': time.time()}))

    def test_first_call_metrics_override_masked_totals_and_fall_back_for_legacy(self):
        for first, window, expected in (
            ({'first_call_input_tokens': 250_000, 'first_call_cache_read_tokens': 0}, 1_000_000, True),
            ({'first_call_input_tokens': 90_000, 'first_call_cache_read_tokens': 0}, 200_000, True),
            ({'first_call_input_tokens': 149_999, 'first_call_cache_read_tokens': 0}, 1_000_000, False),
            ({'first_call_input_tokens': 0, 'first_call_cache_read_tokens': 250_000}, 1_000_000, False),
            ({'first_call_input_tokens': 0, 'first_call_cache_read_tokens': 0}, 1_000_000, False),
            ({'first_call_cache_write_tokens': 250_000}, 1_000_000, True),
            ({'first_call_input_tokens': -1, 'first_call_cache_read_tokens': '0'}, 1_000_000, False),
            ({'first_call_input_tokens': True}, 1_000_000, False),
            ({}, 1_000_000, False),
        ):
            with self.subTest(first=first, window=window):
                usage = dict(input_tokens=250_000, cache_read_tokens=500_000, **first)
                _, cold = team_orchestrator._coordinator_last_step_cold_miss(
                    {'last_turn_usage': usage}, 'unused', '3-1', 0, context_window=window)
                self.assertEqual(cold, expected)
        sid = 'first-call-ledger'
        self._setup_coord(sid)
        teams.append_ledger_entry(sid, 'role_reply', 'done', role_id='3-1', meta={
            'is_coordinator': True, 'turn_metrics': dict(input_tokens=250_000, cache_read_tokens=500_000,
                first_call_input_tokens=250_000, first_call_cache_read_tokens=0)})
        fallback, cold = team_orchestrator._coordinator_last_step_cold_miss({}, sid, '3-1', 0,
                                                                        context_window=1_000_000)
        self.assertEqual((fallback, cold), (250_000, True))

    def test_rebuilt_first_call_cache_is_kept_intra_turn_but_rotated_at_next_turn(self):
        for new_turn, reason in ((False, None), (True, 'coordinator_new_turn_high_context')):
            sid = 'masked-first-call-' + str(new_turn)
            cfg, role = self._setup_coord(sid, cursor_seq=0, ctx_tokens=250_000, last_turn_usage={
                'input_tokens': 250_000, 'cache_read_tokens': 500_000,
                'first_call_input_tokens': 250_000, 'first_call_cache_read_tokens': 0})
            self.board.sessions['coord-worker-1']['context_window'] = 1_000_000
            old = teams.append_ledger_entry(sid, 'user', '旧批次')
            teams.advance_worker_cursor(sid, '3-1', old)
            turn = teams.append_ledger_entry(sid, 'user', '新批次') if new_turn else old
            result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '继续',
                allow_delegation=True, dynamic_controller=True, turn_start_seq=turn,
                worker_executor=lambda *_: ('ok', 'coord-first-call'), stop_event=Event())
            self.assertEqual(result['reply_meta'].get('rotation_reason'), reason)

    def test_new_turn_empirical_cold_miss_uses_previous_turn_and_preserves_contract(self):
        for ledger_fallback in (False, True):
            with self.subTest(ledger_fallback=ledger_fallback):
                sid = 'new-turn-cold-' + str(ledger_fallback)
                cfg, role = self._setup_coord(sid, cursor_seq=0, ctx_tokens=240_000,
                    last_turn_usage=None if ledger_fallback else {
                        'input_tokens': 240_000, 'cache_read_tokens': 10_000})
                old = teams.append_ledger_entry(sid, 'user', '上一轮')
                reply = teams.append_ledger_entry(sid, 'role_reply', '上一轮结果', role_id='3-1', meta={
                    'is_coordinator': True, 'worker_session_id': 'coord-worker-1',
                    'turn_metrics': {'input_tokens': 240_000, 'cache_read_tokens': 10_000}})
                teams.advance_worker_cursor(sid, '3-1', reply)
                turn = teams.append_ledger_entry(sid, 'user', '新一轮')
                teams.append_ledger_entry(sid, 'spec', '保留本轮契约', role_id='3-1')
                specs = []
                builder = teams.build_worker_prompt_with_delta
                def capture(*args, **kwargs):
                    specs.append(kwargs.get('turn_spec'))
                    return builder(*args, **kwargs)
                with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=capture):
                    result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '继续',
                        allow_delegation=True, dynamic_controller=True, turn_start_seq=turn,
                        worker_executor=lambda *_: ('ok', 'new-turn-fresh'), stop_event=Event())
                self.assertEqual(result['reply_meta']['rotation_reason'], 'coordinator_new_turn_high_context')
                self.assertEqual(specs, ['保留本轮契约'])

    def test_cold_miss_fallback_does_not_reuse_replaced_worker_receipt(self):
        sid = 'cold-stale-worker'
        cfg, role = self._setup_coord(sid, worker_sid='replacement-worker', ctx_tokens=100_000)
        teams.append_ledger_entry(sid, 'role_reply', '旧会话', role_id='3-1', meta={
            'is_coordinator': True, 'worker_session_id': 'retired-worker',
            'turn_metrics': {'input_tokens': 300_000, 'cache_read_tokens': 0}})
        fallback, cold = team_orchestrator._coordinator_last_step_cold_miss(
            self.board.sessions['replacement-worker'], sid, '3-1', 0, context_window=512_000)
        self.assertFalse(cold)
        self.assertEqual(fallback, 0)

    def test_new_turn_long_idle_rotates_before_request(self):
        sid = 'new-turn-long-idle'
        cfg, role = self._setup_coord(sid, cursor_seq=0, ctx_tokens=240_000, idle_age=7200,
            last_turn_usage={'input_tokens': 5_000, 'cache_read_tokens': 235_000})
        old = teams.append_ledger_entry(sid, 'user', '上一轮')
        teams.advance_worker_cursor(sid, '3-1', old)
        turn = teams.append_ledger_entry(sid, 'user', '新一轮')
        result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '继续',
            allow_delegation=True, dynamic_controller=True, turn_start_seq=turn,
            worker_executor=lambda *_: ('ok', 'coord-worker-1'), stop_event=Event())
        self.assertEqual(result['reply_meta'].get('rotation_reason'), 'coordinator_idle_cache_expired')

    def test_intra_turn_no_rotation_when_small_context_or_warm_cache_and_fallback_guard(self):
        # 1. Small context + warm cache hit -> NO rotation, and turn_spec NOT re-injected
        root_warm = 'intra-warm-ok'
        cfg, coord_role = self._setup_coord(
            root_warm,
            cursor_seq=0,
            ctx_tokens=120_000,
            idle_age=120.0,
            last_turn_usage={'input_tokens': 5_000, 'cache_write_tokens': 0, 'cache_read_tokens': 115_000},
        )
        warm_turn_seq = teams.append_ledger_entry(root_warm, 'user', '普通需求')
        warm_spec_seq = teams.append_ledger_entry(
            root_warm, 'spec', '契约内容', role_id='3-1',
        )
        teams.advance_worker_cursor(root_warm, '3-1', warm_spec_seq)
        seen_specs = []
        orig_builder = teams.build_worker_prompt_with_delta

        def spy_builder(*args, **kwargs):
            seen_specs.append(kwargs.get('turn_spec'))
            return orig_builder(*args, **kwargs)

        with patch.object(teams, 'build_worker_prompt_with_delta', side_effect=spy_builder):
            res_warm = team_orchestrator._execute_role_attempt(
                self.board, root_warm, cfg, coord_role, '继续',
                allow_delegation=True, dynamic_controller=True, turn_start_seq=warm_turn_seq,
                worker_executor=lambda _r, _p, _i: ('ok', 'coord-worker-1'),
                stop_event=Event(),
            )
        self.assertFalse(res_warm['reply_meta'].get('session_rotated'))
        self.assertIsNone(res_warm['reply_meta'].get('rotation_reason'))
        self.assertEqual(seen_specs, [None])

        # 2. Helper fallback_ctx_tokens uses uncached (not summed cache_read_tokens) when ctx_tokens == 0
        fallback_nonzero_cr, suffered_cr = team_orchestrator._coordinator_last_step_cold_miss(
            {
                'context_tokens': 0,
                'last_turn_usage': {'input_tokens': 10_000, 'cache_write_tokens': 5_000, 'cache_read_tokens': 500_000},
            },
            root_warm, '3-1', 10,
        )
        self.assertEqual(fallback_nonzero_cr, 15_000)
        self.assertFalse(suffered_cr)

        # 2b. Real a25a10a5 pattern: cold 1st call (240K) + warm tool calls (688K cr) when ctx_tokens == 0
        fallback_cold_first, _ = team_orchestrator._coordinator_last_step_cold_miss(
            {
                'context_tokens': 0,
                'last_turn_usage': {'input_tokens': 240_000, 'cache_write_tokens': 0, 'cache_read_tokens': 688_000},
            },
            root_warm, '3-1', 10,
        )
        self.assertEqual(fallback_cold_first, 240_000)

        # 3. Helper fallback_ctx_tokens uses input+cache_write when ctx_tokens == 0 and cache_read == 0
        fallback_zero_cr, suffered_zero_cr = team_orchestrator._coordinator_last_step_cold_miss(
            {
                'context_tokens': 0,
                'last_turn_usage': {'input_tokens': 150_000, 'cache_write_tokens': 40_000, 'cache_read_tokens': 0},
            },
            root_warm, '3-1', 10,
        )
        self.assertEqual(fallback_zero_cr, 190_000)
        self.assertTrue(suffered_zero_cr)


class AntigravityCapabilityRoutingTests(_IsolatedHealthTestCase):
    def _route(self, *, root=False, direct=True, sidecar=True, capability=False,
               owns=True, cli=False, runtime=False, second_failure=False):
        sid = 'agy-capability-root'
        cfg = teams.validate_team_config(teams.daily_dev_preset())
        role = dict(next(r for r in cfg['roles'] if r['id'] == 'coder'),
                    host='antigravity', harness='app', model='gemini-4-neon-high',
                    effort='high', session_policy='persistent', level_model_override=True)
        teams.enable_team_session(sid, cfg, virtual_root=True)
        wsid = sid if root else sid + '-warm'
        self.board.sessions[sid] = dict(session_id=sid, provider='antigravity', cwd=str(self.workspace))
        self.board.sessions[wsid] = dict(session_id=wsid, provider='antigravity', endpoint='antigravity_app',
                                       native_session_id='native', cwd=str(self.workspace), last_effective_effort='medium')
        original_model = 'gemini-4-neon-medium'
        teams.append_ledger_entry(sid, 'spec', '完整施工契约：修复能力分流', role_id='lead')
        teams.append_ledger_entry(sid, 'handoff', '共享账本事实：旧桌面不能续写切模型', role_id='lead')
        teams.bind_worker_session(sid, role['id'], wsid, 'antigravity', 'native', app_model=original_model)
        queue = team_orchestrator.antigravity_sidecar(self.board)
        queue.poll(worker_id='worker', supports_send_model=True, wait_seconds=0)
        launches = []
        prompts = []
        actual = []
        def launch(_board, _sid, _role, _cwd, prompt, _clean, _images, existing, **kw):
            launches.append((existing, kw))
            prompts.append(prompt)
            target = existing['worker_session_id'] if existing else sid + '-fresh'
            actual.append(target)
            return target, 0, 'cli' if kw.get('harness_override') == 'cli' else 'app'
        failures = [team_orchestrator._AntigravitySendModelUnsupportedError('unsupported')]
        failures.append(team_orchestrator._AntigravitySendModelUnsupportedError('unsupported again') if second_failure else '完成')
        with patch.object(team_orchestrator, '_probe_local_control_plane_ready', return_value=True), \
             patch.object(team_orchestrator, '_ensure_existing_worker_registered', side_effect=lambda *a: a[-1]), \
             patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(bool(direct or sidecar), 'ready',
                          {'direct': direct, 'sidecar': sidecar, 'sidecar_send_model': capability})), \
             patch.object(team_orchestrator, 'sidecar_owns_conversation_hub', return_value=owns), \
             patch.object(team_orchestrator.antigravity_launch, 'resolve_agy', return_value='/stub/agy' if cli else None), \
             patch.object(team_orchestrator, '_launch_or_resume_antigravity_worker', side_effect=launch), \
             patch.object(team_orchestrator, '_await_worker_reply', side_effect=failures if runtime else None,
                          return_value='完成'), \
             patch.object(team_orchestrator, '_notify_role_delegation'), \
             patch.object(team_orchestrator, 'persist_observed'), \
             patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': []}), \
             patch.object(teams, 'build_worker_prompt_with_delta', wraps=teams.build_worker_prompt_with_delta) as builder:
            if second_failure:
                with self.assertRaises(team_orchestrator._AntigravitySendModelUnsupportedError):
                    team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '核验',
                        effort_override='high', session_mode='continue', stop_event=Event(), allow_cli_fallback=cli)
                result = None
            else:
                result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '核验',
                    effort_override='high', session_mode='continue', stop_event=Event(), allow_cli_fallback=cli)
            build_calls = list(builder.call_args_list)
        return result, launches, queue, build_calls, teams.get_team_session(sid)['workers'][role['id']]

    def test_old_sidecar_and_foreign_hub_rotate_subroles(self):
        for direct, capability, owns in ((True, False, True), (False, False, True), (True, True, False)):
            with self.subTest(direct=direct, capability=capability, owns=owns):
                result, launches, _, _, _ = self._route(direct=direct, capability=capability, owns=owns)
                self.assertIsNone(launches[0][0])
                self.assertFalse(launches[0][1]['override_app_model'])
                self.assertEqual(result['reply_meta']['rotation_reason'], 'app_model_switch')

    def test_rotation_new_conversation_always_passes_native_target_model(self):
        from unittest.mock import Mock
        native = 'aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb'
        role = dict(next(r for r in teams.daily_dev_preset()['roles'] if r['id'] == 'coder'),
                    host='antigravity', harness='app', model='gemini-4-neon-high', effort='high')
        for direct in (True, False):
            queue = team_orchestrator.antigravity_sidecar(self.board)
            queue.poll(worker_id='old', wait_seconds=0)
            response = {'ok': True, 'conversation_id': native}
            with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, 'ready',
                              {'direct': direct, 'sidecar': True, 'sidecar_send_model': False})), \
                 patch.object(team_orchestrator.antigravity_launch, 'resolve_agy', return_value=None), \
                 patch.object(team_orchestrator, 'run_direct_agentapi_job', return_value=response) as run, \
                 patch.object(queue, 'wait_result', return_value=(True, response, True)), \
                 patch.object(team_orchestrator, '_bind_antigravity_app_launch', return_value=native), \
                 patch.object(team_orchestrator, '_notify_role_delegation'):
                result = team_orchestrator._launch_or_resume_antigravity_worker(
                    self.board, 'rotation-root', role, str(self.workspace), '完整任务上下文', '核验', [], None,
                    override_app_model=False)
                self.assertEqual(result[2], 'app')
                if direct:
                    job = run.call_args.args[0]
                else:
                    job = list(queue.jobs.values())[-1]
                self.assertEqual(job['kind'], 'new_conversation')
                self.assertEqual(job['model'], role['model'])

    def test_root_preserves_model_or_uses_cli(self):
        for cli in (False, True):
            with self.subTest(cli=cli):
                result, launches, _, _, worker = self._route(root=True, cli=cli)
                self.assertIsNotNone(launches[0][0])
                if cli:
                    self.assertEqual(result['reply_meta']['actual_harness'], 'cli')
                else:
                    self.assertFalse(launches[0][1]['override_app_model'])
                    self.assertEqual(result['reply_meta']['app_model_switch_skipped_reason'], 'send_model_unsupported')
                    self.assertEqual(result['reply_meta']['model'], 'gemini-4-neon-medium')
                self.assertEqual(worker['app_model'], 'gemini-4-neon-medium')

    def test_runtime_recovery_is_once_and_latches_capability(self):
        for root in (False, True):
            with self.subTest(root=root):
                result, launches, queue, builds, worker = self._route(root=root, capability=True, runtime=True)
                self.assertEqual(len(launches), 2)
                self.assertTrue(launches[0][1]['override_app_model'])
                self.assertFalse(launches[1][1]['override_app_model'])
                self.assertFalse(queue.supports_send_model())
                if root:
                    self.assertEqual(launches[0][0], launches[1][0])
                    self.assertEqual(result['reply_meta']['app_model_switch_skipped_reason'], 'send_model_unsupported')
                    self.assertEqual(worker['app_model'], 'gemini-4-neon-medium')
                else:
                    self.assertIsNone(launches[1][0])
                    self.assertEqual(builds[-1].kwargs['cursor_seq'], 0)
                    self.assertEqual(builds[-1].kwargs['turn_spec'], '完整施工契约：修复能力分流')
                    self.assertEqual(result['reply_meta']['rotation_reason'], 'app_model_switch')
        _, launches, _, _, _ = self._route(capability=True, runtime=True, second_failure=True)
        self.assertEqual(len(launches), 2)

    def test_structured_failed_followup_raises_dedicated_exception(self):
        self.board.sessions['failed-worker'] = {'provider': 'antigravity'}
        self.board.followups['failed-worker'] = {'status': 'failed',
            'error_code': 'antigravity_send_model_unsupported', 'error': 'unsupported'}
        with patch.object(team_orchestrator.time, 'sleep'), \
             patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False):
            with self.assertRaises(team_orchestrator._AntigravitySendModelUnsupportedError):
                team_orchestrator._await_worker_completion(self.board, 'failed-worker', Event())

    def test_health_and_checkpoint_use_explicit_capability_only(self):
        queue = team_orchestrator.antigravity_sidecar(self.board)
        queue.poll(wait_seconds=0)
        with patch.object(team_orchestrator, 'direct_bridge_available', return_value=True):
            ready, _, detail = team_orchestrator.check_native_harness_ready(self.board, 'antigravity')
        self.assertTrue(ready)
        self.assertFalse(detail['sidecar_send_model'])
        cp = {'requires_sidecar': True, 'blocked_host': 'antigravity', 'blocked_role_id': 'r'}
        for worker_sid, missing in (('child', False), ('root', True)):
            with patch.object(teams, 'get_team_session', return_value={'workers': {'r': {'worker_session_id': worker_sid}}}):
                self.assertEqual(team_orchestrator.checkpoint_sidecar_missing('root', cp,
                    {'sidecar': True, 'sidecar_send_model': False}), missing)
                self.assertFalse(team_orchestrator.checkpoint_sidecar_missing('root', cp,
                    {'sidecar': True, 'sidecar_send_model': True}))


class WarmSessionEffortTests(_IsolatedHealthTestCase):
    def test_antigravity_app_main_flow_preserves_downgrade_before_model_switch_and_cli_checks(self):
        for direct, previous, target, expected, rotated, switch in (
            (True, 'high', 'medium', 'high', False, False),
            (False, 'high', 'medium', 'high', False, False),
            (True, 'medium', 'high', 'high', True, False),
            (False, 'medium', 'high', 'high', False, True),
        ):
            with self.subTest(direct=direct, previous=previous, target=target):
                sid = f'agy-main-flow-{direct}-{previous}-{target}'
                cfg = teams.validate_team_config(teams.daily_dev_preset())
                role = dict(next(r for r in cfg['roles'] if r['id'] == 'coder'),
                    host='antigravity', harness='app', model=f'gemini-4-neon-{target}',
                    effort=target, session_policy='persistent', level_model_override=True)
                teams.enable_team_session(sid, cfg, virtual_root=True)
                wsid = sid + '-warm'
                self.board.sessions[sid] = dict(session_id=sid, provider='codex', cwd=str(self.workspace))
                self.board.sessions[wsid] = dict(session_id=wsid, provider='antigravity', endpoint='app',
                    cwd=str(self.workspace), last_effective_effort=previous)
                app_model = f'gemini-4-neon-{previous}'
                teams.bind_worker_session(sid, role['id'], wsid, 'antigravity', wsid, app_model=app_model)
                observed = []
                def launch(_board, _sid, actual, _cwd, _prompt, _clean, _images, existing, **kwargs):
                    observed.append((actual, existing, kwargs))
                    self.assertEqual(actual['effort'], expected)
                    self.assertEqual(kwargs['override_app_model'], switch)
                    self.assertIsNone(kwargs['harness_override'])
                    if rotated:
                        self.assertIsNone(existing)
                        return sid + '-fresh', 0, 'app'
                    self.assertEqual(existing['worker_session_id'], wsid)
                    if target == 'medium':
                        self.assertEqual(actual['model'], app_model)
                        self.assertNotIn('level_model_override', actual)
                    return wsid, 0, 'app'
                # No native host is launched: verify the real pre-launch execution boundary.
                with patch.object(team_orchestrator, '_ensure_existing_worker_registered',
                                  side_effect=lambda *a: a[-1]), \
                     patch.object(team_orchestrator, 'check_native_harness_ready',
                                  return_value=(True, '', {'direct': direct, 'sidecar': not direct, 'sidecar_send_model': not direct})), \
                     patch.object(team_orchestrator.antigravity_launch, 'resolve_agy', return_value='/stub/agy') as cli, \
                     patch.object(team_orchestrator, '_launch_or_resume_antigravity_worker', side_effect=launch), \
                     patch.object(team_orchestrator, '_await_worker_reply', return_value='完成'), \
                     patch.object(team_orchestrator, '_notify_role_delegation'), \
                     patch.object(team_orchestrator, 'persist_observed'), \
                     patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': []}):
                    result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '复审',
                        effort_override=target, session_mode='continue', stop_event=Event())
                cli.assert_not_called()
                self.assertEqual(len(observed), 1)
                self.assertEqual(bool(result['reply_meta'].get('session_rotated')), rotated)
                self.assertEqual(result['reply_meta']['actual_harness'], 'app')
                self.assertEqual(result['reply_meta']['effective_effort'], expected)
                self.assertEqual(role['model'], f'gemini-4-neon-{target}')
                if target == 'medium':
                    self.assertEqual(result['reply_meta']['warm_cache_effort_preserved_from'], target)
                else:
                    self.assertNotIn('warm_cache_effort_preserved_from', result['reply_meta'])

    def test_all_roles_preserve_only_downgrades_and_never_mutate_configuration(self):
        for role_id, model, previous, target, expected in (
            ('2-2', 'aiden_gw/gemini-4-neon', 'high', 'medium', 'high'),
            ('2-2', 'aiden_gw/gemini-4-neon', 'high', 'low', 'high'),
            ('1-2', 'aiden_gw/gpt-6.1-sol', 'medium', 'low', 'medium'),
            ('2-1', 'aiden_gw/gpt-6.1-sol', 'high', 'medium', 'high'),
            ('3-1', 'aiden_gw/gpt-6.1-sol', 'xhigh', 'medium', 'xhigh'),
            ('2-1', 'aiden_gw/gpt-6.1-sol', 'low', 'medium', 'medium'),
            ('2-2', 'aiden_gw/gemini-4-neon', 'medium', 'high', 'high'),
            ('1-2', 'gpt-6.1-terra', 'high', 'low', 'low'),
            ('1-2', 'aiden_gw/gpt-6.1-sol', 'medium', 'medium', 'medium'),
        ):
            with self.subTest(role_id=role_id, previous=previous, target=target, model=model):
                role = dict(id=role_id, host='codex', model=model, effort=target, ops_effort_optimized=target)
                self.board.sessions['warm'] = dict(last_effective_effort=previous)
                with patch.object(teams, 'list_ledger_entries') as lookup:
                    actual, options, preserved = team_orchestrator._preserve_warm_session_effort(
                        self.board, 'root', role, (model, target), {'worker_session_id': 'warm'},
                        reusing_warm_session=True)
                lookup.assert_not_called()
                self.assertEqual(actual['effort'], expected)
                self.assertEqual(options, (model, expected))
                self.assertEqual(preserved, target if expected != target else None)
                if preserved:
                    self.assertNotIn('ops_effort_optimized', actual)
                self.assertEqual(role, dict(id=role_id, host='codex', model=model,
                    effort=target, ops_effort_optimized=target))

    def test_new_rotated_sessions_unknown_efforts_and_worker_memory(self):
        role = dict(id='2-1', host='codex', model='aiden_gw/gpt-6.1-sol', effort='medium')
        worker = dict(worker_session_id='warm', last_effective_effort='high')
        with patch.object(teams, 'list_ledger_entries') as lookup:
            for existing, warm in ((worker, False), (None, False)):
                actual, options, preserved = team_orchestrator._preserve_warm_session_effort(
                    self.board, 'root', role, None, existing, reusing_warm_session=warm)
                self.assertEqual((actual, options, preserved), (role, None, None))
            actual, _, preserved = team_orchestrator._preserve_warm_session_effort(
                self.board, 'root', role, None, worker, reusing_warm_session=True)
            self.assertEqual((actual['effort'], preserved), ('high', 'medium'))
            invalid = dict(role, effort='invalid')
            self.assertEqual(team_orchestrator._preserve_warm_session_effort(
                self.board, 'root', invalid, None, worker, reusing_warm_session=True), (invalid, None, None))
        lookup.assert_not_called()

    def test_restart_fallback_uses_latest_reply_from_this_role_and_worker(self):
        sid = 'effort-restart'
        teams.enable_team_session(sid, teams.daily_dev_preset())
        role = dict(id='2-2', host='codex', model='aiden_gw/gemini-4-neon', effort='low')
        entries = (
            ('2-2', {'worker_session_id': 'old', 'effective_effort': 'max'}),
            ('2-2', {'worker_session_id': 'warm', 'effective_effort': 'high'}),
            ('2-2', {'worker_session_id': 'warm', 'effective_effort': 'medium'}),
            ('1-2', {'worker_session_id': 'warm', 'effective_effort': 'max'}),
            ('2-2', {'worker_session_id': 'other', 'effective_effort': 'max'}),
        )
        for rid, meta in entries:
            teams.append_ledger_entry(sid, 'role_reply', '完成', role_id=rid, meta=meta)
        actual, options, preserved = team_orchestrator._preserve_warm_session_effort(
            self.board, sid, role, (role['model'], 'low'), {'worker_session_id': 'warm'},
            reusing_warm_session=True)
        self.assertEqual((actual['effort'], options[1], preserved), ('medium', 'medium', 'low'))

    def test_legacy_reply_fallback_respects_worker_creation_floor(self):
        sid = 'effort-legacy'
        teams.enable_team_session(sid, teams.daily_dev_preset())
        role = dict(id='2-1', host='codex', model='aiden_gw/gpt-6.1-sol', effort='low')
        old = teams.append_ledger_entry(sid, 'role_reply', '旧会话', role_id='2-1', meta={'effort': 'max'})
        worker = dict(worker_session_id='warm', created_at=time.time())
        actual, _, preserved = team_orchestrator._preserve_warm_session_effort(
            self.board, sid, role, None, worker, reusing_warm_session=True)
        self.assertEqual((actual['effort'], preserved), ('low', None))
        teams.append_ledger_entry(sid, 'role_reply', '新会话', role_id='2-1', meta={'effort': 'high'})
        actual, _, preserved = team_orchestrator._preserve_warm_session_effort(
            self.board, sid, role, None, worker, reusing_warm_session=True)
        self.assertEqual((actual['effort'], preserved), ('high', 'low'))

    def test_claude_and_antigravity_share_guard_but_upgrades_remain_allowed(self):
        for host, model in (('claude', 'claude-opus-4'), ('antigravity', 'gemini-4-neon-medium')):
            with self.subTest(host=host):
                role = dict(id='2-2', host=host, model=model, effort='medium')
                self.board.sessions['warm'] = {'last_effective_effort': 'high'}
                actual, options, preserved = team_orchestrator._preserve_warm_session_effort(
                    self.board, 'root', role, (model, 'medium'), {'worker_session_id': 'warm'},
                    reusing_warm_session=True)
                self.assertEqual((actual['effort'], options[1], preserved), ('high', 'high', 'medium'))
                if host == 'antigravity':
                    self.assertEqual((actual['model'], options[0]), ('gemini-4-neon-high', 'gemini-4-neon-high'))
                self.board.sessions['warm']['last_effective_effort'] = 'low'
                actual, _, preserved = team_orchestrator._preserve_warm_session_effort(
                    self.board, 'root', role, None, {'worker_session_id': 'warm'},
                    reusing_warm_session=True)
                self.assertEqual((actual['effort'], preserved), ('medium', None))


class CoordinatorWhitelistEffortTests(_IsolatedHealthTestCase):
    def test_warm_cache_key_preservation_for_both_whitelists(self):
        for model, warm, expected in (
            ('aiden_gw/gemini-4-neon', True, 'xhigh'),
            ('aiden_gw/gemini-4-neon', False, 'medium'),
            ('gpt-6.1-sol', True, 'medium'),
        ):
            for flag in ('is_post_deploy_report', 'all_green_closing'):
                with self.subTest(model=model, warm=warm, flag=flag):
                    role = dict(id='3-1', host='codex', model=model, effort='xhigh')
                    actual, options = team_orchestrator._resolve_coordinator_whitelist_effort(
                        role, (model, 'xhigh'), is_coordinator=True, reusing_warm_session=warm, **{flag: True})
                    self.assertEqual(actual['effort'], expected)
                    self.assertEqual(options, (model, expected))
                    self.assertEqual(role['effort'], 'xhigh')
        for host, model in (('claude', 'claude-opus-4'), ('antigravity', 'gemini-4-neon-high')):
            for flag in ('is_post_deploy_report', 'all_green_closing'):
                role = dict(id='3-1', host=host, model=model, effort='high')
                actual, options = team_orchestrator._resolve_coordinator_whitelist_effort(
                    role, (model, 'high'), is_coordinator=True, reusing_warm_session=True, **{flag: True})
                self.assertEqual(actual, role)
                self.assertEqual(options, (model, 'high'))

    def test_whitelist_runs_after_missing_worker_registration_reset(self):
        cfg = teams.validate_team_config(teams.daily_dev_preset())
        sid = 'missing-worker-whitelist'
        teams.enable_team_session(sid, cfg, virtual_root=True)
        role = dict(next(r for r in cfg['roles'] if r['id'] == 'lead'),
                    host='codex', model='aiden_gw/gemini-4-neon', effort='xhigh', harness='cli')
        self.board.sessions[sid] = dict(session_id=sid, provider='codex', cwd=str(self.workspace))
        teams.bind_worker_session(sid, 'lead', 'missing', 'codex', 'missing', app_model=role['model'])
        teams.update_team_state(sid, turn_read_only=True, active_internal_worktree_task='post_deploy_report')
        # Stop at the whitelist boundary: the live registration path has already rejected reuse.
        resolver = team_orchestrator._resolve_coordinator_whitelist_effort
        captured = []
        def resolve(*args, **kwargs):
            result = resolver(*args, **kwargs)
            captured.append((kwargs['reusing_warm_session'], result[0]['effort']))
            raise RuntimeError('whitelist boundary reached')
        with patch.object(team_orchestrator, '_ensure_existing_worker_registered', return_value=None) as register, \
             patch.object(team_orchestrator, '_read_codex_rollout_last_error', return_value=''), \
             patch.object(team_orchestrator, '_resolve_coordinator_whitelist_effort', side_effect=resolve):
            with self.assertRaisesRegex(RuntimeError, 'whitelist boundary reached'):
                team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '汇报',
                    allow_delegation=True, dynamic_controller=True, stop_event=Event())
        register.assert_called_once()
        self.assertEqual(captured, [(False, 'medium')])

    def test_pure_whitelist_and_explicit_overrides_are_non_mutating(self):
        resolve = team_orchestrator._resolve_coordinator_whitelist_effort
        for effort in ('xhigh', 'max', 'high'):
            role = dict(id='3-1', host='codex', effort=effort)
            for flag in ('is_post_deploy_report', 'all_green_closing'):
                actual, options = resolve(role, ('model', effort), is_coordinator=True, **{flag: True})
                self.assertEqual(actual['effort'], 'medium')
                self.assertEqual(options, ('model', 'medium'))
                self.assertEqual(role['effort'], effort)
        for extra in ({}, {'is_coordinator': False, 'all_green_closing': True},
                      {'all_green_closing': True, 'effort_override': 'high'}):
            actual, options = resolve(role, ('model', effort), **dict({'is_coordinator': True}, **extra))
            self.assertEqual(actual['effort'], effort)
            self.assertEqual(options[1], effort)
        role['effective_effort_override'] = 'max'
        actual, _ = resolve(role, None, is_coordinator=True, all_green_closing=True)
        self.assertEqual(actual['effort'], effort)

    def test_whitelist_reuses_host_validation_and_preserves_unsupported_effort(self):
        resolve = team_orchestrator._resolve_coordinator_whitelist_effort
        for host, model, expected in (
            ('claude', 'claude-opus-4', 'medium'),
            ('claude', 'unsupported-model', 'high'),
            ('antigravity', 'custom-private-model', 'high'),
            ('antigravity', 'gemini-4-neon-high', 'medium'),
        ):
            with self.subTest(host=host, model=model):
                role = dict(id='3-1', host=host, model=model, effort='high')
                actual, options = resolve(role, (model, 'high'), is_coordinator=True, all_green_closing=True)
                self.assertEqual(actual['effort'], expected)
                self.assertEqual(options, (model, expected))
                self.assertEqual(role, dict(id='3-1', host=host, model=model, effort='high'))
                if host == 'antigravity':
                    self.assertEqual(actual['model'], model if expected == 'high' else 'gemini-4-neon-medium')
        role = dict(id='3-1', host='claude', model='claude-opus-4', effort='high')
        with patch.object(team_orchestrator.cli_turn_runner, 'validate_model_effort',
                          side_effect=ValueError('medium unsupported')) as validate:
            actual, options = resolve(role, ('model', 'high'), is_coordinator=True, is_post_deploy_report=True)
        validate.assert_called_once_with('claude', 'claude-opus-4', 'medium')
        self.assertEqual(actual, role)
        self.assertEqual(options, ('model', 'high'))

    def test_no_write_closing_requires_explicit_readonly_or_independent_review(self):
        certify = team_orchestrator._coordinator_closing_is_all_green
        roles = {'researcher': {'id': 'researcher', 'permission_mode': 'read_only'},
                 'reviewer': {'id': 'reviewer', 'permission_mode': 'read_only', 'review_gate': True}}
        review = dict(seq=2, role_id='reviewer', text='通过', meta={
            'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS', 'step_status': 'ok'})
        for action in ('research', 'ops'):
            receipt = dict(seq=1, role_id='researcher', text='摸底完成', meta={
                'permission_mode': 'read_only', 'action_mode': action, 'step_status': 'ok'})
            with self.subTest(action=action):
                self.assertFalse(certify([receipt], roles, []))
                self.assertTrue(certify([receipt], roles, [], turn_read_only=True))
                self.assertTrue(certify([receipt, review], roles, []))
                for written_files, extra in (([], {}), ([], {'turn_read_only': True}),
                                             (['src/a.py'], {}), (['tests/test_a.py'], {})):
                    self.assertFalse(certify([receipt, review], roles, written_files,
                                             has_proposal_request=True, **extra))

    def test_all_green_certificate_rejects_every_exception_and_unreviewed_production(self):
        certify = team_orchestrator._coordinator_closing_is_all_green
        roles = {'coder': {'id': 'coder', 'permission_mode': 'write'},
                 'reviewer': {'id': 'reviewer', 'permission_mode': 'read_only', 'review_gate': True}}
        write = dict(seq=1, role_id='coder', text='完成', meta={
            'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['src/a.py'], 'step_status': 'ok'})
        review = dict(seq=2, role_id='reviewer', text='通过', meta={
            'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS', 'step_status': 'ok'})
        self.assertTrue(certify([write, review], roles, ['src/a.py']))
        self.assertFalse(certify([write], roles, ['src/a.py']))
        self.assertTrue(certify([write], roles, ['tests/test_a.py']))
        self.assertFalse(certify([write, review], roles, ['src/a.py'], disqualified=True))
        self.assertFalse(certify([], roles, []))
        for meta in ({'step_status': 'failed'}, {'step_status': 'blocked'}, {'step_status': 'waiting'},
                     {'step_status': 'canceled'}, {'worker_error': 'error'}, {'verdict': 'REVISE'},
                     {'redundant_ops_retry_blocked': True}, {'self_review_blocked': True},
                     {'verdict': ''}, {'action_mode': 'plan'}, {'action_mode': 'escalate'},
                     {'canceled_by_coordinator': True}, {'merge_conflicts': ['a']}):
            with self.subTest(meta=meta):
                bad = dict(review, meta=dict(review['meta'], **meta))
                self.assertFalse(certify([write, bad], roles, ['src/a.py']))

    def test_post_deploy_report_integration_and_initial_design_stay_high(self):
        sid = 'whitelist-report'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(sid, cfg, virtual_root=True)
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        role = dict(role, host='codex', effort='high')
        self.board.sessions[sid] = dict(session_id=sid, provider='codex', cwd=str(self.workspace))
        observed = []
        def worker(role, *_):
            observed.append(role['effort'])
            return '完成', 'report-worker'
        for state, extra, expected in (
            ({'turn_read_only': True, 'active_internal_worktree_task': 'post_deploy_report'}, {}, 'medium'),
            ({'turn_read_only': False, 'active_internal_worktree_task': None}, {}, 'high'),
            ({}, {'all_green_closing': True, 'initial_user_step': True}, 'high'),
            ({}, {'all_green_closing': True, 'design_confirm_mode': True}, 'high'),
            ({}, {'all_green_closing': True, 'effort_override': 'high'}, 'high'),
        ):
            teams.update_team_state(sid, **state)
            result = team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '结果',
                allow_delegation=True, dynamic_controller=True, worker_executor=worker,
                codex_options=('model', 'high'), stop_event=Event(), **extra)
            self.assertEqual(observed[-1], expected)
            self.assertEqual(result['reply_meta']['effective_effort'], expected)


class DiffBudgetReviewShardingWiringTests(_IsolatedHealthTestCase):
    def test_expand_delegates_to_plan_review_shards_by_diff_budget_when_available(self):
        root_sid = 'diff-budget-wiring'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '审查变更')
        changed = ['a.py', 'b.py', 'c.py', 'd.py']
        teams.append_ledger_entry(
            root_sid, 'role_reply', '完成编码', role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': changed},
        )
        item = (
            roles['2-2'], '请审查改动', False, None, False, None,
            {'slice': 'core', 'scope': ['a.py', 'b.py', 'c.py', 'd.py']},
            {'action_mode': 'review'},
        )

        with patch.object(
            review_guard, 'plan_review_shards_by_diff_budget',
            return_value=[['a.py', 'b.py'], ['c.py', 'd.py']],
            create=True,
        ) as mock_planner:
            expanded = team_orchestrator._expand_oversized_review_delegations(
                [item],
                root_sid=root_sid,
                turn_start_seq=turn_start_seq,
                cwd=str(self.workspace),
                turn_start_head='deadbeef',
                review_history={},
            )

        mock_planner.assert_called_once_with(
            str(self.workspace),
            changed,
            base_ref='deadbeef',
            max_files=team_orchestrator.AUTO_REVIEW_SHARD_MAX_FILES,
            max_lines=team_orchestrator.AUTO_REVIEW_SHARD_MAX_LINES,
            max_packet_chars=40000,
            max_shards=min(team_orchestrator.AUTO_REVIEW_SHARD_CAP, team_orchestrator.MAX_PARALLEL_NONWRITE_BATCH),
            separate_low_risk=True,
            is_low_risk_path_fn=team_orchestrator._is_low_risk_asset_path,
        )
        self.assertEqual(len(expanded), 2)
        self.assertEqual(expanded[0][6]['slice'], 'core-p1')
        self.assertEqual(expanded[0][6]['scope'], ['a.py', 'b.py'])
        self.assertEqual(expanded[1][6]['slice'], 'core-p2')
        self.assertEqual(expanded[1][6]['scope'], ['c.py', 'd.py'])
        self.assertTrue(all(x[7]['auto_sharded_review'] for x in expanded))
        self.assertTrue(all(x[7]['auto_review_shards'] == 2 for x in expanded))

    def test_expand_falls_back_when_planner_returns_single_shard(self):
        root_sid = 'diff-budget-fallback'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '审查变更')
        changed_10 = [f'f{i}.py' for i in range(10)]
        teams.append_ledger_entry(
            root_sid, 'role_reply', '完成编码', role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': changed_10},
        )
        item = (
            roles['2-2'], '请审查改动', False, None, False, None,
            {'slice': 'core'},
            {'action_mode': 'review'},
        )
        # 10 files / 120 lines fits inside 12-file / 800-line single-shard budget -> stays 1 merged shard!
        with patch.object(
            review_guard, 'plan_review_shards_by_diff_budget',
            return_value=[changed_10],
            create=True,
        ), patch.object(
            team_orchestrator, '_measure_paths_change_scope',
            return_value=(10, 120),
        ):
            not_expanded = team_orchestrator._expand_oversized_review_delegations(
                [item],
                root_sid=root_sid,
                turn_start_seq=turn_start_seq,
                cwd=str(self.workspace),
                turn_start_head='deadbeef',
                review_history={},
            )
        self.assertEqual(len(not_expanded), 1)

        # 13 files exceeds AUTO_REVIEW_SHARD_MAX_FILES (12) -> falls back to 2 shards (capped at AUTO_REVIEW_SHARD_CAP=2)
        changed_13 = [f'g{i}.py' for i in range(13)]
        teams.append_ledger_entry(
            root_sid, 'role_reply', '完成大改动', role_id='2-1',
            meta={'permission_mode': 'write', 'action_mode': 'code', 'changed_files': changed_13},
        )
        with patch.object(
            review_guard, 'plan_review_shards_by_diff_budget',
            return_value=[changed_13],
            create=True,
        ), patch.object(
            team_orchestrator, '_measure_paths_change_scope',
            return_value=(13, 120),
        ):
            expanded = team_orchestrator._expand_oversized_review_delegations(
                [item],
                root_sid=root_sid,
                turn_start_seq=turn_start_seq,
                cwd=str(self.workspace),
                turn_start_head='deadbeef',
                review_history={},
            )
        self.assertEqual(len(expanded), 2)


class MissingTerminalVerificationBounceTests(_IsolatedHealthTestCase):
    def _init_session(self, root_sid):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate'] = {
            'enabled': True, 'host': 'codex', 'harness': 'cli', 'model': '', 'effort': 'high', 'max_rejections': 2,
        }
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid,
            'provider': 'antigravity',
            'cwd': str(self.workspace),
            'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        return cfg, roles

    def test_bounce_conditions_skips_and_baseline_attribution(self):
        # 0. Single-file single-write without failure/rework -> does NOT prematurely bounce before gate
        sid_small = 'verify-guard-small'
        cfg_s, roles_s = self._init_session(sid_small)
        start_s = teams.append_ledger_entry(sid_small, 'user', '小修单文件')
        teams.append_ledger_entry(
            sid_small, 'role_reply', '已修改 one.py', role_id='2-1',
            meta={'is_coordinator': False, 'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['one.py']},
        )
        self.assertIsNone(team_orchestrator._coordinator_missing_verification_bounce(
            sid_small, cfg_s, roles_s['3-1'], turn_start_seq=start_s,
        ))

        # 1. Substantial multi-file (>=3) code change without verification -> bounces once suggesting @1-2
        sid = 'verify-guard-unit'
        cfg, roles = self._init_session(sid)
        start_seq = teams.append_ledger_entry(sid, 'user', '修复模块')
        write_seq = teams.append_ledger_entry(
            sid, 'role_reply', '已修改核心模块', role_id='2-1',
            meta={'is_coordinator': False, 'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['core.py', 'api.py', 'util.py']},
        )
        teams.append_ledger_entry(
            sid, 'role_reply', '<tower-verdict status="PASS">PASS</tower-verdict>', role_id='2-2',
            meta={'is_coordinator': False, 'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS'},
        )

        bounce = team_orchestrator._coordinator_missing_verification_bounce(
            sid, cfg, roles['3-1'], turn_start_seq=start_seq,
        )
        self.assertIsNotNone(bounce)
        self.assertEqual(bounce['reason'], 'missing_terminal_verification')
        self.assertEqual(bounce['latest_write_seq'], write_seq)
        self.assertEqual(bounce['changed_files'], ['core.py', 'api.py', 'util.py'])
        self.assertIn('to="1-2" mode="ops"', bounce['instruction'])

        # 1b. Post-rework stale verification (even 1 file, after earlier write + verify) -> bounces!
        sid_rework = 'verify-guard-rework'
        cfg_rw, roles_rw = self._init_session(sid_rework)
        start_rw = teams.append_ledger_entry(sid_rework, 'user', '返修后结单')
        teams.append_ledger_entry(
            sid_rework, 'role_reply', '初版实现', role_id='2-1',
            meta={'is_coordinator': False, 'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['core.py']},
        )
        teams.append_ledger_entry(
            sid_rework, 'role_reply', 'Ran 10 tests in 0.1s\nOK', role_id='1-2',
            meta={'is_coordinator': False, 'permission_mode': 'standard', 'action_mode': 'ops'},
        )
        rework_seq = teams.append_ledger_entry(
            sid_rework, 'role_reply', '返修完成', role_id='2-1',
            meta={'is_coordinator': False, 'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['core.py']},
        )
        bounce_rw = team_orchestrator._coordinator_missing_verification_bounce(
            sid_rework, cfg_rw, roles_rw['3-1'], turn_start_seq=start_rw,
        )
        self.assertIsNotNone(bounce_rw)
        self.assertEqual(bounce_rw['reason'], 'missing_terminal_verification')
        self.assertEqual(bounce_rw['latest_write_seq'], rework_seq)

        # 2. Same write seq never bounces twice
        self.assertIsNone(team_orchestrator._coordinator_missing_verification_bounce(
            sid, cfg, roles['3-1'], turn_start_seq=start_seq, last_bounced_verify_write_seq=write_seq,
        ))

        # 3. Unresolved failure without baseline attribution -> bounces with baseline reason
        fail_seq = teams.append_ledger_entry(
            sid, 'role_reply', '执行 pytest 失败: 2 failed, exit code 1', role_id='1-2',
            meta={'is_coordinator': False, 'permission_mode': 'standard', 'action_mode': 'ops'},
        )
        bounce_fail = team_orchestrator._coordinator_missing_verification_bounce(
            sid, cfg, roles['3-1'], turn_start_seq=start_seq,
        )
        self.assertIsNotNone(bounce_fail)
        self.assertEqual(bounce_fail['reason'], 'unresolved_failure_without_baseline')
        self.assertGreater(fail_seq, write_seq)

        # 4. Baseline A/B attribution added -> skips bounce
        teams.append_ledger_entry(
            sid, 'role_reply', '经旧版复现与基线对照，上述 2 failed 属于存量问题。', role_id='1-2',
            meta={'is_coordinator': False, 'permission_mode': 'standard', 'action_mode': 'ops'},
        )
        self.assertIsNone(team_orchestrator._coordinator_missing_verification_bounce(
            sid, cfg, roles['3-1'], turn_start_seq=start_seq,
        ))

        # 5. Passing verification after latest write -> skips bounce
        sid_pass = 'verify-guard-pass'
        cfg_p, roles_p = self._init_session(sid_pass)
        start_p = teams.append_ledger_entry(sid_pass, 'user', '修复并验证')
        teams.append_ledger_entry(
            sid_pass, 'role_reply', '修改完成', role_id='2-1',
            meta={'is_coordinator': False, 'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['core.py']},
        )
        teams.append_ledger_entry(
            sid_pass, 'role_reply', 'Ran 12 tests in 0.2s\nOK', role_id='1-2',
            meta={'is_coordinator': False, 'permission_mode': 'standard', 'action_mode': 'ops'},
        )
        self.assertIsNone(team_orchestrator._coordinator_missing_verification_bounce(
            sid_pass, cfg_p, roles_p['3-1'], turn_start_seq=start_p,
        ))

        # 6. Pure docs -> skips bounce
        sid_doc = 'verify-guard-doc'
        cfg_d, roles_d = self._init_session(sid_doc)
        start_d = teams.append_ledger_entry(sid_doc, 'user', '改文档')
        teams.append_ledger_entry(
            sid_doc, 'role_reply', '更新文档', role_id='1-2',
            meta={'is_coordinator': False, 'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['README.md', 'docs/guide.md']},
        )
        self.assertIsNone(team_orchestrator._coordinator_missing_verification_bounce(
            sid_doc, cfg_d, roles_d['3-1'], turn_start_seq=start_d,
        ))

        # 7. User confirmation after latest write -> skips bounce (respects waiver)
        sid_waive = 'verify-guard-waive'
        cfg_w, roles_w = self._init_session(sid_waive)
        start_w = teams.append_ledger_entry(sid_waive, 'user', '改代码')
        teams.append_ledger_entry(
            sid_waive, 'role_reply', '已修改', role_id='2-1',
            meta={'is_coordinator': False, 'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['app.py']},
        )
        teams.append_ledger_entry(sid_waive, 'user_confirmation', '豁免测试，直接结单', role_id='3-1')
        self.assertIsNone(team_orchestrator._coordinator_missing_verification_bounce(
            sid_waive, cfg_w, roles_w['3-1'], turn_start_seq=start_w,
        ))

    def test_run_dynamic_flow_proceeds_directly_to_gate_without_verification_bounce(self):
        sid = 'verify-guard-e2e'
        cfg, roles = self._init_session(sid)
        turn_seq = teams.append_ledger_entry(sid, 'user', '修改 core.py 并收口')
        coord_calls = []

        def fake_exec(role, _prompt, instr):
            rid = role['id']
            mode = role.get('action_mode')
            if rid == '3-1':
                coord_calls.append(instr)
                if len(coord_calls) == 1:
                    return '<tower-delegate to="2-1" mode="code" scope="core.py,api.py,util.py">改代码</tower-delegate>', 'coord-1'
                if len(coord_calls) == 2:
                    self.assertNotIn('结单前终端验证拦截', instr)
                    self.assertNotIn('结单前审查拦截', instr)
                    return '修改与单测已通过，全部完成。', 'coord-1'
                raise AssertionError(f'unexpected coordinator bounce turn {len(coord_calls)}: {instr}')
            if rid == '2-1':
                (self.workspace / 'core.py').write_text('OK = True\n', encoding='utf-8')
                (self.workspace / 'api.py').write_text('API = True\n', encoding='utf-8')
                (self.workspace / 'util.py').write_text('UTIL = True\n', encoding='utf-8')
                return '已更新 core.py, api.py, util.py，Ran 4 tests in 0.1s\nOK', 'coder-1'
            raise AssertionError(f'unexpected call: {rid} {mode}')

        with patch.object(final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '通过', 'hard_issues': [], 'item_updates': [],
        }) as mock_gate:
            outcome = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, roles['3-1'], '修改 core.py 并收口',
                user_goal='修改 core.py 并收口', turn_start_seq=turn_seq,
                turn_user_text='修改 core.py 并收口', worker_executor=fake_exec, stop_event=Event(),
            )

        self.assertEqual(outcome, 'completed')
        mock_gate.assert_called_once()
        self.assertEqual(len(coord_calls), 2)
        entries = teams.list_ledger_entries(sid)
        sys_guards = [
            e for e in entries
            if e['entry_kind'] == 'system' and (
                (e.get('meta') or {}).get('missing_terminal_verification_guard')
                or (e.get('meta') or {}).get('missing_independent_review_guard')
            )
        ]
        self.assertEqual(sys_guards, [])
        gate_entries = [e for e in entries if e['entry_kind'] == 'gate']
        self.assertEqual(len(gate_entries), 1)
        self.assertEqual(gate_entries[0]['meta'].get('gate_tier'), 'light')


class MermaidClosingGuardTests(_IsolatedHealthTestCase):
    draft = '已核对事实。\n\n```mermaid\ngraph TD\nA --> B\n```'
    rewrite = '已核对事实。\n\n```svg\n<svg/>\n```'

    def _run_guard(self, sid, user_text, replies, *, gate=False, pipeline=False, goal=None, resume=False):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate'] = {'enabled': gate}
        if pipeline:
            cfg['mode'] = 'pipeline'
        teams.enable_team_session(sid, cfg, virtual_root=True)
        self.board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        turn_seq = teams.append_ledger_entry(sid, 'user', user_text)
        if resume:
            teams.append_ledger_entry(sid, 'system', '结单图表退回', role_id=role['id'],
                                      meta={'unsolicited_mermaid_guard': True, 'bounce_count': 1})
        instructions = []
        responses = iter(replies)

        def worker(_role, _prompt, instruction):
            instructions.append(instruction)
            # The first draft must not enter the published team ledger before rewrite.
            if len(instructions) > 1:
                self.assertFalse(any(e['entry_kind'] == 'role_reply' for e in teams.list_ledger_entries(sid)))
            return next(responses), 'mermaid-worker'

        options = dict(user_goal=goal or user_text, turn_user_text=user_text,
                       turn_start_seq=turn_seq, worker_executor=worker)
        with patch.object(team_orchestrator, '_audit_closing_reply', return_value={'gate_verdict': 'PASS'}) as audit:
            if pipeline:
                state = team_orchestrator._run_pipeline_flow(
                    self.board, sid, cfg, user_text, stage_plan=[{'role_id': role['id']}], **options,
                )
            else:
                state = team_orchestrator._run_dynamic_flow(self.board, sid, cfg, role, user_text, **options)
        self.assertEqual(state, 'completed')
        if gate:
            audit.assert_called_once()
            self.assertEqual(audit.call_args.kwargs['round_number'], 1)
            self.assertEqual(audit.call_args.args[4]['clean_reply'], self.rewrite)
        else:
            audit.assert_not_called()
        entries = teams.list_ledger_entries(sid, after_seq=turn_seq)
        guards = [e for e in entries if e['entry_kind'] == 'system' and e['meta'].get('unsolicited_mermaid_guard')]
        published = [e['text'] for e in entries if e['entry_kind'] == 'role_reply']
        return instructions, guards, published

    def test_dynamic_rewrites_with_final_gate_enabled_or_disabled(self):
        for gate in (True, False):
            with self.subTest(gate=gate):
                instructions, guards, published = self._run_guard(
                    f'mermaid-gate-{gate}', '请解释流程', [self.draft, self.rewrite], gate=gate,
                )
                self.assertEqual(len(instructions), 2)
                self.assertIn('保留所有已经核实的事实', instructions[1])
                self.assertIn('单文件自包含的二维矢量 `svg`', instructions[1])
                self.assertIn('动态或交互演示原理时用内嵌 `<svg>` 的 `html-visual`', instructions[1])
                self.assertIn('直接用文字列表', instructions[1])
                self.assertIn('禁止用纵向 HTML 文字卡片堆砌', instructions[1])
                self.assertEqual([e['meta']['bounce_count'] for e in guards], [1])
                self.assertEqual(published, [self.rewrite])

    def test_dynamic_allows_explicit_request_but_honors_new_denial(self):
        explicit = '用 Mermaid 画流程图'
        instructions, guards, published = self._run_guard('mermaid-allowed', explicit, [self.draft])
        self.assertEqual((len(instructions), guards, published), (1, [], [self.draft]))
        instructions, guards, published = self._run_guard(
            'mermaid-denied', '不要用 Mermaid', [self.draft, self.rewrite], goal=explicit,
        )
        self.assertEqual((len(instructions), len(guards), published), (2, 1, [self.rewrite]))
        prior_goal = team_orchestrator.goal_anchor.continue_team_goal(
            '继续', [{'entry_kind': 'user', 'text': explicit}],
        )
        instructions, guards, published = self._run_guard(
            'mermaid-prior-goal', '继续', [self.draft, self.rewrite], goal=prior_goal,
        )
        self.assertEqual((len(instructions), len(guards), published), (2, 1, [self.rewrite]))

    def test_repeated_mermaid_is_removed_after_the_single_rewrite(self):
        for pipeline in (False, True):
            with self.subTest(pipeline=pipeline):
                instructions, guards, published = self._run_guard(
                    f'mermaid-repeat-{pipeline}', '请解释流程', [self.draft, self.draft], pipeline=pipeline,
                )
                self.assertEqual((len(instructions), len(guards), len(published)), (2, 1, 1))
                self.assertIn('已核对事实。', published[0])
                self.assertFalse(teams.contains_mermaid_fence(published[0]))

    def test_same_turn_resume_does_not_restart_the_rewrite_budget(self):
        indented_fence = '    ```mermaid\ngraph TD\n```\n\n已核对事实。'
        instructions, guards, published = self._run_guard(
            'mermaid-guard-resume', '请解释流程', [indented_fence], resume=True,
        )
        self.assertEqual((len(instructions), len(guards), len(published)), (1, 1, 1))
        self.assertIn('已核对事实。', published[0])
        self.assertNotIn('graph TD', published[0])
        self.assertFalse(teams.contains_mermaid_fence(published[0]))


class ReworkEscalationScopeTests(_IsolatedHealthTestCase):
    def test_revision_brief_re_avoids_prefix_and_bare_revision_false_positives(self):
        for non_rework in (
            'Add prefix handling for routes',
            'Support prefixed keys and prefixes',
            'Check git revision and file revision metadata',
        ):
            with self.subTest(non_rework=non_rework):
                self.assertIsNone(team_orchestrator._REVISION_BRIEF_RE.search(non_rework))

        for rework in (
            '按审查意见返修',
            '根据审查意见修复边界',
            're-fix timeout check',
            'refix edge case',
            'revision fix for parser',
            'revision pass required',
        ):
            with self.subTest(rework=rework):
                self.assertIsNotNone(team_orchestrator._REVISION_BRIEF_RE.search(rework))

    def test_record_review_history_supersedes_and_shrinks_unresolved_files(self):
        rev_role = {'id': '2-2', 'worker_binding_role_id': '2-2'}
        history = {}
        team_orchestrator._record_review_history_entry(
            history,
            'slice:m1-scripts-p1',
            {'seq': 10, 'verdict': 'REVISE', 'clean_reply': 'fix bug in a.py and b.py'},
            rev_role,
            scope_paths=['a.py', 'b.py'],
            cwd=str(self.workspace),
        )
        self.assertEqual(history['slice:m1-scripts-p1']['verdict'], 'REVISE')
        self.assertEqual(history['slice:m1-scripts-p1']['unresolved_files'], ['a.py', 'b.py'])

        # Partial PASS under a different slice key shrinks unresolved_files
        team_orchestrator._record_review_history_entry(
            history,
            'slice:m1-scripts-fix-a',
            {'seq': 11, 'verdict': 'PASS', 'clean_reply': 'PASS'},
            rev_role,
            scope_paths=['a.py'],
            cwd=str(self.workspace),
        )
        self.assertEqual(history['slice:m1-scripts-p1']['verdict'], 'REVISE')
        self.assertEqual(history['slice:m1-scripts-p1']['unresolved_files'], ['b.py'])
        self.assertEqual(history['slice:m1-scripts-fix-a']['unresolved_files'], [])

        # Full coverage across remaining file supersedes the older REVISE entry
        team_orchestrator._record_review_history_entry(
            history,
            'slice:m1-scripts-fix-b',
            {'seq': 12, 'verdict': 'PASS', 'clean_reply': 'PASS'},
            rev_role,
            scope_paths=['b.py'],
            cwd=str(self.workspace),
        )
        self.assertEqual(history['slice:m1-scripts-p1']['verdict'], 'SUPERSEDED')
        self.assertEqual(history['slice:m1-scripts-p1']['unresolved_files'], [])
        self.assertEqual(history['slice:m1-scripts-p1']['superseded_by'], 'slice:m1-scripts-fix-b')
        self.assertFalse(team_orchestrator._has_active_review_revise(history))

        # Unscoped whole-repo PASS also supersedes covered REVISE entries
        history2 = {}
        team_orchestrator._record_review_history_entry(
            history2,
            'slice:m1-p1',
            {'seq': 20, 'verdict': 'REVISE', 'clean_reply': 'fix x.py'},
            rev_role,
            scope_paths=['x.py'],
            cwd=str(self.workspace),
        )
        team_orchestrator._record_review_history_entry(
            history2,
            'slice:m1-full-recheck',
            {'seq': 21, 'verdict': 'PASS', 'clean_reply': 'PASS'},
            rev_role,
            scope_paths=[],
            cwd=str(self.workspace),
        )
        self.assertEqual(history2['slice:m1-p1']['verdict'], 'SUPERSEDED')
        self.assertEqual(history2['slice:m1-p1']['superseded_by'], 'slice:m1-full-recheck')

    def test_is_aiden_code_rework_scopes_review_revise_and_gate_rejects(self):
        cfg = teams.tiered_dev_preset()
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        review_history = {
            'slice:app-ui': {
                'verdict': 'REVISE',
                'reviewed_files': ['App.tsx'],
                'unresolved_files': ['App.tsx'],
            },
        }
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value=frozenset({'gpt-6.1-sol'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0):
            # 1. Disjoint new slice does NOT escalate on another slice's REVISE
            disjoint_rework = team_orchestrator._is_aiden_code_rework(
                review_history,
                scope_paths=['.env.example', 'configcheck.go'],
                slice_label='m2-configcheck-env',
                brief='Implement env config check',
                cwd=str(self.workspace),
            )
            self.assertFalse(disjoint_rework)
            routed_disjoint = team_orchestrator._route_dynamic_delegation(
                (roles['1-2'], 'Implement env config check', False, None, False, None,
                 {'slice': 'm2-configcheck-env', 'scope': ['.env.example', 'configcheck.go']},
                 {'action_mode': 'code'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=True, is_rework=disjoint_rework,
            )
            self.assertEqual(routed_disjoint['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertFalse(routed_disjoint.get('aiden_61_rework_escalated'))

            # 2. Overlapping slice DOES escalate
            overlap_rework = team_orchestrator._is_aiden_code_rework(
                review_history,
                scope_paths=['App.tsx', 'App.test.tsx'],
                slice_label='app-ui-fix',
                brief='Fix App rendering',
                cwd=str(self.workspace),
            )
            self.assertTrue(overlap_rework)
            routed_overlap = team_orchestrator._route_dynamic_delegation(
                (roles['1-2'], 'Fix App rendering', False, None, False, None,
                 {'slice': 'app-ui-fix', 'scope': ['App.tsx', 'App.test.tsx']},
                 {'action_mode': 'code'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=True, is_rework=overlap_rework,
            )
            self.assertEqual(routed_overlap['model'], 'gpt-6.2-sol')
            self.assertTrue(routed_overlap.get('aiden_61_rework_escalated'))

            # 3. After gate_rejects > 0: untouched files stay 6.1, already-written files escalate to 6.2
            fresh_after_reject = team_orchestrator._is_aiden_code_rework(
                {},
                scope_paths=['wave2/new.go'],
                slice_label='wave2-new',
                brief='Add wave2 handler',
                gate_rejects=1,
                turn_written_files=['wave1/app.go'],
                cwd=str(self.workspace),
            )
            self.assertFalse(fresh_after_reject)
            routed_fresh = team_orchestrator._route_dynamic_delegation(
                (roles['1-2'], 'Add wave2 handler', False, None, False, None,
                 {'slice': 'wave2-new', 'scope': ['wave2/new.go']}, {'action_mode': 'code'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=True, is_rework=fresh_after_reject,
            )
            self.assertEqual(routed_fresh['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertFalse(routed_fresh.get('aiden_61_rework_escalated'))

            touched_after_reject = team_orchestrator._is_aiden_code_rework(
                {},
                scope_paths=['wave1/app.go'],
                slice_label='wave1-fix',
                brief='Update wave1 app',
                gate_rejects=1,
                turn_written_files=['wave1/app.go'],
                cwd=str(self.workspace),
            )
            self.assertTrue(touched_after_reject)
            routed_touched = team_orchestrator._route_dynamic_delegation(
                (roles['1-2'], 'Update wave1 app', False, None, False, None,
                 {'slice': 'wave1-fix', 'scope': ['wave1/app.go']}, {'action_mode': 'code'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=True, is_rework=touched_after_reject,
            )
            self.assertEqual(routed_touched['model'], 'gpt-6.2-sol')
            self.assertTrue(routed_touched.get('aiden_61_rework_escalated'))


class AbundantPoolResearchOffloadAndTelemetryTests(_IsolatedHealthTestCase):
    def test_abundant_pool_constants_queue_error_regex_and_unavailable_reason(self):
        self.assertEqual(app_server_bridge.ABUNDANT_POOL_PROVIDERS, (app_server_bridge.AIDEN_GW_PROVIDER,))
        for signal in (
            '503', '504', 'gateway timeout', 'overloaded', 'queue',
            'too many requests', 'rate limit', 'quota', 'capacity',
            'connection refused', 'bad gateway',
        ):
            with self.subTest(signal=signal):
                self.assertTrue(app_server_bridge.is_aiden_queue_or_quota_error(f'upstream error: {signal}'))

        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None):
            no_gw = app_server_bridge.resolve_aiden_61_route()
            self.assertEqual(no_gw['reason'], 'no_aiden_gw')
            self.assertIsNone(no_gw.get('aiden_unavailable_reason'))

        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:4100/v1'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value=frozenset()):
            offline = app_server_bridge.resolve_aiden_61_route()
            self.assertEqual(offline['reason'], 'aiden_gw_unavailable')
            self.assertIsNone(offline['fallback_from'])
            self.assertEqual(offline.get('aiden_unavailable_reason'), 'aiden_gw_unavailable')

    def test_1_2_research_offloads_legacy_default_and_role_mode_while_respecting_custom_routes(self):
        cfg_legacy = teams.tiered_dev_preset()
        cfg_legacy['research_route'] = {
            'mode': 'custom',
            'host': 'antigravity',
            'harness': 'auto',
            'model': 'gemini-4-neon-medium',
            'effort': 'medium',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg_legacy)}
        item = (roles['1-2'], '核对配置与历史单测', False, None, False, None, {}, {'action_mode': 'research'})

        # 1. Healthy Aiden GW offloads legacy default 1-2:research to Aiden 6.1
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value=frozenset({'gpt-6.1-sol', 'team-gpt-6.1'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0), \
             patch.object(team_orchestrator, '_is_codex_cli_available', return_value=True):
            routed_legacy = team_orchestrator._route_dynamic_delegation(
                item, '3-1', '2-2', team_cfg=cfg_legacy,
            )
            self.assertEqual(routed_legacy['host'], 'codex')
            self.assertEqual(routed_legacy['harness'], 'cli')
            self.assertEqual(routed_legacy['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(routed_legacy['effort'], 'medium')
            self.assertEqual(routed_legacy['worker_binding_role_id'], '1-2#research')
            self.assertTrue(routed_legacy.get('research_aiden_offloaded'))
            self.assertEqual(routed_legacy.get('aiden_route_tier'), 'aiden_primary')
            meta_legacy = team_orchestrator._role_routing_metadata(routed_legacy)
            self.assertTrue(meta_legacy.get('research_aiden_offloaded'))

            # 2. mode='role' also routes 1-2:research to Aiden 6.1
            cfg_role_mode = dict(cfg_legacy, research_route={'mode': 'role'})
            routed_role_mode = team_orchestrator._route_dynamic_delegation(
                item, '3-1', '2-2', team_cfg=cfg_role_mode,
            )
            self.assertEqual(routed_role_mode['host'], 'codex')
            self.assertEqual(routed_role_mode['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertTrue(routed_role_mode.get('research_aiden_offloaded'))

            # 3. Custom user research_route (non-legacy) is NEVER overridden!
            custom_route = {
                'mode': 'custom',
                'host': 'antigravity',
                'harness': 'app',
                'model': 'gemini-4-neon-high',
                'effort': 'high',
            }
            cfg_custom = dict(cfg_legacy, research_route=custom_route)
            routed_custom = team_orchestrator._route_dynamic_delegation(
                item, '3-1', '2-2', team_cfg=cfg_custom,
            )
            self.assertEqual(routed_custom['host'], 'antigravity')
            self.assertEqual(routed_custom['model'], 'gemini-4-neon-high')
            self.assertFalse(routed_custom.get('research_aiden_offloaded'))

        # 4. Aiden GW offline on legacy default keeps Gemini cleanly and records aiden_unavailable_reason
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value=frozenset()), \
             patch.object(team_orchestrator, '_is_codex_cli_available', return_value=True):
            routed_offline = team_orchestrator._route_dynamic_delegation(
                item, '3-1', '2-2', team_cfg=cfg_legacy,
            )
            self.assertEqual(routed_offline['host'], 'antigravity')
            self.assertEqual(routed_offline['model'], 'gemini-4-neon-medium')
            self.assertFalse(routed_offline.get('research_aiden_offloaded'))
            self.assertEqual(routed_offline.get('aiden_unavailable_reason'), 'aiden_gw_unavailable')
            self.assertEqual(
                team_orchestrator._role_routing_metadata(routed_offline).get('aiden_unavailable_reason'),
                'aiden_gw_unavailable',
            )

        # 5. No Aiden GW configured -> keeps Gemini cleanly with zero side effects and no unavailable reason
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None):
            routed_no_gw = team_orchestrator._route_dynamic_delegation(
                item, '3-1', '2-2', team_cfg=cfg_legacy,
            )
            self.assertEqual(routed_no_gw['host'], 'antigravity')
            self.assertEqual(routed_no_gw['model'], 'gemini-4-neon-medium')
            self.assertIsNone(routed_no_gw.get('aiden_unavailable_reason'))
            self.assertFalse(routed_no_gw.get('research_aiden_offloaded'))

    def test_low_risk_asset_path_never_strips_dot_directories_like_github_workflows(self):
        self.assertFalse(team_orchestrator._is_low_risk_asset_path('.github/workflows/ci.md'))
        self.assertFalse(team_orchestrator._is_low_risk_asset_path('./.github/workflows/README.md'))
        self.assertTrue(team_orchestrator._is_low_risk_asset_path('./docs/guide.mdx'))
        self.assertTrue(team_orchestrator._is_low_risk_asset_path('README'))


class Wave2SliceBGuardrailTests(_IsolatedHealthTestCase):
    def _init_tiered_session(self, root_sid):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['max_role_cycles'] = 2
        cfg['max_hops'] = 10
        cfg['final_gate'] = {
            'enabled': True, 'host': 'codex', 'harness': 'cli', 'model': '', 'effort': 'high', 'max_rejections': 2,
        }
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        return cfg, roles

    def test_convergence_tracker_redundant_ops_retry_lifecycle_and_checkpoint(self):
        tracker = team_orchestrator._ConvergenceTracker(2)
        ops_role = {'id': '1-2', 'name': '基层执行', 'mention': '1-2', 'action_mode': 'ops', 'permission_mode': 'standard'}
        coder_role = {'id': '2-1', 'name': '核心开发', 'mention': '2-1', 'action_mode': 'code', 'permission_mode': 'write'}

        # Not triggered before 2 failing ops runs
        self.assertFalse(tracker.should_block_redundant_ops_retry(ops_role, action_mode='ops'))
        tracker.observe_wave([(ops_role, '跑回归', {}, {'clean_reply': '1 failed', 'changed_files': []})], 0)
        self.assertFalse(tracker.should_block_redundant_ops_retry(ops_role, action_mode='ops'))
        tracker.observe_wave([(ops_role, '跑回归', {}, {'clean_reply': '1 failed', 'changed_files': []})], 0)

        # After 2 unchanged failing ops runs: triggers for ops only
        self.assertTrue(tracker.should_block_redundant_ops_retry(ops_role, action_mode='ops'))
        self.assertFalse(tracker.should_block_redundant_ops_retry(ops_role, action_mode='code'))
        self.assertFalse(tracker.should_block_redundant_ops_retry(ops_role, action_mode=None))

        # Mark nudged -> workspace-wide hard stop survives nudges and checkpoint
        tracker.mark_redundant_ops_nudged('1-2')
        self.assertTrue(tracker.should_block_redundant_ops_retry(ops_role, action_mode='ops'))
        saved = json.loads(json.dumps(tracker.checkpoint_state()))
        self.assertEqual(saved['redundant_ops_nudge_roles'], ['1-2'])
        restored = team_orchestrator._ConvergenceTracker(2, resume_state=saved)
        self.assertTrue(restored.should_block_redundant_ops_retry(ops_role, action_mode='ops'))

        # Another role changing files clears redundant_ops_nudge_roles + stall counts
        restored.observe_wave([(coder_role, '修复源码', {}, {'clean_reply': '已修复', 'changed_files': ['src/app.py']})], 0)
        self.assertEqual(restored.redundant_ops_nudge_roles, set())
        self.assertNotIn('redundant_ops_nudge_roles', restored.checkpoint_state())

        # Same role succeeding on ops also clears redundant_ops_nudge_roles
        tracker2 = team_orchestrator._ConvergenceTracker(3)
        tracker2.observe_wave([(ops_role, '跑回归', {}, {'clean_reply': '1 failed', 'changed_files': []})], 0)
        tracker2.observe_wave([(ops_role, '跑回归', {}, {'clean_reply': '1 failed', 'changed_files': []})], 0)
        self.assertTrue(tracker2.should_block_redundant_ops_retry(ops_role, action_mode='ops'))
        tracker2.mark_redundant_ops_nudged('1-2')
        tracker2.observe_wave([(ops_role, '跑回归', {}, {'clean_reply': '10 passed', 'changed_files': []})], 0)
        self.assertEqual(tracker2.redundant_ops_nudge_roles, set())

    def test_workspace_ops_failure_stop_survives_renaming_roles_resume_and_resets(self):
        tracker = team_orchestrator._ConvergenceTracker(0)
        one = dict(id='1-2', action_mode='ops', permission_mode='standard')
        two = dict(id='2-1', action_mode='ops', permission_mode='standard')
        blocked = {'clean_reply': '环境故障', 'changed_files': [], 'reply_meta': {'step_status': 'blocked'}}
        tracker.observe_wave([(one, '第一次', {'slice': 'a'}, blocked)], 0)
        tracker.observe_wave([(two, '第二次', {'slice': 'b'}, blocked)], 0)
        tracker.mark_redundant_ops_nudged('1-2')
        checkpoint = json.loads(json.dumps(tracker.checkpoint_state()))
        tracker = team_orchestrator._ConvergenceTracker(0, resume_state=checkpoint)
        self.assertEqual(tracker.workspace_unchanged_ops_failures, 2)
        for rid in ('1-2', '2-1', 'operator'):
            role = dict(one, id=rid)
            self.assertTrue(tracker.should_block_redundant_ops_retry(role, action_mode='ops'))
            self.assertTrue(tracker.should_soft_nudge(role, action_mode='ops', slice_label='renamed',
                scope_paths=['unrelated'])['redundant_ops_retry'])
        tracker.observe_wave([(two, '成功', {}, {'clean_reply': '成功', 'reply_meta': {'step_status': 'ok'}})], 0)
        self.assertEqual(tracker.workspace_unchanged_ops_failures, 0)
        for mutation in ({'changed_files': ['a.py']}, {'commit_deltas': [{'sha': 'abc'}]}):
            tracker.workspace_unchanged_ops_failures = 2
            tracker.observe_coordinator_progress(dict(id='3-1', permission_mode='read_only'), mutation, 0)
            self.assertEqual(tracker.workspace_unchanged_ops_failures, 0)

    def test_dynamic_ops_third_retry_is_blocked_after_slice_and_role_switch(self):
        sid = 'ops-renamed-role-switch'
        cfg, roles = self._init_tiered_session(sid)
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(sid, cfg, virtual_root=True)
        turn = teams.append_ledger_entry(sid, 'user', '执行验证')
        calls, coord_calls = [], []
        def worker(role, _prompt, instruction):
            if role['id'] == '3-1':
                coord_calls.append(role['effort'])
                if '已拦截无源码改动' in instruction:
                    return '外部环境阻塞，已停止重试。', 'coord'
                target = ('1-2', '2-1', 'operator')[min(len(calls), 2)]
                return f'<tower-delegate to="{target}" mode="ops" slice="new-{len(calls)}">环境验证</tower-delegate>', 'coord'
            calls.append(role['id'])
            return '1 failed', 'ops'
        status = team_orchestrator._run_dynamic_flow(self.board, sid, cfg, roles['3-1'], '执行验证',
            turn_start_seq=turn, worker_executor=worker, resume_frame={})
        self.assertEqual(status, 'completed')
        self.assertEqual(len(calls), 2)
        self.assertTrue(any((e.get('meta') or {}).get('redundant_ops_retry_blocked')
                            for e in teams.list_ledger_entries(sid)))
        self.assertNotIn('medium', coord_calls)

    def test_dynamic_flow_intercepts_3rd_redundant_ops_retry_and_falls_back_to_pause_if_ignored(self):
        # 1. Intercepted on 3rd attempt -> coordinator fixes code -> 4th ops passes cleanly
        sid = 'redundant-ops-intercept-fix'
        cfg, roles = self._init_tiered_session(sid)
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(sid, cfg, virtual_root=True)
        start = teams.append_ledger_entry(sid, 'user', '修复并回归')
        events = []

        def worker(role, _prompt, instruction):
            events.append((role['id'], role.get('action_mode'), instruction))
            if role['id'] == '3-1':
                ops_count = sum(1 for rid, mode, _ in events if rid == '1-2' and mode == 'ops')
                if '已拦截无源码改动的重复只读回归' in instruction:
                    return '<tower-delegate to="2-1" mode="code" scope="src/app.py">按日志修复源码</tower-delegate>', 'coord'
                if '10 passed' in instruction:
                    return '修复并回归通过。', 'coord'
                if ops_count < 2:
                    return '<tower-delegate to="1-2" mode="ops">执行回归</tower-delegate>', 'coord'
                if ops_count == 2 and '按日志修复源码' not in instruction and '已修复' not in instruction:
                    return '<tower-delegate to="1-2" mode="ops">执行回归</tower-delegate>', 'coord'
                return '<tower-delegate to="1-2" mode="ops">修复后回归</tower-delegate>', 'coord'
            if role.get('action_mode') == 'code':
                (self.workspace / 'src').mkdir(exist_ok=True)
                (self.workspace / 'src' / 'app.py').write_text('fixed = True\n', encoding='utf-8')
                return '已修复', 'coder'
            # ops role: fails until src/app.py exists
            if (self.workspace / 'src' / 'app.py').exists():
                return '10 passed', 'ops'
            return '1 failed', 'ops'

        status = team_orchestrator._run_dynamic_flow(
            self.board, sid, cfg, roles['3-1'], '修复并回归',
            turn_start_seq=start, worker_executor=worker, resume_frame={},
        )
        self.assertEqual(status, 'completed')
        ops_runs = [e for e in events if e[0] == '1-2' and e[1] == 'ops']
        self.assertEqual(len(ops_runs), 3)  # 2 failed pre-fix + 1 passing post-fix (NO wasted 3rd failing ops!)
        handoffs = [e for e in teams.list_ledger_entries(sid, after_seq=start) if e['entry_kind'] == 'handoff']
        blocked_handoffs = [e for e in handoffs if (e.get('meta') or {}).get('redundant_ops_retry_blocked')]
        self.assertEqual(len(blocked_handoffs), 1)
        self.assertIn('已拦截无源码改动的重复只读回归', blocked_handoffs[0]['text'])
        self.assertTrue(any(
            teams.architect_first_principles_nudge('soft_nudge') in instruction
            for rid, _, instruction in events if rid == '3-1'
        ))
        for rid, _, instruction in events:
            if rid == '3-1' and teams.architect_first_principles_nudge('soft_nudge') in instruction:
                self.assertEqual(instruction.count('第一性原理自检：'), 1)

        # 2. If coordinator ignores the nudge and delegates ops again, normal convergence_guard pause kicks in
        sid2 = 'redundant-ops-ignore-nudge'
        cfg2, roles2 = self._init_tiered_session(sid2)
        cfg2['final_gate']['enabled'] = False
        teams.enable_team_session(sid2, cfg2, virtual_root=True)
        start2 = teams.append_ledger_entry(sid2, 'user', '死循环重测')
        ops_calls2 = []

        def stub_worker(role, _prompt, _instruction):
            if role['id'] == '3-1':
                return '<tower-delegate to="1-2" mode="ops">执行回归</tower-delegate>', 'coord'
            ops_calls2.append(role['id'])
            return '1 failed', 'ops'

        status2 = team_orchestrator._run_dynamic_flow(
            self.board, sid2, cfg2, roles2['3-1'], '死循环重测',
            turn_start_seq=start2, worker_executor=stub_worker, resume_frame={},
        )
        self.assertEqual(status2, 'paused_checkpoint')
        self.assertEqual(len(ops_calls2), 2)
        cp = teams.public_session_info(sid2, data_dir=self.data)['checkpoint']
        self.assertEqual((cp['kind'], cp['stall_kind'], cp['stall_count']), ('convergence_guard', 'role_stall', 2))

    def test_post_pass_pure_low_risk_tweak_skips_missing_review_bounce_while_prod_edit_still_enforces(self):
        sid = 'post-pass-test-tweak'
        cfg, roles = self._init_tiered_session(sid)
        start = teams.append_ledger_entry(sid, 'user', '开发并审查')
        teams.append_ledger_entry(sid, 'role_reply', '实现核心功能', role_id='2-1', meta={
            'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['src/core.py'],
        })
        teams.append_ledger_entry(sid, 'role_reply', '独立审查通过', role_id='2-2', meta={
            'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS',
        })
        # Pure test tweak after PASS WITHOUT verification -> still blocked
        test_tweak_seq = teams.append_ledger_entry(sid, 'role_reply', '微调单测断言', role_id='1-2', meta={
            'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['tests/test_core.py'],
        })
        entries_no_verify = teams.list_ledger_entries(sid, after_seq=start)
        self.assertEqual(team_orchestrator._latest_prod_write_receipt_seq(entries_no_verify, roles), start + 1)
        self.assertFalse(team_orchestrator._receipts_have_clean_independent_review(entries_no_verify, roles))
        self.assertIsNotNone(team_orchestrator._entry_coordinator_missing_review_bounce(
            sid, cfg, roles['2-2'], entry_id='2-2', coord_id='3-1', turn_start_seq=start, write_role_ids={'2-1', '1-2'},
        ))

        # Now add passing verification after test tweak -> review bounce is skipped!
        teams.append_ledger_entry(sid, 'role_reply', 'Ran 45 tests in 0.2s\nOK', role_id='1-2', meta={
            'permission_mode': 'standard', 'action_mode': 'ops', 'changed_files': [],
        })
        entries_verified = teams.list_ledger_entries(sid, after_seq=start)
        self.assertEqual(team_orchestrator._latest_prod_write_receipt_seq(entries_verified, roles), start + 1)
        self.assertEqual(team_orchestrator._latest_write_receipt_seq(entries_verified, roles), test_tweak_seq)
        self.assertTrue(team_orchestrator._receipts_have_clean_independent_review(entries_verified, roles))
        self.assertIsNone(team_orchestrator._entry_coordinator_missing_review_bounce(
            sid, cfg, roles['2-2'], entry_id='2-2', coord_id='3-1', turn_start_seq=start, write_role_ids={'2-1', '1-2'},
        ))

        # Safety guardrail: any subsequent production or high-risk file edit MUST re-arm missing-review bounce!
        for unsafe_file in ('src/core.py', 'tatai/core/auth.py', '.github/workflows/ci.yml', 'scripts/deploy.sh'):
            with self.subTest(unsafe_file=unsafe_file):
                sid_u = f'post-pass-unsafe-{unsafe_file.replace("/", "_")}'
                cfg_u, roles_u = self._init_tiered_session(sid_u)
                start_u = teams.append_ledger_entry(sid_u, 'user', '开发并审查')
                teams.append_ledger_entry(sid_u, 'role_reply', '实现核心功能', role_id='2-1', meta={
                    'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['src/core.py'],
                })
                teams.append_ledger_entry(sid_u, 'role_reply', '独立审查通过', role_id='2-2', meta={
                    'permission_mode': 'read_only', 'action_mode': 'review', 'verdict': 'PASS',
                })
                teams.append_ledger_entry(sid_u, 'role_reply', '补充修改并全绿 10 passed', role_id='2-1', meta={
                    'permission_mode': 'write', 'action_mode': 'code', 'changed_files': [unsafe_file],
                })
                entries_u = teams.list_ledger_entries(sid_u, after_seq=start_u)
                self.assertFalse(team_orchestrator._receipts_have_clean_independent_review(entries_u, roles_u))
                self.assertIsNotNone(team_orchestrator._entry_coordinator_missing_review_bounce(
                    sid_u, cfg_u, roles_u['2-2'], entry_id='2-2', coord_id='3-1',
                    turn_start_seq=start_u, write_role_ids={'2-1'},
                ))

        # A-tier pure low-risk exemption: verified test-only write with zero failures skips AI review bounce,
        # while an unverified test-only write still requires independent review.
        sid_no_rev = 'test-only-no-review'
        cfg_nr, roles_nr = self._init_tiered_session(sid_no_rev)
        start_nr = teams.append_ledger_entry(sid_no_rev, 'user', '补单测')
        teams.append_ledger_entry(sid_no_rev, 'role_reply', '新增单测 10 passed', role_id='1-2', meta={
            'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['tests/test_core.py'],
        })
        entries_nr = teams.list_ledger_entries(sid_no_rev, after_seq=start_nr)
        self.assertFalse(team_orchestrator._receipts_have_clean_independent_review(entries_nr, roles_nr))
        self.assertIsNone(team_orchestrator._entry_coordinator_missing_review_bounce(
            sid_no_rev, cfg_nr, roles_nr['2-2'], entry_id='2-2', coord_id='3-1',
            turn_start_seq=start_nr, write_role_ids={'1-2'},
        ))

        sid_unverified = 'test-only-unverified-no-review'
        cfg_uv, roles_uv = self._init_tiered_session(sid_unverified)
        start_uv = teams.append_ledger_entry(sid_unverified, 'user', '补单测')
        teams.append_ledger_entry(sid_unverified, 'role_reply', '已新增单测文件，尚未运行验证', role_id='1-2', meta={
            'permission_mode': 'write', 'action_mode': 'code', 'changed_files': ['tests/test_core.py'],
        })
        entries_uv = teams.list_ledger_entries(sid_unverified, after_seq=start_uv)
        self.assertFalse(team_orchestrator._receipts_have_clean_independent_review(entries_uv, roles_uv))
        self.assertIsNotNone(team_orchestrator._entry_coordinator_missing_review_bounce(
            sid_unverified, cfg_uv, roles_uv['2-2'], entry_id='2-2', coord_id='3-1',
            turn_start_seq=start_uv, write_role_ids={'1-2'},
        ))




class CacheReviewEffortPreGateTests(_IsolatedHealthTestCase):
    def test_idle_uses_model_activity_not_cursor_updates_and_handles_missing_data(self):
        age = team_orchestrator._coordinator_idle_age_secs
        self.assertEqual(age({'last_activity_at': 100, 'updated_at': 900}, {'updated_at': 999}, now=1000), 900)
        self.assertEqual(age({'updated_at': 900}, now=1000), 100)
        self.assertEqual(age({}, now=1000), 0)
        self.assertEqual(age({'last_activity_at': 1100}, now=1000), 0)

    def test_channel_ttl_real_interface_and_compatible_fallback(self):
        ttl = team_orchestrator._coordinator_channel_cache_ttl_secs
        for host, model, expected in (('codex', 'aiden_gw/gemini-4-neon', 540),
                ('antigravity', 'gemini-4-neon', 1080), ('claude', 'sonnet', 300),
                ('codex', 'aiden_gw/aiu-gpt-6.1-sol', 600)):
            self.assertEqual(ttl(host, model), expected)
        with patch.object(teams, 'channel_prompt_cache_ttl_secs', new=None):
            self.assertEqual(ttl('codex', 'aiden_gw/gemini-4-neon'), 600)

    def test_idle_expiration_is_two_dimensional_at_both_turn_boundaries(self):
        for new_turn in (False, True):
            for ctx, idle, expected in ((99_999, 600, False), (100_000, 539, False),
                                       (100_000, 540, True), (210_000, 600, True)):
                with self.subTest(new_turn=new_turn, ctx=ctx, idle=idle):
                    sid = f'idle-matrix-{new_turn}-{ctx}-{idle}'
                    helper = IntraTurnCoordinatorRotationTests()
                    helper.board, helper.workspace = self.board, self.workspace
                    cfg, role = helper._setup_coord(sid, ctx_tokens=ctx, idle_age=idle)
                    role = dict(role, host='codex', model='aiden_gw/gemini-4-neon')
                    self.board.sessions['coord-worker-1']['provider'] = 'codex'
                    teams.bind_worker_session(sid, '3-1', 'coord-worker-1', 'codex', 'coord-worker-1', app_model=role['model'])
                    old = teams.append_ledger_entry(sid, 'user', '上一轮')
                    teams.advance_worker_cursor(sid, '3-1', old)
                    seq = teams.append_ledger_entry(sid, 'user', '新一轮') if new_turn else old
                    result = team_orchestrator._execute_role_attempt(
                        self.board, sid, cfg, role, '继续', allow_delegation=True,
                        dynamic_controller=True, turn_start_seq=seq,
                        worker_executor=lambda *_: ('完成', 'fresh-' + sid), stop_event=Event())
                    self.assertEqual(result['reply_meta'].get('rotation_reason'),
                                     'coordinator_idle_cache_expired' if expected else None)

    def test_verification_failure_signals_propagate_from_result_and_reply_metadata(self):
        role = {'id': '2-1', 'action_mode': 'code', 'permission_mode': 'write'}
        for result in ({'verification_passed': False}, {'reply_meta': {'verification_passed': False}},
                       {'has_failure_signal': True}, {'reply_meta': {'has_failure_signal': True}},
                       {'worker_error': 'failed'}):
            payload = team_orchestrator._build_auto_chain_wave_payload(
                [(role, '', {}, dict(clean_reply='完成', **result), {})])[0]
            self.assertTrue(payload['has_failure_signal'])
        payload = team_orchestrator._build_auto_chain_wave_payload(
            [(role, '', {}, {'verification_passed': True, 'clean_reply': '完成'}, {})])[0]
        self.assertFalse(payload['has_failure_signal'])
        self.assertTrue(payload['verification_passed'])

    def test_omitted_level_code_defaults_medium_without_changing_research_or_explicit_effort(self):
        role = dict(id='2-1', level='2-1', host='codex', model='aiden_gw/gpt-6.1-sol', effort='high')
        route = team_orchestrator._apply_level_and_mode_routing
        self.assertEqual(route(role, action_mode='code')['effort'], 'medium')
        self.assertEqual(route(role, action_mode='research')['effort'], 'high')
        self.assertEqual(route(role, action_mode='code', effort_override='high')['effort'], 'high')
        self.assertEqual(role['effort'], 'high')

    def test_delegated_effort_escalates_only_for_risk_size_or_rework(self):
        role = dict(id='2-1', level='2-1', host='codex', model='aiden_gw/gpt-6.1-sol', effort='high')
        for scope, rework, sensitive, expected in ((['src/a.py'], False, False, 'medium'),
                    ([f'src/{n}.py' for n in range(5)], False, False, 'high'),
                    (['src/a.py'], True, False, 'high'), (['src/a.py'], False, True, 'high'),
                    ([f'tests/test_{n}.py' for n in range(5)], False, False, 'medium')):
            item = (role, '实现', False, None, False, None, {'scope': scope}, {'action_mode': 'code'})
            with patch.object(final_gate, 'has_high_risk_changed_files', return_value=False), \
                 patch.object(final_gate, 'has_sensitive_changes', return_value=sensitive), \
                 patch.object(team_orchestrator, '_apply_aiden_61_dynamic_route', side_effect=lambda r, **kw: r):
                actual = team_orchestrator._route_dynamic_delegation(item, '3-1', '2-2', is_rework=rework)
            self.assertEqual(actual['effort'], expected)

    def test_pregate_rejects_contradictions_not_pending_or_post_deploy_reports(self):
        issue = team_orchestrator._closing_deterministic_issue
        history = {'a': {'verdict': 'REVISE', 'reviewed_files': ['src/a.py']}}
        for text in ('审查已通过', '<tower-merge-to-main />', '<tower-deploy-after-merge>'):
            self.assertIsNone(issue(text, review_history=history))
        self.assertIsNone(issue('仍需修复审查打回', review_history=history))
        self.assertIsNone(issue('审查未通过', review_history=history))
        self.assertIsNone(issue('审查已通过', review_history={'a': {'verdict': 'SUPERSEDED'}}))
        for text in ('已部署并重启生效。', '主干已合回完成。', '部署完成。', '待合回，已部署生效。'):
            self.assertIsNotNone(issue(text, worktree_deploy_deferred=True))
            self.assertIsNone(issue(text, worktree_deploy_deferred=True, post_deploy_closeout=True))
        for text in ('待合回，等待部署。', '尚未生效。', '未合回、未部署。', '交付主干执行部署。'):
            self.assertIsNone(issue(text, worktree_deploy_deferred=True))

    def test_delivery_certificate_covers_current_tree_and_complete_production_scope(self):
        certify = team_orchestrator._delivery_has_current_clean_review
        history = {'a': {'verdict': 'PASS', 'verified_tree_sha': 'current', 'reviewed_files': ['src/a.py']}}
        with patch.object(team_orchestrator, '_receipts_have_clean_independent_review', return_value=True):
            self.assertTrue(certify([], {}, history, 'current', ['src/a.py']))
            self.assertFalse(certify([], {}, history, 'changed', ['src/a.py']))
            self.assertFalse(certify([], {}, history, 'current', ['src/a.py', 'src/b.py']))
            self.assertFalse(certify([], {}, {}, 'current', ['src/a.py']))
        with patch.object(team_orchestrator, '_receipts_have_clean_independent_review', return_value=False):
            self.assertFalse(certify([], {}, history, 'current', ['src/a.py']))

    def test_closing_audit_strips_stacked_trailing_delivery_controls(self):
        from itertools import permutations

        body = '隔离区验证已完成，现提交合回并等待主干部署。'
        controls = (
            '<tower-deploy-after-merge>执行本机 Tower 强制覆盖构建安装与重启生效，核验服务健康</tower-deploy-after-merge>',
            '<tower-merge-to-main />',
            '<tower-cancel-deploy-callback batch_seq="55" />',
        )
        for suffix in [(controls[0],), (controls[1], controls[2]), *permutations(controls)]:
            with self.subTest(suffix=suffix):
                draft = body + '\n' + '\n'.join(suffix)
                visible = team_orchestrator._strip_closing_delivery_controls(draft)
                self.assertEqual(visible, body)
                self.assertEqual(team_orchestrator._strip_closing_delivery_controls(visible), body)
                self.assertIsNone(team_orchestrator._closing_deterministic_issue(
                    draft, worktree_deploy_deferred=True))

    def test_closing_audit_keeps_visible_and_nontrailing_deployment_claims(self):
        control = '<tower-deploy-after-merge>本机 Tower 已重启生效</tower-deploy-after-merge>'
        expected = '隔离任务尚未结算部署，不得宣称已合回、部署或重启生效。'
        for draft in ('本机 Tower 已重启生效。\n' + control,
                      control + '\n隔离区验证完成。',
                      '隔离区验证完成。' + control):
            with self.subTest(draft=draft):
                self.assertEqual(team_orchestrator._closing_deterministic_issue(
                    draft, worktree_deploy_deferred=True), expected)
        self.assertEqual(team_orchestrator._strip_closing_delivery_controls(
            control + '\n隔离区验证完成。'), control + '\n隔离区验证完成。')

    def test_closing_review_claims_ignore_controls_but_preserve_delivery_detection(self):
        body = '隔离区验证完成。'
        control = '<tower-deploy-after-merge>审查通过，执行构建安装与重启生效</tower-deploy-after-merge>'
        draft = body + '\n' + control
        claims = team_orchestrator._closing_claims_review_pass
        self.assertFalse(claims(draft))
        self.assertTrue(claims('审查已通过。\n' + control))
        self.assertTrue(claims(control + '\n' + body))
        history = {'r': {'verdict': 'REVISE'}}
        issue = team_orchestrator._closing_deterministic_issue
        self.assertIsNone(issue(draft, review_history=history))
        self.assertIsNone(issue(draft, review_history=history, review_waived=True))
        self.assertIsNone(issue('审查已通过。\n' + control,
                                   review_history=history, review_waived=True))

    def test_revise_and_unreviewed_delivery_enter_light_semantic_gate(self):
        for tag in ('<tower-merge-to-main />', '<tower-deploy-after-merge>部署</tower-deploy-after-merge>'):
            for with_revise in (False, True):
                sid = 'pregate-light-' + str(with_revise) + str(len(tag))
                cfg = teams.validate_team_config(teams.tiered_dev_preset())
                teams.enable_team_session(sid, cfg, virtual_root=True)
                role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
                seq = teams.append_ledger_entry(sid, 'user', '交付')
                teams.append_ledger_entry(sid, 'role_reply', '改动完成', role_id='2-1', meta={
                    'is_coordinator': False, 'action_mode': 'code', 'permission_mode': 'write',
                    'changed_files': ['src/a.py']})
                if with_revise:
                    teams.update_team_state(sid, recent_review_history={'slice': {'verdict': 'REVISE'}})
                    teams.append_ledger_entry(sid, 'role_reply', '历史分片打回', role_id='2-2', meta={
                        'action_mode': 'review', 'verdict': 'REVISE', 'scope_paths': ['src/a.py']})
                result = {'clean_reply': '自测完成，待交付。' + tag, 'reply_meta': {}}
                with patch.object(final_gate, 'resolve_gate_target', return_value={
                        'host': 'codex', 'model': 'test', 'effort': 'medium'} ) as target, \
                     patch.object(final_gate, 'explain_gate_mode', return_value=('light', 'semantic')), \
                     patch.object(final_gate, 'evaluate', return_value={
                        'verdict': 'PASS', 'summary': '用户要求已完成'}) as evaluate:
                    audit = team_orchestrator._audit_closing_reply(
                        self.board, sid, cfg, role, result, cfg['final_gate'], str(self.workspace),
                        user_goal='交付', turn_user_text='交付', turn_start_seq=seq,
                        initial_workspace={}, round_number=1, stop_event=Event())
                self.assertEqual(audit['gate_verdict'], 'PASS')
                target.assert_called_once()
                evaluate.assert_called_once()
                self.assertEqual(evaluate.call_args.kwargs['gate_tier'], 'light')



class WorkspacePathGateTests(_IsolatedHealthTestCase):
    def _review(self, scopes):
        return {'seq': 2, 'role_id': 'reviewer', 'text': 'PASS', 'meta': {
            'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'PASS',
            'scope_paths': scopes,
        }}

    def test_turn_changed_files_normalizes_workspace_paths_and_scopes(self):
        alias = self.root / 'workspace-link'
        alias.symlink_to(self.workspace, target_is_directory=True)
        cwd = str(self.workspace)
        suffix = ' (已删除/还原)'
        raw = [str(self.workspace / 'src/a.py'), str(alias / 'src/a.py'),
               str(alias / 'src/b.py') + suffix, './web/theme.css', 'src\\c.py', '']
        entries = [{'seq': 2, 'entry_kind': 'role_reply', 'meta': {
            'action_mode': 'code', 'permission_mode': 'write',
            'changed_files': raw[:2], 'external_changed_files': raw[2:],
        }}]
        collect = team_orchestrator._turn_changed_files_since
        expected = ['src/a.py', 'src/b.py' + suffix, 'web/theme.css', 'src/c.py']
        with patch.object(teams, 'list_ledger_entries', return_value=entries):
            self.assertEqual(collect('root', 1, cwd=cwd), expected)
            for scope, matching in (
                (self.workspace / 'src/a.py', ['src/a.py']),
                (alias / 'src/b.py', ['src/b.py' + suffix]),
                (self.workspace / 'src', [expected[0], expected[1], expected[3]]),
                (alias / 'src', [expected[0], expected[1], expected[3]]),
                (self.workspace, expected), (alias, expected),
                (self.workspace / 'missing.py', []),
            ):
                with self.subTest(scope=scope):
                    self.assertEqual(collect('root', 1, cwd=cwd,
                        scope_paths=[str(scope)], fallback=False), matching)
            self.assertEqual(collect('root', 1, cwd=None), raw[3:-1])
            self.assertEqual(collect('root', 1, cwd=None, scope_paths=[raw[0]], fallback=False), [])
            external = '/projects/repo/src/a.py'
            entries[0]['meta']['external_changed_files'].append(external)
            self.assertEqual(collect('root', 1, cwd=None), [*raw[3:-1], external])
            for scope in (external, '/projects/repo/src'):
                with self.subTest(external_scope=scope):
                    self.assertEqual(collect('root', 1, cwd=None,
                        scope_paths=[scope], fallback=False), [external])

    def test_all_green_closing_normalizes_re_review_and_keeps_legacy_behavior(self):
        cwd = str(self.workspace)
        roles = {'coder': {'permission_mode': 'write'},
                 'reviewer': {'permission_mode': 'read_only', 'review_gate': True}}
        changed = str(self.workspace / 'src/a.py')
        write = {'seq': 1, 'role_id': 'coder', 'text': '完成', 'meta': {
            'action_mode': 'code', 'permission_mode': 'write', 'step_status': 'ok',
            'external_changed_files': [changed],
        }}
        old = {'seq': 2, 'role_id': 'reviewer', 'text': 'REVISE', 'meta': {
            'action_mode': 'review', 'permission_mode': 'read_only',
            'verdict': 'REVISE', 'scope_paths': [changed],
        }}
        review = self._review(['src/a.py'])
        review['seq'] = 3
        certify = team_orchestrator._coordinator_closing_is_all_green
        self.assertTrue(certify([write, old, review], roles, [changed], cwd=cwd))
        self.assertFalse(certify([write, old, review], roles, [changed]))
        self.assertTrue(certify([write, review], roles, [changed]))
        self.assertFalse(certify([write, old], roles, [changed], cwd=cwd))
        self.assertFalse(certify([write, old, self._review(['src/b.py'])],
                                 roles, [changed], cwd=cwd))
        for extra in ({'worker_error': 'error'}, {'canceled_by_coordinator': True},
                      {'step_status': 'canceled'}, {'merge_conflicts': ['src/a.py']},
                      {'self_review_blocked': True}, {'step_status': 'waiting'},
                      {'action_mode': 'plan'}):
            with self.subTest(extra=extra):
                bad = dict(old, meta=dict(old['meta'], **extra))
                self.assertFalse(certify([write, bad, review], roles, [changed], cwd=cwd))

    def test_delivery_certificate_canonicalizes_workspace_aliases_and_deletions(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.workspace, target_is_directory=True)
        cwd = str(self.workspace)
        receipts = [self._review(['src'])]
        certify = team_orchestrator._delivery_has_current_clean_review
        spellings = ['src/a.py', './src/a.py', str(self.workspace / 'src/a.py'),
                     str(alias / 'src/a.py'), 'src\\a.py', 'src/a.py (已删除/还原)']
        for review_path in spellings:
            history = {'r': {'verdict': 'PASS', 'verified_tree_sha': 'current', 'reviewed_files': [review_path]}}
            for changed in spellings:
                with self.subTest(review=review_path, changed=changed):
                    self.assertTrue(certify(receipts, {}, history, 'current', [changed], cwd=cwd))
            self.assertFalse(certify(receipts, {}, history, 'new-tree', spellings, cwd=cwd))
            self.assertFalse(certify(receipts, {}, history, 'current', ['src/ab.py'], cwd=cwd))
        for full in ['.', cwd, str(alias), '*', '**']:
            history = {'r': {'verdict': 'CLEAN', 'verified_tree_sha': 'current', 'reviewed_files': [full]}}
            self.assertTrue(certify(receipts, {}, history, 'current', spellings, cwd=cwd))
            self.assertTrue(certify(receipts, {}, history, 'current', [cwd], cwd=cwd))
            self.assertTrue(certify(receipts, {}, history, 'current', ['.'], cwd=cwd))
            self.assertFalse(certify(receipts, {}, history, 'current', [str(self.root / 'external/a.py')], cwd=cwd))
        history = {'r': {'verdict': 'PASS', 'verified_tree_sha': 'current', 'reviewed_files': ['src']}}
        self.assertFalse(certify(receipts, {}, history, 'current', [cwd], cwd=cwd))
        self.assertFalse(certify(receipts, {}, history, 'current', ['src/a.py', cwd], cwd=cwd))
        self.assertFalse(certify(receipts, {}, history, 'current', ['.', 'src/a.py'], cwd=cwd))
        self.assertFalse(certify(receipts, {}, {}, 'current', [cwd], cwd=cwd))

    def test_delivery_external_scope_requires_matching_external_review(self):
        external = str(self.root / 'other/a.py')
        alias = self.root / 'other-link'
        (self.root / 'other').mkdir()
        alias.symlink_to(self.root / 'other', target_is_directory=True)
        history = {'r': {'verdict': 'PASS', 'verified_tree_sha': 'current',
                         'reviewed_files': [str(alias)]}}
        self.assertTrue(team_orchestrator._delivery_has_current_clean_review(
            [self._review([str(alias)])], {}, history, 'current', [external], cwd=str(self.workspace)))
        self.assertFalse(team_orchestrator._path_covered_by_scopes(external, ['.']))
        self.assertTrue(team_orchestrator._path_covered_by_scopes(external, ['.'], allow_dot_for_external=True))

    def test_worktree_closing_delivery_is_not_rejected_for_absolute_receipt_paths(self):
        cwd = self.workspace / 'permission-checkout'
        cwd.mkdir()
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        for tag in ('<tower-merge-to-main />', '<tower-deploy-after-merge>'):
            sid = 'canonical-delivery-' + str(len(tag))
            teams.enable_team_session(sid, cfg, virtual_root=True)
            seq = teams.append_ledger_entry(sid, 'user', '交付')
            teams.append_ledger_entry(sid, 'role_reply', '改动完成', role_id='2-1', meta={
                'is_coordinator': False, 'action_mode': 'code', 'permission_mode': 'write',
                'step_status': 'ok', 'changed_files': ['src/a.py'],
                'external_changed_files': [str(cwd / 'src/a.py'), str(cwd / 'web/theme.css')],
                'commit_deltas': [{'sha': 'commit', 'files': ['src/a.py'], 'worktree': str(cwd)}],
            })
            teams.append_ledger_entry(sid, 'role_reply', 'PASS', role_id='2-2', meta={
                'is_coordinator': False, 'action_mode': 'review', 'permission_mode': 'read_only',
                'step_status': 'ok', 'verdict': 'PASS', 'scope_paths': ['src/a.py'],
                'verified_tree_sha': 'current',
            })
            teams.update_team_state(sid, recent_review_history={'r': {
                'verdict': 'PASS', 'verified_tree_sha': 'current', 'reviewed_files': ['src/a.py'],
            }})
            result = {'clean_reply': '等待主干处理。' + tag, 'reply_meta': {}}
            checkout = dict(managed_by_tower=True, worktree_path=str(cwd), repo_root=str(self.root / 'main'))
            with patch('tatai.web.handlers.worktree.bound_worktree', return_value=checkout), \
                 patch('tatai.web.handlers.worktree.is_authorized_deploy_continue_handoff', return_value=False), \
                 patch.object(team_orchestrator, '_git_head_sha', return_value='head'), \
                 patch.object(team_orchestrator, '_goal_tree_fingerprint', return_value='current'), \
                 patch.object(team_orchestrator.goal_ledger, 'mark_passed_items_stale'), \
                 patch.object(final_gate, 'explain_gate_mode', return_value=('light', 'test')), \
                 patch.object(final_gate, 'evaluate', return_value={'verdict': 'PASS', 'summary': '通过',
                     'hard_issues': [], 'item_updates': []}) as evaluate:
                audit = team_orchestrator._audit_closing_reply(
                    self.board, sid, cfg, role, result, cfg['final_gate'], str(cwd),
                    user_goal='交付', turn_user_text='交付', turn_start_seq=seq,
                    initial_workspace={}, round_number=1, stop_event=Event())
            self.assertEqual(audit['gate_verdict'], 'PASS')
            kwargs = evaluate.call_args.kwargs
            self.assertEqual(kwargs['changed_files'], ['src/a.py', 'web/theme.css'])
            self.assertEqual(kwargs['receipts'][0]['changed_files'], ['src/a.py', 'web/theme.css'])
            self.assertFalse(final_gate.has_sensitive_changes(kwargs['changed_files']))
            self.assertEqual(team_orchestrator._write_receipt_files({
                'role_id': '2-1', 'meta': {'external_changed_files': [str(cwd / 'web/theme.css')]},
            }, {}, cwd=str(cwd)), (True, False, ['web/theme.css']))



class ReviewWaiverClosureTests(_IsolatedHealthTestCase):
    def _git(self, *args):
        import subprocess
        return subprocess.run(['git', *args], cwd=self.workspace, check=True,
                              capture_output=True, text=True).stdout.strip()

    def _repo(self):
        self._git('init')
        self._git('config', 'user.email', 'test@example.invalid')
        self._git('config', 'user.name', 'Test')
        (self.workspace / 'src').mkdir()
        (self.workspace / 'tests').mkdir()
        (self.workspace / 'src/a.py').write_text('a=1')
        (self.workspace / 'src/b.py').write_text('b=1')
        (self.workspace / 'tests/test_a.py').write_text('test=1')
        self._git('add', '.')
        self._git('commit', '-m', 'baseline')

    def test_review_certificates_survive_commit_and_test_only_edits_not_production_edits(self):
        self._repo()
        (self.workspace / 'src/a.py').write_text('a=2')
        history = {}
        for key, scope in [('a', ['src/a.py']), ('b', ['src/b.py'])]:
            team_orchestrator._record_review_history_entry(history, key,
                {'seq': 3, 'verdict': 'PASS'}, {'id': '2-2'}, cwd=str(self.workspace), scope_paths=scope)
        def certify(paths, verified=True):
            with patch.object(team_orchestrator, '_receipts_have_clean_independent_review', return_value=True), \
                 patch.object(team_orchestrator, '_receipts_have_passing_verification', return_value=verified):
                return team_orchestrator._delivery_has_current_clean_review([], {}, history, 'different', paths,
                    cwd=str(self.workspace),
                    current_content_tree=review_guard.capture_worktree_snapshot_tree(str(self.workspace)),
                    current_file_hashes=team_orchestrator._hash_paths_for_review(str(self.workspace), paths))
        absolute = [str(self.workspace / 'src/a.py'), 'src/b.py']
        self.assertTrue(certify(absolute))
        self._git('add', '.'); self._git('commit', '-m', 'unchanged content')
        self.assertTrue(certify(absolute))
        (self.workspace / 'tests/test_a.py').write_text('test=2')
        self.assertTrue(certify(absolute))
        self.assertFalse(certify(absolute, verified=False))
        (self.workspace / 'src/a.py').write_text('a=3')
        self.assertFalse(certify(absolute))
        self.assertFalse(certify(['src/missing.py']))

    def test_whole_tree_certificate_and_negative_verdict_clear_authentication(self):
        self._repo()
        for scope in (None, ['.']):
            history = {}
            team_orchestrator._record_review_history_entry(history, 'all', {'seq': 1, 'verdict': 'CLEAN'},
                {'id': '2-2'}, cwd=str(self.workspace), scope_paths=scope)
            entry = history['all']
            self.assertTrue(entry['covers_all_files'])
            self.assertEqual(entry['verified_file_hashes'], {})
            self.assertTrue(team_orchestrator._delivery_has_current_clean_review([], {}, history, '',
                ['src/a.py', 'src/b.py'], current_content_tree=entry['verified_content_tree_sha']))
            team_orchestrator._record_review_history_entry(history, 'all', {'seq': 2, 'verdict': 'REVISE'},
                {'id': '2-2'}, cwd=str(self.workspace), scope_paths=scope)
            self.assertFalse(history['all']['covers_all_files'])
            self.assertEqual(history['all']['verified_file_hashes'], {})
            self.assertEqual(history['all']['verified_content_tree_sha'], '')

    def test_paths_deletion_and_persistence_capacity(self):
        normalize = team_orchestrator._normalize_attributed_file_paths
        suffix = team_orchestrator._DELETION_SUFFIX
        self.assertEqual(normalize([str(self.workspace / 'src/a.py') + suffix], str(self.workspace)),
                         ['src/a.py' + suffix])
        self.assertEqual(normalize(['/outside/a.py'], str(self.workspace)), ['/outside/a.py'])
        with patch.object(teams, 'update_team_state') as update:
            team_orchestrator._persist_recent_review_history('sid',
                {str(n): {'last_review_seq': n} for n in range(30)})
        recent = update.call_args.kwargs['recent_review_history']
        self.assertEqual(len(recent), 24)
        self.assertIn('29', recent)
        self.assertNotIn('0', recent)

    def test_authoritative_waiver_strict_freshness_context_and_later_refusal(self):
        waived = team_orchestrator._user_waived_review_gate
        card = {'seq': 5, 'qa_pairs': [{'question': '是否豁免本轮审查门禁并直接合回上线？',
                                      'answer': '同意豁免，直接合回上线'}]}
        self.assertTrue(waived([card], min_seq=5))
        self.assertFalse(waived([card], min_seq=6))
        self.assertTrue(waived([], turn_user_text='本轮审查豁免，直接交付'))
        self.assertTrue(waived([], turn_user_text='本轮不需要审查，直接交付'))
        for answer in ('不豁免', '拒绝豁免', '暂缓，继续审查', '需要补审', '不同意豁免'):
            later = {'seq': 6, 'qa_pairs': [{'question': '是否豁免审查？', 'answer': answer}]}
            self.assertFalse(waived([later, card], min_seq=5), answer)
        self.assertFalse(waived([{'seq': 5, 'qa_pairs': [{'question': '是否安装？', 'answer': '同意'}]}]))
        self.assertFalse(waived([{'seq': 5, 'text': '豁免端侧抓包，直接结单'}]))
        self.assertFalse(waived([{'seq': 5, 'qa_pairs': [{'question': '是否豁免审查？',
                                                       'answer': '先给我解释'}]}]))

    def _closing(self, *, answer='同意豁免本轮审查，直接合回上线', draft=None,
                 newer_write=False, revise=False, direct=False):
        sid = 'waiver-closure'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(sid, cfg, virtual_root=True)
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        seq = teams.append_ledger_entry(sid, 'user', '交付')
        teams.append_ledger_entry(sid, 'role_reply', '修改完成', role_id='2-1', meta={
            'is_coordinator': False, 'action_mode': 'code', 'permission_mode': 'write',
            'external_changed_files': [str(self.workspace / 'src/a.py')]})
        if direct:
            seq = teams.append_ledger_entry(sid, 'user', answer)
        else:
            teams.append_ledger_entry(sid, 'user_confirmation', answer, meta={
                'source': 'feishu', 'qa_pairs': [{'question': '是否豁免本轮审查？', 'answer': answer}]})
        if newer_write:
            teams.append_ledger_entry(sid, 'role_reply', '再次改动', role_id='2-1', meta={
                'is_coordinator': False, 'action_mode': 'code', 'permission_mode': 'write',
                'changed_files': ['src/a.py']})
        teams.update_team_state(sid, async_review_state={'status': 'blocked', 'turn_seq': seq})
        teams.append_ledger_entry(sid, 'system', '审查告警', meta={
            'kind': 'async_review_alert', 'alert_id': 'waiver-alert', 'severity': 'P1', 'status': 'open'})
        result = {'clean_reply': draft or '已按用户确认豁免审查，改动完成。<tower-merge-to-main />', 'reply_meta': {}}
        with patch.object(final_gate, 'resolve_gate_target') as target, \
             patch.object(final_gate, 'evaluate') as evaluate, \
             patch.object(team_orchestrator, '_cancel_async_code_review'):
            audit = team_orchestrator._audit_closing_reply(self.board, sid, cfg, role, result,
                cfg['final_gate'], str(self.workspace), user_goal='交付',
                turn_user_text=answer if direct else '交付', turn_start_seq=seq,
                initial_workspace={}, round_number=1, stop_event=Event(), deterministic_only=True,
                review_history={'r': {'verdict': 'REVISE'}} if revise else {})
            target.assert_not_called(); evaluate.assert_not_called()
        return sid, seq, result, audit

    def test_real_waiver_card_honest_revise_delivery_and_async_alert_dismissal(self):
        sid, seq, result, audit = self._closing(revise=True)
        self.assertIsNone(audit)
        self.assertTrue(result['reply_meta']['review_gate_waived_by_user'])
        state = teams.get_team_session(sid)['state']
        self.assertEqual(state['async_review_state']['status'], 'dismissed')
        alerts = [e for e in teams.list_ledger_entries(sid) if e['meta'].get('kind') == 'async_review_alert']
        self.assertEqual(alerts[0]['meta']['status'], 'dismissed')
        with patch('tatai.core.async_code_review.capture_diff_snapshot') as capture:
            sig = team_orchestrator._maybe_schedule_async_code_review(self.board, sid,
                team_cfg={}, roles_by_id={}, current_role={'id': '3-1'}, closing_result=result,
                cwd=str(self.workspace), turn_start_seq=seq, turn_start_head='', user_goal='交付', prev_sig='old')
        self.assertEqual(sig, 'old'); capture.assert_not_called()

    def test_review_claim_does_not_trigger_retired_sync_gate(self):
        *_, audit = self._closing(revise=True, draft='审查已通过。<tower-merge-to-main />')
        self.assertIsNone(audit)

    def test_stale_and_refused_waiver_rejected_and_direct_waiver_accepted(self):
        for options in ({'newer_write': True}, {'answer': '不豁免，继续审查'}, {'answer': '先给我解释'}):
            with self.subTest(options=options):
                *_, audit = self._closing(**options)
                self.assertIsNone(audit)
        *_, result, audit = self._closing(direct=True)
        self.assertIsNone(audit)
        self.assertTrue(result['reply_meta']['review_gate_waived_by_user'])

    def test_audit_merges_memory_certificates_for_absolute_parallel_changes(self):
        self._repo()
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        sid = 'parallel-reviewed-delivery'
        teams.enable_team_session(sid, cfg, virtual_root=True)
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        start = teams.append_ledger_entry(sid, 'user', '交付')
        teams.append_ledger_entry(sid, 'role_reply', '代码完成', role_id='2-1', meta={
            'is_coordinator': False, 'action_mode': 'code', 'permission_mode': 'write',
            'external_changed_files': [str(self.workspace / 'src/a.py'), str(self.workspace / 'src/b.py')]})
        history = {}
        team_orchestrator._record_review_history_entry(history, 'all', {'seq': 3, 'verdict': 'PASS'},
            {'id': '2-2'}, cwd=str(self.workspace))
        result = {'clean_reply': '按审查结果交付。<tower-merge-to-main />', 'reply_meta': {}}
        audit = team_orchestrator._audit_closing_reply(self.board, sid, cfg, role, result,
            cfg['final_gate'], str(self.workspace), user_goal='交付', turn_user_text='交付',
            turn_start_seq=start, initial_workspace={}, round_number=1, stop_event=Event(),
            deterministic_only=True, review_history=history)
        self.assertIsNone(audit)
        (self.workspace / 'src/b.py').write_text('b=2')
        audit = team_orchestrator._audit_closing_reply(self.board, sid, cfg, role, result,
            cfg['final_gate'], str(self.workspace), user_goal='交付', turn_user_text='交付',
            turn_start_seq=start, initial_workspace={}, round_number=1, stop_event=Event(),
            deterministic_only=True, review_history=history)
        self.assertIsNone(audit)

    def test_later_refusal_overrides_direct_turn_waiver_and_unrelated_ack_does_not(self):
        waive = team_orchestrator._user_waived_review_gate
        self.assertFalse(waive([{'seq': 9, 'text': '不要跳过审查'}],
                              turn_user_text='豁免审查直接交付', min_seq=8))
        self.assertTrue(waive([{'seq': 9, 'text': '今天先不安装'}],
                             turn_user_text='豁免审查直接交付', min_seq=8))

    def test_whole_tree_review_persists_no_hashes_and_compares_only_requested_tree_entries(self):
        self._repo()
        history = {}
        with patch.object(team_orchestrator, '_hash_paths_for_review') as hashes:
            team_orchestrator._record_review_history_entry(history, 'all', {'seq': 3, 'verdict': 'PASS'},
                {'id': '2-2'}, cwd=str(self.workspace), scope_paths=['.'], reviewed_files=['src/a.py'])
            hashes.assert_not_called()
        self.assertEqual(history['all']['verified_file_hashes'], {})
        with patch.object(team_orchestrator.subprocess, 'run') as run:
            self.assertEqual(team_orchestrator._hash_paths_for_review(str(self.workspace), None), {})
            run.assert_not_called()
        (self.workspace / 'tests/test_a.py').write_text('test=2')
        def certify(verified=True, failure=False):
            with patch.object(team_orchestrator, '_receipts_have_passing_verification', return_value=verified), \
                 patch.object(team_orchestrator, '_receipts_have_unresolved_failure_signal', return_value=failure), \
                 patch.object(team_orchestrator, '_review_tree_file_entries',
                              wraps=team_orchestrator._review_tree_file_entries) as tree:
                result = team_orchestrator._delivery_has_current_clean_review([], {}, history, '',
                    ['src/a.py', 'src/b.py'], cwd=str(self.workspace),
                    current_content_tree=review_guard.capture_worktree_snapshot_tree(str(self.workspace)))
                self.assertEqual(tree.call_count, 2)
                self.assertTrue(all(c.args[2] == ['src/a.py', 'src/b.py'] for c in tree.call_args_list))
                return result
        self.assertTrue(certify())
        self.assertFalse(certify(verified=False))
        self.assertFalse(certify(failure=True))
        (self.workspace / 'src/b.py').write_text('b=2')
        self.assertFalse(certify())
        (self.workspace / 'src/b.py').write_text('b=1')
        (self.workspace / 'src/a.py').chmod(0o755)
        self.assertFalse(certify())

    def test_hash_fallback_rejects_unresolved_failure_despite_passing_verification(self):
        history = {'a': {'verdict': 'PASS', 'reviewed_files': ['src/a.py'],
                         'verified_file_hashes': {'src/a.py': 'same'}}}
        for failed in (True, False):
            with patch.object(team_orchestrator, '_receipts_have_passing_verification', return_value=True), \
                 patch.object(team_orchestrator, '_receipts_have_unresolved_failure_signal', return_value=failed):
                self.assertEqual(team_orchestrator._delivery_has_current_clean_review([], {}, history, '',
                    ['src/a.py'], current_file_hashes={'src/a.py': 'same'}), not failed)

    def test_whole_tree_pass_with_explicit_reviewed_files_closes_older_revise(self):
        for scope in (None, ['.']):
            history = {'old': {'verdict': 'REVISE', 'reviewed_files': ['src/b.py'],
                               'unresolved_files': ['src/b.py']}}
            team_orchestrator._record_review_history_entry(history, 'new', {'seq': 3, 'verdict': 'PASS'},
                {'id': '2-2'}, scope_paths=scope, reviewed_files=['src/a.py'])
            self.assertEqual(history['old']['verdict'], 'SUPERSEDED')
            self.assertEqual(history['old']['unresolved_files'], [])
        history = {'old': {'verdict': 'REVISE', 'reviewed_files': ['src/b.py']}}
        team_orchestrator._record_review_history_entry(history, 'new', {'seq': 3, 'verdict': 'PASS'},
            {'id': '2-2'}, scope_paths=['src/a.py'])
        self.assertEqual(history['old']['verdict'], 'REVISE')

    def test_waiver_rejects_reviewers_negative_and_nonimperative_examples(self):
        waive = team_orchestrator._user_waived_review_gate
        negative = ('不要直接合回，等审查通过再说', '不同意，不要直接合回',
            '别直接交付，审查还没过', '不能免审，走审查流程', '不要免审', '不准豁免审查',
            '严禁跳过审查', '禁止直接部署，先审查', '不允许跳过', '不豁免', '不同意', '不',
            '不用改前端，查下审查为什么没过', '不需要改测试，等审查结果', '不用改前端，审查照常进行',
            '不需要改测试，审查正常走',
            '解决这个问题，审查的豁免弹窗我点了之后没用', '审查的豁免弹窗没用',
            '审查豁免逻辑有问题', '能否豁免审查？')
        for text in negative:
            with self.subTest(text=text):
                self.assertFalse(waive([], turn_user_text=text))
                self.assertFalse(waive([{'seq': 5, 'qa_pairs': [
                    {'question': '是否豁免本轮审查？', 'answer': text}]}]))
        for text in ('无需再做独立代码审查，直接交付', '不需要审查', '不用跑审查',
                     '不必走门禁', '豁免本轮审查', '本轮审查豁免，直接交付'):
            self.assertTrue(waive([], turn_user_text=text), text)
        for text in ('不', '不同意', '不要直接合回，等审查通过', '不能免审'):
            self.assertFalse(waive([{'seq': 6, 'qa_pairs': [
                {'question': '是否豁免审查？', 'answer': text}]}], turn_user_text='豁免审查', min_seq=5))

    def test_audit_passes_normalized_cross_turn_receipts_to_delivery_certificate(self):
        sid = 'cross-turn-normalized-certificate'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(sid, cfg, virtual_root=True)
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        old = teams.append_ledger_entry(sid, 'role_reply', '验证通过', role_id='2-1', meta={
            'is_coordinator': False, 'action_mode': 'code', 'permission_mode': 'write',
            'external_changed_files': [str(self.workspace / 'tests/test_a.py')]})
        start = teams.append_ledger_entry(sid, 'user', '交付')
        teams.append_ledger_entry(sid, 'role_reply', '代码完成', role_id='2-1', meta={
            'is_coordinator': False, 'action_mode': 'code', 'permission_mode': 'write',
            'external_changed_files': [str(self.workspace / 'src/a.py')]})
        result = {'clean_reply': '<tower-merge-to-main />', 'reply_meta': {}}
        with patch.object(team_orchestrator, '_delivery_has_current_clean_review', return_value=True) as certify:
            self.assertIsNone(team_orchestrator._audit_closing_reply(self.board, sid, cfg, role, result,
                cfg['final_gate'], str(self.workspace), user_goal='交付', turn_user_text='交付',
                turn_start_seq=start, initial_workspace={}, round_number=1, stop_event=Event(),
                deterministic_only=True))
        certify.assert_not_called()  # Sync review certificates are no longer a delivery prerequisite.

    def _review_row(self, seq, verdict, scope=None, label='', text=None):
        return {'seq': seq, 'entry_kind': 'role_reply', 'role_id': '2-2',
                'text': text or ('审查打回' if verdict == 'REVISE' else '正式闭合此前全部审查打回项，历史打回保持闭合。'),
                'meta': {'verdict': verdict, 'action_mode': 'review', 'permission_mode': 'read_only',
                         'scope_paths': scope or [], 'slice_label': label}}

    def test_structured_review_pass_wins_over_historical_findings_but_not_hard_failures(self):
        clean = team_orchestrator._review_entry_is_clean
        for verdict in ('PASS', 'CLEAN'):
            row = self._review_row(3, verdict)
            self.assertTrue(clean(row))
            for key, value in (('worker_error', 'failed'), ('step_status', 'failed'),
                               ('step_status', 'blocked'), ('verdict', 'REVISE')):
                bad = dict(row, meta={**row['meta'], key: value})
                self.assertFalse(clean(bad))
            self.assertFalse(clean(dict(row, text='')))
            for verdict_tag in ('REVISE', 'FAIL', 'REJECT'):
                self.assertFalse(clean(dict(row, text=row['text'] +
                    '<tower-verdict status="' + verdict_tag + '" />')))
        for text in ('正式闭合此前全部审查打回项', '历史打回已闭合', '历史打回保持闭合',
                     '已修复此前打回问题', '打回项均已解决'):
            row = self._review_row(3, '', text=text)
            self.assertTrue(clean(row), text)
        self.assertFalse(clean(self._review_row(3, '', text='仍有打回问题，必须修复')))

    def test_unstructured_review_closure_preserves_negative_findings(self):
        clean = team_orchestrator._review_entry_is_clean
        for text in ('打回问题未解决', '打回项尚未闭合', '未闭合此前审查打回',
                     '尚未解决打回问题', '打回未修复', '没有解决打回问题',
                     '无法修复打回项', '未能关闭打回项', '闭合尚未修复的打回项'):
            with self.subTest(text=text):
                self.assertFalse(clean(self._review_row(3, '', text=text)))
        for text in ('正式闭合此前全部审查打回项', '历史打回保持闭合',
                     '弹窗测试兼容性打回已闭合', '打回项均已修复'):
            with self.subTest(text=text):
                self.assertTrue(clean(self._review_row(3, '', text=text)))

    def test_unstructured_review_parses_verdict_from_original_text(self):
        row = self._review_row(3, '', text='正式闭合此前全部审查打回项')
        with patch.object(teams, 'parse_verdict', return_value=('REVISE', {})) as parse:
            self.assertFalse(team_orchestrator._review_entry_is_clean(row))
        parse.assert_called_once_with(row['text'], default=None)

    def test_absolute_revise_and_named_whole_tree_pass_close_with_cwd(self):
        review = self._review_row
        absolute = str(self.workspace / 'src/a.py')
        revise = review(2, 'REVISE', [absolute], 'slice-a')
        for scope, label in ((['src/a.py'], 'relative'), (None, '全量集中独立复审'),
                             (['.'], 'whole'), (['*'], 'whole')):
            rows = [revise, review(3, 'PASS', scope, label)]
            with self.subTest(scope=scope):
                self.assertTrue(team_orchestrator._receipts_have_clean_independent_review(
                    rows, {}, cwd=str(self.workspace)))
                self.assertFalse(team_orchestrator._receipts_have_unresolved_failure_signal(
                    rows, cwd=str(self.workspace)))
                self.assertEqual(team_orchestrator._superseded_review_seqs(
                    rows, {}, 0, cwd=str(self.workspace)), {2})
        self.assertFalse(team_orchestrator._receipts_have_clean_independent_review(
            [revise, review(3, 'PASS', ['src/b.py'])], {}, cwd=str(self.workspace)))
        # Unscoped labelled findings keep slice isolation unless an explicit full-tree review follows.
        revise = review(2, 'REVISE', label='slice-a')
        for scope, label, expected in ((None, 'slice-b', False), (None, 'slice-a', True),
                                      (['src/a.py'], 'slice-a', False), (['.'], 'slice-b', True),
                                      (['*'], 'slice-b', True), (None, '', True)):
            self.assertEqual(team_orchestrator._receipts_have_clean_independent_review(
                [revise, review(3, 'PASS', scope, label)], {}, cwd=str(self.workspace)), expected)

    def test_historical_pass_and_named_full_review_end_to_end_delivery(self):
        self._repo()
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        for scope, label in ((['src/a.py'], 'slice-a'), (None, '全量集中独立复审'), (['.'], 'whole')):
            sid = 'historical-review-' + str(scope)
            teams.enable_team_session(sid, cfg, virtual_root=True)
            role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
            start = teams.append_ledger_entry(sid, 'user', '交付')
            teams.append_ledger_entry(sid, 'role_reply', '代码完成', role_id='2-1', meta={
                'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['src/a.py']})
            for row in (self._review_row(0, 'REVISE', [str(self.workspace / 'src/a.py')], 'slice-a'),
                        self._review_row(0, 'PASS', scope, label)):
                teams.append_ledger_entry(sid, 'role_reply', row['text'], role_id='2-2', meta=row['meta'])
            history = {}
            team_orchestrator._record_review_history_entry(history, 'new', {'seq': 5, 'verdict': 'PASS'},
                {'id': '2-2'}, cwd=str(self.workspace), scope_paths=scope)
            result = {'clean_reply': '审查已通过。<tower-merge-to-main />', 'reply_meta': {}}
            audit = team_orchestrator._audit_closing_reply(self.board, sid, cfg, role, result,
                cfg['final_gate'], str(self.workspace), user_goal='交付', turn_user_text='交付',
                turn_start_seq=start, initial_workspace={}, round_number=1, stop_event=Event(),
                deterministic_only=True, review_history=history)
            self.assertIsNone(audit, scope)

    def test_heterogeneous_review_normalizes_writer_and_review_scope_paths(self):
        rows = [{'seq': 1, 'role_id': '2-1', 'text': '修改完成', 'meta': {
            'action_mode': 'code', 'permission_mode': 'write', 'model': 'writer', 'host': 'codex',
            'changed_files': [str(self.workspace / 'src/a.py')] }},
            self._review_row(2, 'REVISE', [str(self.workspace / 'src/a.py')]),
            self._review_row(3, 'PASS', ['src/a.py'])]
        rows[-1]['meta'].update(model='reviewer', host='claude')
        with patch.object(team_orchestrator.team_policy, 'is_heterogeneous_pair', return_value=True):
            self.assertTrue(team_orchestrator._receipts_have_clean_heterogeneous_review(
                rows, {}, cwd=str(self.workspace)))
            rows[-1]['meta']['scope_paths'] = ['src/b.py']
            self.assertFalse(team_orchestrator._receipts_have_clean_heterogeneous_review(
                rows, {}, cwd=str(self.workspace)))

    def test_no_additional_review_waiver_vs_positive_review_requirement(self):
        waive = team_orchestrator._user_waived_review_gate
        for text in ('不用补审，直接合回', '无需补审，直接交付', '不补审，直接合回',
                     '直接上线（不补审）', '不必补审', '免于补审'):
            self.assertTrue(waive([], turn_user_text=text), text)
            self.assertTrue(waive([{'seq': 3, 'qa_pairs': [
                {'question': '是否豁免本轮审查？', 'answer': text}]}]), text)
        for text in ('需要补审', '先补审', '暂缓，补审', '不豁免，补审', '不用补审？',
                     '不要跳过审查，补审后交付'):
            self.assertFalse(waive([], turn_user_text=text), text)
            self.assertFalse(waive([{'seq': 3, 'qa_pairs': [
                {'question': '是否豁免本轮审查？', 'answer': text}]}]), text)
        *_, result, audit = self._closing(answer='不用补审，直接合回', revise=True)
        self.assertIsNone(audit)
        self.assertTrue(result['reply_meta']['review_gate_waived_by_user'])

    def test_conditional_future_deployment_and_waived_revise_truth(self):
        issue = team_orchestrator._closing_deterministic_issue
        for text in ('合回上线（生效后自动补齐验收）。', '部署完成后再验证。', '重启后确认生效。'):
            self.assertIsNone(issue(text, worktree_deploy_deferred=True))
        history = {'r': {'verdict': 'REVISE'}}
        self.assertIsNone(issue('已豁免审查。<tower-merge-to-main />', review_history=history, review_waived=True))
        self.assertIsNone(issue('审查已通过', review_history=history, review_waived=True))

class DeterministicStopLossTests(_IsolatedHealthTestCase):
    def test_deployment_claim_scope_and_quoted_history(self):
        issue = team_orchestrator._closing_deterministic_issue
        for text in ('已部署并重启生效。', '主干已合回完成。', '部署完成。', '待合回，已部署生效。'):
            with self.subTest(text=text):
                self.assertIsNone(issue(text, worktree_deploy_deferred=True, has_code_changes=False))
                self.assertIsNotNone(issue(text, worktree_deploy_deferred=True, has_code_changes=True))
                self.assertIsNotNone(issue(text + '<tower-merge-to-main />',
                    worktree_deploy_deferred=True, has_code_changes=False))
        for text in ('```text\n已部署生效\n```', '`已部署生效`', '「已部署生效」', '“已合回主干”',
                     '前序已部署生效。', '第 54 批已部署生效。', '1.1.182 版已部署生效。',
                     '刚才已部署生效。', '昨晚已合回主干。', '部署完成后再核验。'):
            self.assertIsNone(issue(text, worktree_deploy_deferred=True, has_code_changes=True), text)
        self.assertIsNone(issue('已部署生效', worktree_deploy_deferred=True,
            post_deploy_closeout=True, has_code_changes=True))

    def test_receipt_fallback_requires_fresh_complete_clean_independent_review(self):
        def review(seq, scopes, verdict='PASS'):
            return {'seq': seq, 'entry_kind': 'role_reply', 'role_id': '2-2', 'text': '审查通过',
                'meta': {'verdict': verdict, 'action_mode': 'review', 'permission_mode': 'read_only',
                         'scope_paths': scopes, 'slice_label': '独立核验'}}
        write = {'seq': 2, 'entry_kind': 'role_reply', 'role_id': '2-1', 'text': '修改完成',
            'meta': {'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['src/a.py']}}
        certify = team_orchestrator._delivery_has_current_clean_review
        for scopes in ([], ['.'], ['*']):
            self.assertTrue(certify([write, review(3, scopes)], {}, {}, 'current', ['src/a.py']))
        self.assertTrue(certify([write, review(3, [str(self.workspace / 'src/a.py')]),
            review(4, ['src/b.py'])], {}, {}, 'current', ['src/a.py', 'src/b.py'], cwd=str(self.workspace)))
        for rows in ([], [write], [review(1, []), write], [write, review(3, ['src/b.py'])],
                     [write, review(3, [], 'REVISE')]):
            self.assertFalse(certify(rows, {}, {}, 'current', ['src/a.py']), rows)

    def test_dynamic_deterministic_rejections_stop_and_consume_budget(self):
        for delivery in (False, True):
            sid = 'stop-loss-' + str(delivery)
            cfg = teams.validate_team_config(teams.tiered_dev_preset())
            cfg['final_gate'] = {'enabled': True}
            teams.enable_team_session(sid, cfg, virtual_root=True)
            self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                       'cwd': str(self.workspace), 'status': 'running'}
            role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
            seq = teams.append_ledger_entry(sid, 'user', '核对结果')
            calls, normal_skips = [], []
            def worker(_role, _prompt, instruction):
                calls.append(instruction)
                self.assertLessEqual(len(calls), 3)
                return '已核对。' + ('<tower-merge-to-main />' if delivery else ''), 'stop-loss-worker'
            def audit(*args, **kwargs):
                if kwargs.get('deterministic_only'):
                    return team_orchestrator._record_deterministic_gate_rejection(
                        args[0], args[1], args[4], '确定性问题', kwargs['round_number'])
                normal_skips.append(kwargs.get('skip_deterministic'))
                return None
            with patch.object(team_orchestrator, '_closing_deterministic_issue', return_value='确定性问题'), \
                 patch.object(team_orchestrator, '_audit_closing_reply', side_effect=audit), \
                 patch.object(team_orchestrator, '_maybe_schedule_async_code_review', return_value=''), \
                 patch.object(team_orchestrator.runtime_bridge, 'closing_delivery_gate', return_value=(True, '')):
                status = team_orchestrator._run_dynamic_flow(self.board, sid, cfg, role, '核对结果',
                    user_goal='核对结果', turn_user_text='核对结果', turn_start_seq=seq, worker_executor=worker)
            self.assertEqual(len(calls), team_orchestrator.DETERMINISTIC_GATE_MAX_REJECTIONS + 1)
            state = teams.get_team_session(sid)['state']
            self.assertGreaterEqual(state['budget_hop_count'], 3)
            if delivery:
                self.assertEqual(status, 'paused_checkpoint')
                self.assertEqual(state['checkpoint']['kind'], 'deterministic_gate_pause')
                self.assertFalse(normal_skips)
            else:
                self.assertEqual(status, 'completed')
                self.assertEqual(normal_skips, [True])
                self.assertEqual(state['final_gate_state']['status'], 'fuse_warning')
                self.assertEqual(state['final_gate_state']['gate_verdict'], 'FUSE_WARNING')
                replies = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'role_reply']
                self.assertEqual(len(replies), 1)
                self.assertEqual(replies[0]['meta']['deterministic_final_gate']['gate_verdict'], 'FUSE_WARNING')

class DeterministicReviewP1RegressionTests(_IsolatedHealthTestCase):
    _git = ReviewWaiverClosureTests._git
    _repo = ReviewWaiverClosureTests._repo

    def _write_and_review(self, review_meta=None):
        return [
            {'seq': 2, 'entry_kind': 'role_reply', 'role_id': '2-1', 'text': '修改完成',
             'meta': {'action_mode': 'code', 'permission_mode': 'write', 'changed_files': ['src/a.py']}},
            {'seq': 3, 'entry_kind': 'role_reply', 'role_id': '2-2', 'text': '独立审查通过',
             'meta': {'action_mode': 'review', 'permission_mode': 'read_only', 'verdict': 'PASS',
                      'scope_paths': ['src/a.py'], **(review_meta or {})}},
        ]

    def test_stale_structured_review_never_falls_back_to_old_receipt(self):
        certify = team_orchestrator._delivery_has_current_clean_review
        for stale in ({'verified_tree_sha': 'old-tree'}, {'verified_content_tree_sha': 'old-content'},
                      {'verified_file_hashes': {'src/a.py': 'old-hash'}}):
            history = {'review': {'verdict': 'PASS', 'reviewed_files': ['src/a.py'], **stale}}
            with self.subTest(stale=stale):
                self.assertFalse(certify(self._write_and_review(), {}, history, 'current-tree', ['src/a.py'],
                    current_content_tree='current-content', current_file_hashes={'src/a.py': 'current-hash'}))
        self.assertTrue(certify(self._write_and_review(), {}, {}, 'current-tree', ['src/a.py']))
        self.assertFalse(certify(self._write_and_review(), {}, {}, 'current-tree', ['src/a.py'],
                                 allow_receipt_fallback=False))

    def test_receipt_fingerprints_must_match_when_present(self):
        certify = team_orchestrator._delivery_has_current_clean_review
        for key, current in (('verified_tree_sha', 'current-tree'), ('tree_sha', 'current-tree'),
                             ('verified_content_tree_sha', 'current-content')):
            for fingerprint in ('old', current, ''):
                with self.subTest(key=key, fingerprint=fingerprint):
                    self.assertEqual(certify(self._write_and_review({key: fingerprint}), {}, {},
                        'current-tree', ['src/a.py'], current_content_tree='current-content'), fingerprint != 'old')
        # Conflicting metadata cannot hide behind another matching fingerprint.
        self.assertFalse(certify(self._write_and_review({'verified_tree_sha': 'current-tree', 'tree_sha': 'old'}),
            {}, {}, 'current-tree', ['src/a.py']))

    def test_closing_production_write_cannot_use_old_clean_receipt(self):
        self._repo()
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        for closing_files in ([], ['tests/test_a.py'], ['src/a.py'], [str(self.workspace / 'src/a.py')]):
            sid = 'closing-write-' + str(closing_files)
            teams.enable_team_session(sid, cfg, virtual_root=True)
            start = teams.append_ledger_entry(sid, 'user', '交付')
            for entry in self._write_and_review():
                teams.append_ledger_entry(sid, 'role_reply', entry['text'], role_id=entry['role_id'], meta=entry['meta'])
            result = {'clean_reply': '交付。<tower-merge-to-main />', 'reply_meta': {}, 'changed_files': closing_files}
            with self.subTest(closing_files=closing_files), \
                 patch.object(team_orchestrator, '_delivery_has_current_clean_review',
                              wraps=team_orchestrator._delivery_has_current_clean_review) as certify:
                audit = team_orchestrator._audit_closing_reply(self.board, sid, cfg, role, result, cfg['final_gate'],
                    str(self.workspace), user_goal='交付', turn_user_text='交付', turn_start_seq=start,
                    initial_workspace={}, round_number=1, stop_event=Event(), deterministic_only=True)
                self.assertIsNone(audit)
                certify.assert_not_called()

    def test_delivery_after_non_delivery_fuse_is_still_checked_and_paused(self):
        self._repo()
        real_audit = team_orchestrator._audit_closing_reply
        for tag in ('<tower-merge-to-main />', '<tower-deploy-after-merge>交付</tower-deploy-after-merge>'):
            sid = 'fused-later-delivery-' + str(len(tag))
            cfg = teams.validate_team_config(teams.tiered_dev_preset())
            cfg['final_gate'] = {'enabled': True}
            teams.enable_team_session(sid, cfg, virtual_root=True)
            self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                       'cwd': str(self.workspace), 'status': 'running'}
            role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
            start = teams.append_ledger_entry(sid, 'user', '修复并交付')
            write = self._write_and_review()[0]
            teams.append_ledger_entry(sid, 'role_reply', write['text'], role_id=write['role_id'], meta=write['meta'])
            instructions, prechecks, skips = [], [], []
            def worker(_role, _prompt, instruction):
                instructions.append(instruction)
                self.assertLessEqual(len(instructions), 4)
                return '已部署并重启生效。' + (tag if len(instructions) == 4 else ''), 'fused-delivery-worker'
            def deterministic_issue(*args, **kwargs):
                return '确定性文案提醒' if len(instructions) <= 3 else None
            def audit(*args, **kwargs):
                if kwargs.get('deterministic_only'):
                    prechecks.append(len(instructions))
                    if len(instructions) == 4:
                        return team_orchestrator._record_deterministic_gate_rejection(
                            args[0], args[1], args[4], '隔离任务尚未结算部署，不得宣称已合回、部署或重启生效。',
                            kwargs['round_number'])
                    return team_orchestrator._record_deterministic_gate_rejection(
                        args[0], args[1], args[4], '确定性文案提醒', kwargs['round_number'])
                skips.append(kwargs.get('skip_deterministic'))
                return {'gate_verdict': 'REJECT', 'gate_tier': 'model', 'summary': '仍需补充验收',
                        'hard_issues': [{'reason': '仍需补充验收', 'action_required': 'needs_execution'}]}
            with self.subTest(tag=tag), \
                 patch.object(team_orchestrator, '_closing_deterministic_issue', side_effect=deterministic_issue), \
                 patch.object(team_orchestrator, '_audit_closing_reply', side_effect=audit), \
                 patch.object(team_orchestrator, '_maybe_schedule_async_code_review', return_value=''), \
                 patch.object(team_orchestrator.runtime_bridge, 'closing_delivery_gate', return_value=(True, '')):
                status = team_orchestrator._run_dynamic_flow(self.board, sid, cfg, role, '修复并交付',
                    user_goal='修复并交付', turn_user_text='修复并交付', turn_start_seq=start, worker_executor=worker)
            self.assertEqual(status, 'paused_checkpoint')
            self.assertEqual(prechecks, [1, 2, 3, 4])
            self.assertEqual(skips, [True])
            checkpoint = teams.get_team_session(sid)['state']['checkpoint']
            self.assertEqual(checkpoint['kind'], 'deterministic_gate_pause')
            self.assertIn('尚未结算部署', checkpoint['reason'])
            gates = [e['meta']['gate_verdict'] for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'gate']
            self.assertIn('FUSE_WARNING', gates)
            self.assertFalse(any(e['entry_kind'] == 'role_reply' and e['role_id'] == role['id']
                                 for e in teams.list_ledger_entries(sid)))

class InTurnPreservationRegressionTests(_IsolatedHealthTestCase):
    _setup_coord = IntraTurnCoordinatorRotationTests._setup_coord
    def test_internal_retry_preserves_idle_and_large_context(self):
        for context, idle in ((210_000, 1200), (400_000, 0)):
            sid = 'preserve-retry-' + str(context)
            wsid = sid + '-worker'
            cfg, role = self._setup_coord(sid, worker_sid=wsid, cursor_seq=0,
                                          ctx_tokens=context, idle_age=idle)
            seq = teams.append_ledger_entry(sid, 'user', '排查')
            teams.advance_worker_cursor(sid, role['id'], seq)
            result = team_orchestrator._execute_role_attempt(
                self.board, sid, cfg, role, '结合已有调查继续', allow_delegation=True,
                dynamic_controller=True, turn_start_seq=seq, preserve_in_turn_session=True,
                worker_executor=lambda r, p, i: ('保留已有上下文', wsid), stop_event=Event())
            self.assertFalse(result['reply_meta'].get('session_rotated'))
            self.assertIsNone(result['reply_meta'].get('rotation_reason'))

    def test_worker_wave_resets_preservation_and_allows_coordinator_rotation(self):
        for context, idle, reason in ((210_000, 1200, 'coordinator_idle_cache_expired'),
                                      (400_000, 0, 'coordinator_intra_turn_high_context')):
            sid, wsid = 'wave-boundary-' + str(context), 'wave-boundary-worker-' + str(context)
            cfg, role = self._setup_coord(sid, worker_sid=wsid, cursor_seq=0, ctx_tokens=1000)
            cfg['final_gate']['enabled'] = False
            teams.enable_team_session(sid, cfg, virtual_root=True)
            seq = teams.append_ledger_entry(sid, 'user', '看下状态')
            flags, results, calls = [], [], []
            original = team_orchestrator._execute_role_step
            def step(*args, **kwargs):
                if args[3]['id'] == role['id']:
                    flags.append(kwargs.get('preserve_in_turn_session'))
                result = original(*args, **kwargs)
                if args[3]['id'] == role['id']:
                    results.append(result)
                return result
            def worker(r, p, instruction):
                calls.append(r['id'])
                if r['id'] == role['id']:
                    if calls.count(role['id']) == 1:
                        return '<tower-delegate to="1-2" mode="research">定向只读核查状态</tower-delegate>', wsid
                    return '状态核查完成', wsid + '-new'
                self.board.sessions[wsid].update(context_tokens=context, compaction_count=0,
                                                 last_activity_at=time.time() - idle,
                                                 updated_at=time.time() - idle)
                return '只读核查通过', sid + '-child'
            with patch.object(team_orchestrator, '_execute_role_step', side_effect=step), \
                 patch.object(team_orchestrator, '_maybe_schedule_async_code_review', return_value=''):
                status = team_orchestrator._run_dynamic_flow(
                    self.board, sid, cfg, role, '看下状态', user_goal='看下状态',
                    turn_user_text='看下状态', turn_start_seq=seq, worker_executor=worker)
            self.assertEqual(status, 'completed')
            self.assertEqual(flags, [False, False])
            self.assertEqual(results[-1]['reply_meta'].get('rotation_reason'), reason)

    def test_preservation_does_not_bypass_compliance_reset(self):
        sid, wsid = 'preserve-compliance', 'preserve-compliance-worker'
        cfg, role = self._setup_coord(sid, worker_sid=wsid, ctx_tokens=400_000)
        teams.update_team_state(sid, compliance_tainted_workers=[wsid])
        result = team_orchestrator._execute_role_attempt(
            self.board, sid, cfg, role, '继续', allow_delegation=True, dynamic_controller=True,
            preserve_in_turn_session=True, worker_executor=lambda r, p, i: ('恢复', wsid + '-new'),
            stop_event=Event())
        self.assertEqual(result['reply_meta'].get('rotation_reason'), 'compliance_policy_reset')

    def test_reattached_worker_includes_elapsed_time_before_restart(self):
        sid, wsid = 'restart-elapsed', 'restart-elapsed-worker'
        cfg, role = self._setup_coord(sid, worker_sid=wsid, ctx_tokens=1000)
        with patch.object(team_orchestrator, '_try_attach_inflight_worker',
                          return_value=('恢复完成', wsid, 0, 'cli', True)):
            result = team_orchestrator._execute_role_attempt(
                self.board, sid, cfg, role, '恢复', allow_delegation=True, dynamic_controller=True,
                preserve_in_turn_session=True, resume_attach={'worker_sid': wsid, 'dispatched_at': time.time() - 120},
                worker_executor=lambda r, p, i: self.fail('不能重新执行已接回的 worker'), stop_event=Event())
        self.assertGreaterEqual(result['reply_meta']['turn_metrics']['duration_ms'], 120_000)



class CoordinatorSegmentMetricsTests(_IsolatedHealthTestCase):
    def test_single_segment_is_unchanged_and_multisegment_keeps_last_step(self):
        accumulator = {}
        keys = team_orchestrator._COORDINATOR_METRIC_KEYS
        first = {'reply_meta': {'turn_metrics': dict.fromkeys(keys, 10)}}
        last = {'reply_meta': {'turn_metrics': dict.fromkeys(keys, 20)}}
        team_orchestrator._accumulate_coordinator_metrics(accumulator, first)
        team_orchestrator._merge_coordinator_metrics(first, accumulator)
        self.assertNotIn('segment_count', first['reply_meta']['turn_metrics'])
        team_orchestrator._accumulate_coordinator_metrics(accumulator, last)
        team_orchestrator._merge_coordinator_metrics(last, accumulator)
        team_orchestrator._merge_coordinator_metrics(last, accumulator)  # Publication retries are idempotent.
        self.assertEqual(last['reply_meta']['turn_metrics']['segment_count'], 2)
        self.assertEqual(last['reply_meta']['turn_metrics']['step_tokens'], 20)
        self.assertEqual(last['reply_meta']['turn_metrics']['step_duration_ms'], 20)
        for key in keys:
            self.assertEqual(last['reply_meta']['turn_metrics'][key], 30)

    def test_gate_retry_and_restart_checkpoint_are_counted_in_final_reply(self):
        sid = 'metrics-gate-retry'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate'] = {'enabled': True}
        teams.enable_team_session(sid, cfg, virtual_root=True)
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                   'cwd': str(self.workspace), 'status': 'running'}
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        seq = teams.append_ledger_entry(sid, 'user', '核对结果')
        calls, checkpoints = [], []
        original = team_orchestrator._execute_role_step
        def step(*args, **kwargs):
            calls.append(kwargs.get('preserve_in_turn_session'))
            checkpoints.append(teams.get_team_session(sid)['state']['inflight_checkpoint'])
            result = original(*args, **kwargs)
            result['reply_meta']['turn_metrics'] = dict.fromkeys(team_orchestrator._COORDINATOR_METRIC_KEYS, 10)
            return result
        def audit(*args, **kwargs):
            if len(calls) == 1:
                return team_orchestrator._record_deterministic_gate_rejection(
                    args[0], args[1], args[4], '请核对事实', kwargs['round_number'])
            return None
        prior = dict.fromkeys(team_orchestrator._COORDINATOR_METRIC_KEYS, 5)
        prior['segment_count'] = 1
        with patch.object(team_orchestrator, '_execute_role_step', side_effect=step), \
             patch.object(team_orchestrator, '_closing_deterministic_issue', return_value='核对事实'), \
             patch.object(team_orchestrator, '_audit_closing_reply', side_effect=audit), \
             patch.object(team_orchestrator, '_maybe_schedule_async_code_review', return_value=''):
            status = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, role, '核对结果', user_goal='核对结果', turn_user_text='核对结果',
                turn_start_seq=seq, resume_frame={'turn_accumulated_metrics': prior},
                worker_executor=lambda r, p, i: ('已核对。', 'metrics-worker'))
        self.assertEqual(status, 'completed')
        self.assertEqual(calls, [False, True])
        self.assertEqual(checkpoints[1]['turn_accumulated_metrics']['segment_count'], 2)
        replies = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'role_reply']
        metrics = replies[-1]['meta']['turn_metrics']
        self.assertEqual(metrics['segment_count'], 3)
        for key in team_orchestrator._COORDINATOR_METRIC_KEYS:
            self.assertEqual(metrics[key], 25)
        self.assertEqual(metrics['step_tokens'], 10)

    def test_harness_pause_checkpoint_accepts_and_persists_turn_metrics_and_preserve_flag(self):
        sid = 'pause-metrics-root'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(sid, cfg, virtual_root=True)
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                   'cwd': str(self.workspace), 'status': 'running'}
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        seq = teams.append_ledger_entry(sid, 'user', '继续完成改稿')
        prior = dict.fromkeys(team_orchestrator._COORDINATOR_METRIC_KEYS, 7)
        prior['segment_count'] = 2

        pause = team_orchestrator._HarnessUnavailablePause(
            role=role,
            host='codex',
            reason='公司渠道暂时不可用',
            pause_kind='company_channel',
            recovery_mode='aiden',
            can_fallback_cli=False,
        )
        with patch.object(team_orchestrator, '_execute_role_step', side_effect=pause):
            status = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, role, '继续完成改稿', user_goal='继续完成改稿', turn_user_text='继续完成改稿',
                turn_start_seq=seq,
                resume_frame={'turn_accumulated_metrics': prior, 'preserve_in_turn_session': True},
            )
        self.assertEqual(status, 'paused_checkpoint')
        cp = (teams.get_team_session(sid) or {}).get('state', {}).get('checkpoint') or {}
        self.assertEqual(cp.get('kind'), 'company_channel')
        self.assertEqual(cp.get('turn_accumulated_metrics', {}).get('segment_count'), 2)
        self.assertTrue(cp.get('preserve_in_turn_session'))


class ReadonlyCoordinatorEffortTests(_IsolatedHealthTestCase):
    def test_long_inquiry_downgrades_high_tiers_without_mutating_role(self):
        for effort in ('high', 'xhigh', 'max'):
            role = {'id': '2-2', 'host': 'codex', 'model': 'aiden_gw/gpt-6.1-sol', 'effort': effort}
            text = '请解释消息处理耗时与当前状态。' * 12
            actual, prompt, options = team_orchestrator._prepare_light_inquiry_step(
                role, text, (role['model'], effort), user_goal=text, entry_id='2-2',
                initial_user_step=True, is_coordinator=True)
            self.assertEqual(actual['effort'], 'medium')
            self.assertEqual(options[1], 'medium')
            self.assertEqual(role['effort'], effort)
            self.assertIn('避免整文件、全日志盲读', prompt)
        original = {'id': '2-2', 'host': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        actual, _, _ = team_orchestrator._prepare_light_inquiry_step(
            original, '请修复代码', None, user_goal='请修复代码', entry_id='2-2',
            initial_user_step=True, is_coordinator=True)
        self.assertEqual(actual['effort'], 'high')


if __name__ == '__main__':
    unittest.main()


class AidenTransientTimeoutTests(_IsolatedHealthTestCase):
    SOL = 'aiden_gw/gpt-6.1-sol'
    AIU = 'aiden_gw/aiu-gpt-6.1-sol'

    def run_step(self, outcomes, *, primary_available=False, progress='clean', explicit=True, cooldown_source='reason_quota'):
        sid = 'aiden-timeout-isolated'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        role = dict(next(r for r in cfg['roles'] if r['id'] == '2-1'),
                    host='codex', harness='cli', model=self.SOL, model_provider='aiden_gw',
                    fallback_channels=[{'host': 'codex', 'harness': 'cli', 'model': self.AIU,
                                        'model_provider': 'aiden_gw'},
                                       {'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol'}])
        if not explicit:
            role['fallback_channels'] = []
        teams.enable_team_session(sid, cfg, virtual_root=True)
        calls, ledger = [], []
        def available(model, **kwargs):
            ok = (model == self.SOL and primary_available) or model == self.AIU
            return dict(available=ok, model=model, reason='available' if ok else 'low_quota')
        def execute(board, root, config, target, instruction, **kwargs):
            calls.append((target['model'], kwargs))
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        def route(**kwargs):
            if self.AIU not in kwargs.get('exclude_models', ()):
                return dict(model=self.AIU, provider='aiden_gw', tier='aiden_fallback', reason='available')
            return dict(model='gpt-6.2-sol', provider='', tier='official', reason='all_exhausted')
        with patch.object(app_server_bridge, 'resolve_aiden_model_availability', side_effect=available), \
             patch.object(app_server_bridge, 'resolve_aiden_61_route', side_effect=route), \
             patch.object(app_server_bridge, 'record_aiden_recovery'), \
             patch.object(app_server_bridge, 'mark_aiden_model_cooldown') as cooldown, \
             patch.object(app_server_bridge, 'mark_aiden_model_exhausted', return_value=(1234, cooldown_source)) as exhausted, \
             patch.object(team_orchestrator, '_mark_session_aiden_degraded') as degraded, \
             patch.object(team_orchestrator, '_classify_company_fallback_progress', return_value={'state': progress}), \
             patch.object(team_orchestrator, '_execute_role_step_once', side_effect=execute), \
             patch.object(teams, 'append_ledger_entry', side_effect=lambda *a, **kw: ledger.append(kw.get('meta', {}))):
            try:
                result = team_orchestrator._execute_role_step(self.board, sid, cfg, role, '完成本步',
                                                              resume_attach={'worker_sid': 'old'})
                error = None
            except (RuntimeError, app_server_bridge.BridgeError, team_orchestrator._HarnessUnavailablePause) as exc:
                result, error = None, exc
            evidence = dict(cooldown=cooldown.call_count, exhausted=exhausted.call_count,
                            degraded=list(degraded.call_args_list), ledger=ledger)
        evidence['state'] = (teams.get_team_session(sid) or {}).get('state') or {}
        return result, error, calls, evidence

    def timeout(self):
        return app_server_bridge.BridgeTimeoutError('Aiden response timed out after 240s')

    def test_aiu_timeout_clean_retry_never_uses_official_or_sticky_state(self):
        result, error, calls, evidence = self.run_step([self.timeout(), {'clean_reply': 'ok'}])
        self.assertIsNone(error)
        self.assertEqual(result['clean_reply'], 'ok')
        self.assertEqual([model for model, _ in calls], [self.AIU, self.AIU])
        self.assertEqual(calls[1][1]['force_rotate_reason'], 'aiden_timeout_retry')
        self.assertIsNone(calls[1][1]['resume_attach'])
        self.assertIsNone(calls[1][1]['codex_options'])
        self.assertEqual((evidence['cooldown'], evidence['exhausted'], evidence['degraded']), (0, 0, []))
        self.assertFalse(any(item['session_sticky_degraded'] for item in evidence['ledger']))
        self.assertNotIn('aiden_codex', evidence['state'].get('aiden_degraded_channels', []))

    def test_runtime_quota_then_aiu_timeout_only_retries_aiu(self):
        _, error, calls, evidence = self.run_step([
            app_server_bridge.BridgeError('daily quota exhausted'), self.timeout(), {'clean_reply': 'ok'}],
            primary_available=True)
        self.assertIsNone(error)
        self.assertEqual([model for model, _ in calls], [self.SOL, self.AIU, self.AIU])
        self.assertEqual(evidence['exhausted'], 1)
        self.assertEqual(evidence['cooldown'], 0)
        self.assertFalse(any(c.kwargs.get('channel') == 'aiden_codex' or c.kwargs.get('model') == self.AIU
                             for c in evidence['degraded']))
        self.assertFalse(evidence['ledger'][-1]['session_sticky_degraded'])

    def test_runtime_short_cooldown_never_marks_the_session(self):
        _, error, calls, evidence = self.run_step([
            app_server_bridge.BridgeError('HTTP 503 unavailable'),
            app_server_bridge.BridgeError('HTTP 503 unavailable'), {'clean_reply': 'ok'}],
            primary_available=True, cooldown_source='transient_ttl')
        self.assertIsNone(error)
        self.assertEqual([model for model, _ in calls], [self.SOL, self.AIU, 'gpt-6.2-sol'])
        self.assertEqual(evidence['exhausted'], 2)
        self.assertEqual(evidence['degraded'], [])
        self.assertFalse(any(item['session_sticky_degraded'] for item in evidence['ledger']))

    def test_repeated_timeout_or_side_effect_fails_without_official_leak(self):
        for progress, expected_count in (('clean', 2), ('verified_resume', 1), ('ambiguous_external_write', 1)):
            with self.subTest(progress=progress):
                _, error, calls, evidence = self.run_step([self.timeout(), self.timeout()], progress=progress)
                self.assertIsNotNone(error)
                self.assertEqual([model for model, _ in calls], [self.AIU] * expected_count)
                self.assertEqual((evidence['cooldown'], evidence['exhausted'], evidence['degraded']), (0, 0, []))
                self.assertNotIn('aiden_codex', evidence['state'].get('aiden_degraded_channels', []))

    def test_primary_timeout_switches_only_this_step_to_aiu(self):
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                result, error, calls, evidence = self.run_step([self.timeout(), {'clean_reply': 'ok'}],
                                                             primary_available=True, explicit=explicit)
                self.assertIsNone(error)
                self.assertEqual([model for model, _ in calls], [self.SOL, self.AIU])
                self.assertEqual((evidence['cooldown'], evidence['exhausted'], evidence['degraded']), (0, 0, []))
                self.assertFalse(evidence['ledger'][0]['session_sticky_degraded'])

    def test_real_quota_exhaustion_still_falls_back(self):
        _, error, calls, evidence = self.run_step(
            [app_server_bridge.BridgeError('daily quota exhausted'), {'clean_reply': 'ok'}], primary_available=True)
        self.assertIsNone(error)
        self.assertEqual([model for model, _ in calls], [self.SOL, self.AIU])
        self.assertEqual(evidence['exhausted'], 1)
        self.assertTrue(evidence['degraded'])
        self.assertFalse(any(c.kwargs.get('channel') == 'aiden_codex' for c in evidence['degraded']))

    def test_transient_non_timeout_does_not_lock_session_channel(self):
        with patch.object(app_server_bridge, 'mark_aiden_model_exhausted', return_value=(1234, 'transient_ttl')):
            # Explicit resolution must not turn a transient exclusion into a sticky channel lock.
            targets = teams.role_company_channel_targets(dict(id='2-1', host='codex', model=self.SOL,
                model_provider='aiden_gw', fallback_channels=[{'host': 'codex', 'model': 'gpt-6.2-sol'}]))
            with patch.object(team_orchestrator, '_get_session_aiden_degradation', return_value=(set(), {self.SOL})), \
                 patch.object(app_server_bridge, 'resolve_aiden_model_availability',
                              return_value={'available': False, 'reason': 'excluded'}), \
                 patch.object(team_orchestrator, '_mark_session_aiden_degraded') as mark:
                team_orchestrator._resolve_explicit_aiden_role('isolated', {'id': '2-1'}, targets)
                mark.assert_not_called()


class CoordinatorMetricCopyTests(unittest.TestCase):
    def test_merge_keeps_single_step_fields_and_original_dictionaries(self):
        old_step = dict(duration_ms=20, tokens=21, input_tokens=22, output_tokens=23, cache_read_tokens=24)
        old_meta = {'turn_metrics': old_step, 'other': 'kept'}
        result = {'reply_meta': old_meta}
        accumulated = dict(duration_ms=200, tokens=210, input_tokens=220, output_tokens=230,
                           cache_read_tokens=240, segment_count=2)
        team_orchestrator._merge_coordinator_metrics(result, accumulated)
        team_orchestrator._merge_coordinator_metrics(result, accumulated)
        self.assertIsNot(result['reply_meta'], old_meta)
        self.assertIsNot(result['reply_meta']['turn_metrics'], old_step)
        self.assertEqual(old_meta, {'turn_metrics': old_step, 'other': 'kept'})
        for key, value in old_step.items():
            self.assertEqual(result['reply_meta']['turn_metrics']['step_' + key], value)
            self.assertEqual(result['reply_meta']['turn_metrics'][key], accumulated[key])


class DeferredDispatchCleanupTests(_IsolatedHealthTestCase):
    def test_design_gate_keeps_queued_readonly_node_and_cancels_unqueued_successor(self):
        sid = 'design-readonly-dependency'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(sid, cfg, virtual_root=True)
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                   'cwd': str(self.workspace), 'status': 'running'}
        role = next(r for r in cfg['roles'] if r['id'] == '3-1')
        seq = teams.append_ledger_entry(sid, 'user', '先确认方案')
        original = team_orchestrator._execute_role_step
        canceled, executed = [], []
        coordinator_calls = 0

        def cancel(run_id, node_ids, *, reason):
            self.assertEqual(run_id, 'design-readonly-run')
            self.assertEqual(reason, 'design_gate_pending')
            canceled.extend(node_ids)
            return node_ids

        def step(*args, **kwargs):
            result = original(*args, **kwargs)
            if result.get('delegations'):
                read, write = result['delegations']
                read = (dict(read[0], _orch_node_id='ready-readonly'), *read[1:])
                write = (dict(write[0], _orch_node_id='waiting-write'), *write[1:])
                result.update(delegations=[read], has_dependencies=True,
                    orchestration_run_id='design-readonly-run', dag_nodes=[
                        dict(node_id='ready-readonly', delegation=read, ready=True,
                             depends_on=[], task_id='read-task'),
                        dict(node_id='waiting-write', delegation=write, ready=False,
                             depends_on=['ready-readonly'], task_id='write-task')])
            return result

        def worker(r, prompt, instruction):
            nonlocal coordinator_calls
            if r['id'] == '3-1':
                coordinator_calls += 1
                if coordinator_calls == 1:
                    return ('<tower-delegate to="1-2" mode="research">只读查清接口</tower-delegate>\n'
                            '<tower-delegate to="2-1" mode="code">修改实现</tower-delegate>', 'design-lead')
                return '只读方案已完成，等待确认后实施。', 'design-lead'
            self.assertEqual(r['_orch_node_id'], 'ready-readonly')
            self.assertNotIn('ready-readonly', canceled)
            executed.append(r['_orch_node_id'])
            return '只读接口查证完成，无文件改动。', 'design-readonly-worker'

        with patch.object(team_orchestrator, '_execute_role_step', side_effect=step), \
             patch.object(team_orchestrator.runtime_bridge, 'cancel_dispatch_nodes', side_effect=cancel), \
             patch.object(team_orchestrator.runtime_bridge, 'execute_structured_dag') as dag:
            team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, role, '先确认方案', user_goal='先确认方案', turn_start_seq=seq,
                design_gate_state={'design_confirmation_required': True, 'design_confirmed': False,
                                   'design_gate_reason': 'explicit_confirm_design'}, worker_executor=worker)
        dag.assert_not_called()
        self.assertEqual(executed, ['ready-readonly'])
        self.assertEqual(canceled, ['waiting-write'])

    def test_keeps_waiting_dependencies_and_cancels_only_discarded_branches(self):
        kept = ({'_orch_node_id': 'kept'},)
        dropped = ({'_orch_node_id': 'dropped'},)
        nodes = [dict(node_id='kept', ready=True, depends_on=[]),
                 dict(node_id='waiting', ready=False, depends_on=['kept']),
                 dict(node_id='dropped', ready=True, depends_on=[]),
                 dict(node_id='descendant', ready=False, depends_on=['dropped'])]
        with patch.object(team_orchestrator.runtime_bridge, 'cancel_dispatch_nodes') as cancel:
            clean_nodes, clean_orders = team_orchestrator._prune_discarded_dag_dispatch('run', nodes, [kept, dropped])
            self.assertEqual(clean_nodes, nodes)
            cancel.assert_not_called()
            clean_nodes, clean_orders = team_orchestrator._prune_discarded_dag_dispatch('run', nodes, [kept])
            self.assertEqual([n['node_id'] for n in clean_nodes], ['kept', 'waiting'])
            self.assertEqual(clean_orders, [kept])
            self.assertEqual(set(cancel.call_args.args[1]), {'dropped', 'descendant'})
            self.assertEqual(cancel.call_args.kwargs['reason'], 'dispatch_discarded')

    def test_design_gate_cancels_structured_nodes_before_pausing(self):
        sid = 'deferred-dag-cleanup'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(sid, cfg, virtual_root=True)
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                   'cwd': str(self.workspace), 'status': 'running'}
        role = next(r for r in cfg['roles'] if r['id'] == '3-1')
        seq = teams.append_ledger_entry(sid, 'user', '先确认方案')
        original = team_orchestrator._execute_role_step
        def step(*args, **kwargs):
            result = original(*args, **kwargs)
            item = result['delegations'][0]
            item = (dict(item[0], _orch_node_id='pending-design-node'), *item[1:])
            result.update(delegations=[item], has_dependencies=True, orchestration_run_id='design-run',
                          dag_nodes=[dict(node_id='pending-design-node', delegation=item,
                                          depends_on=[], task_id='design-task')])
            return result
        with patch.object(team_orchestrator, '_execute_role_step', side_effect=step), \
             patch.object(team_orchestrator.runtime_bridge, 'cancel_dispatch_nodes') as cancel:
            status = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, role, '先确认方案', user_goal='先确认方案', turn_start_seq=seq,
                design_gate_state={'design_confirmation_required': True, 'design_confirmed': False,
                                   'design_gate_reason': 'explicit_confirm_design'},
                worker_executor=lambda r, p, i: ('<tower-delegate to="2-1" mode="code">修改实现</tower-delegate>',
                                                'design-coordinator-worker'))
        self.assertEqual(status, 'paused_checkpoint')
        cancel.assert_any_call('design-run', ['pending-design-node'], reason='design_gate_pending')
