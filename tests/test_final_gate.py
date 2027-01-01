"""Cold gate routing, isolation, and structured verdict contract."""
from collections import OrderedDict
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import final_gate, goal_anchor, team_policy, teams, turn_triggers, worktree_integrator


def passing_verdict():
    return dict(verdict='PASS', summary='各项通过', hard_issues=[], advisory_notes=[])


class FinalGateTests(unittest.TestCase):
    def setUp(self):
        self.cfg = teams.daily_dev_preset()

    def test_app_probe_envelope_identification_and_bounded_memory(self):
        with (patch.object(final_gate, '_known_app_probes', OrderedDict()),
              patch.object(final_gate, '_KNOWN_APP_PROBE_LIMIT', 2)):
            for title in ('tower-final-gate-probe', 'tower-async-review-probe',
                          'tower-proposal-review-probe', 'tower-goal-distill-probe', 'tower-watch-judge-probe'):
                self.assertTrue(final_gate.is_app_probe_prompt(f' \n<{title}>\nbody'))
                self.assertTrue(final_gate.is_app_probe_title(title))
            for prompt in ('User mentions <tower-final-gate-probe>', '<tower-final-gate-probe> discussion',
                           '<user-probe>\nbody'):
                self.assertFalse(final_gate.is_app_probe_prompt(prompt))
            self.assertTrue(final_gate.is_app_probe_conversation(' A ', title='tower-async-review-probe',
                                                                 remember=True))
            final_gate.register_app_probe_conversation('b')
            self.assertTrue(final_gate.is_app_probe_conversation('a'))  # Refresh LRU.
            final_gate.register_app_probe_conversation('c')
            self.assertFalse(final_gate.is_app_probe_conversation('b'))
            self.assertTrue(final_gate.is_app_probe_conversation('a'))
            self.assertFalse(final_gate.is_app_gate_conversation('a'))

    def test_app_probe_prompt_accepts_request_wrapper_only_at_start(self):
        self.assertTrue(final_gate.is_app_probe_prompt(
            '<USER_REQUEST>\n<tower-async-review-probe>\nRead only'))
        self.assertFalse(final_gate.is_app_probe_prompt(
            '<USER_REQUEST>\n请解释 <tower-async-review-probe>'))

    def test_probe_hooks_are_isolated_before_create_returns(self):
        import antigravity_sessions
        from types import SimpleNamespace
        from tatai.core import hook_bridge
        from tatai.hosts.antigravity import app as agy_app

        board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={})

        def create(job):
            event = dict(provider='antigravity', session_id='creating-probe',
                         native_session_id='creating-probe', hook_event_name='PreInvocation',
                         protocol_prompt=job['prompt'], session_title=job['title'])
            self.assertFalse(final_gate.is_app_gate_conversation('creating-probe'))
            self.assertEqual(hook_bridge.request_policy(board, event), {})
            event = dict(event, hook_event_name='Stop')
            event.pop('protocol_prompt')
            event.pop('session_title')
            self.assertEqual(hook_bridge.request_policy(board, event), {})
            return {'ok': True, 'conversation_id': 'creating-probe'}

        with (patch.object(final_gate, '_known_app_probes', OrderedDict()),
              patch.object(agy_app, 'run_direct_agentapi_job', side_effect=create),
              patch.object(agy_app, 'schedule_hide_background_conversation'),
              patch.object(hook_bridge.archive_bridge, 'hook_extensions') as external,
              patch.object(hook_bridge.human_inputs, 'board_human_inputs') as human,
              patch.object(antigravity_sessions, 'find_transcript', return_value='unused'),
              patch.object(antigravity_sessions, 'probe_conversation_status', return_value={'known': True, 'idle': True}),
              patch.object(antigravity_sessions, 'latest_final_answer_step', return_value=(1, '{"ok": true}'))):
            self.assertEqual(final_gate._evaluate_via_antigravity_app(
                {}, '', 'p', timeout=1, stop_event=None, app_title='tower-async-review-probe'), {'ok': True})
            external.assert_not_called()
            human.assert_not_called()
        self.assertFalse(final_gate.is_app_gate_conversation('creating-probe'))

    def test_readonly_slot_and_execution_share_deadline(self):
        for host in ('antigravity', 'codex'):
            with self.subTest(host=host):
                clock = Mock()
                clock.monotonic.return_value = 100

                @contextmanager
                def slot(*args, **kwargs):
                    self.assertEqual(kwargs['timeout'], 10)
                    clock.monotonic.return_value = 104
                    yield

                with (patch.object(final_gate, 'time', clock),
                      patch.object(final_gate.concurrency, 'slot', side_effect=slot),
                      patch.object(final_gate, '_evaluate_via_antigravity_app', return_value={'ok': True}) as app,
                      patch.object(final_gate, '_gate_command', return_value=(['cli'], None, None)),
                      patch.object(final_gate, '_run_process', return_value='{"ok": true}') as cli):
                    self.assertEqual(final_gate.run_readonly_structured_call(
                        {'host': host}, '', 'probe', output_schema={}, timeout=10,
                        app_title='tower-async-review-probe'), {'ok': True})
                execute = app if host == 'antigravity' else cli
                self.assertEqual(execute.call_args.kwargs['timeout'], 6)
                if host == 'antigravity':
                    self.assertEqual(app.call_args.kwargs['app_title'], 'tower-async-review-probe')

    def test_readonly_slot_timeout_phase_and_no_execution_after_deadline(self):
        for host, label in (('antigravity', 'gemini-app-slot-wait:tower-async-review-probe'),
                            ('codex', 'cli:slot-wait')):
            for expired_after_slot in (False, True):
                with self.subTest(host=host, expired=expired_after_slot):
                    clock = Mock()
                    clock.monotonic.return_value = 100

                    @contextmanager
                    def slot(*args, **kwargs):
                        if not expired_after_slot:
                            raise final_gate.concurrency.SlotTimeoutError('queued')
                        clock.monotonic.return_value = 111
                        yield

                    with (patch.object(final_gate, 'time', clock),
                          patch.object(final_gate.concurrency, 'slot', side_effect=slot),
                          patch.object(final_gate, '_gate_command', return_value=(['cli'], None, None)),
                          patch.object(final_gate, '_evaluate_via_antigravity_app') as app,
                          patch.object(final_gate, '_run_process') as cli):
                        with self.assertRaises(final_gate.GateTimeoutError) as raised:
                            final_gate.run_readonly_structured_call(
                                {'host': host}, '', 'probe', output_schema={}, timeout=10,
                                app_title='tower-async-review-probe')
                        self.assertEqual(raised.exception.cmd, label)
                        self.assertEqual(raised.exception.timeout, 10)
                        app.assert_not_called()
                        cli.assert_not_called()

    def test_app_execution_timeout_names_business_probe(self):
        import antigravity_sessions
        from tatai.hosts.antigravity import app as agy_app

        clock = Mock()
        clock.monotonic.side_effect = [100, 101, 101]
        with (patch.object(final_gate, 'time', clock),
              patch.object(agy_app, 'run_direct_agentapi_job', return_value={'ok': True, 'conversation_id': 'timeout-probe'}),
              patch.object(agy_app, 'cancel_antigravity_invocation') as cancel,
              patch.object(agy_app, 'schedule_hide_background_conversation'),
              patch.object(antigravity_sessions, 'probe_conversation_status') as status):
            with self.assertRaises(final_gate.GateTimeoutError) as raised:
                final_gate._evaluate_via_antigravity_app(
                    {}, '', 'p', timeout=1, stop_event=None, app_title='tower-async-review-probe')
            self.assertEqual(raised.exception.cmd, 'gemini-app:tower-async-review-probe')
            self.assertEqual(raised.exception.elapsed_ms, 1000)
            status.assert_not_called()
            cancel.assert_called_once_with('timeout-probe')
        self.assertFalse(final_gate.is_app_gate_conversation('timeout-probe'))
        self.assertTrue(final_gate.is_app_probe_conversation('timeout-probe'))

    def test_evaluate_cross_host_fallback_updates_telemetry(self):
        target = {'host': 'codex', 'model': 'gpt-test', 'harness': 'cli'}
        fallback = {'host': 'antigravity', 'model': 'gemini-test'}
        diagnostics = {}
        with (patch.object(final_gate, 'run_readonly_structured_call', side_effect=[
                subprocess.TimeoutExpired('cli', 60), passing_verdict()]),
              patch.object(final_gate, '_resolve_timeout_fallback', return_value=fallback)):
            result = final_gate.evaluate(target, '', user_goal='', items=[], receipts=[],
                                         workspace_status=[], draft='done', diagnostics=diagnostics)
        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(diagnostics['host'], 'antigravity')
        self.assertEqual(diagnostics['harness'], 'app')

    def test_empty_closing_draft_cannot_bypass_consultation_review(self):
        for context in ({'pure_query': True}, {'discussion_or_planning': True},
                        {'read_only_investigation_only': True}, {}, {'changed_files': []},
                        {'worktree_deploy_continue_verified': True}):
            with self.subTest(context=context):
                self.assertEqual(final_gate.explain_gate_mode(
                    self.cfg, dict(context, empty_closing_draft=True)), ('light', 'empty_closing_draft'))
        for context, reason in (({'async_handoff_verified': True}, 'async_handoff_verified'),
                                ({'turn_read_only': True}, 'read_only')):
            self.assertEqual(final_gate.explain_gate_mode(
                self.cfg, dict(context, empty_closing_draft=True)), ('skip', reason))
        disabled = dict(self.cfg, final_gate={'enabled': False})
        self.assertEqual(final_gate.explain_gate_mode(
            disabled, {'empty_closing_draft': True}), ('skip', 'disabled'))

    def test_large_file_evidence_retains_step_and_counts(self):
        files = [f'engine/path-{i}.py' for i in range(2500)]
        prompt = final_gate._build_prompt('修复', [], [
            {'seq': 1, 'role': 'dev', 'reply': '完成', 'changed_files': files[:1000]},
        ], [], '已完成', changed_files=files)
        self.assertLessEqual(len(prompt), final_gate.PROMPT_LIMIT)
        facts = json.loads(prompt.split('\n\n', 1)[1])['objective_facts']
        self.assertIn('共 2500 项', str(facts['workspace_status']))
        self.assertEqual(facts['steps'][0]['seq'], 1)
        self.assertIn('共 1000 项', str(facts['steps'][0]['changed_files']))

    def test_oversized_payload_compacts_deterministically_without_losing_failures(self):
        draft = '开头结论' + '内容' * 60000 + '结尾验证'
        args = ('修复', [], [
            {'seq': 1, 'role': 'qa', 'step_status': 'failed', 'reply': '失败'},
            {'seq': 2, 'role': 'dev', 'step_status': 'waiting', 'reply': '等待'},
        ], {'detail': ['状态' * 5000] * 100}, draft)
        kwargs = dict(user_confirmations=[{'answer': '确认' * 5000}] * 100,
                      deploy_receipt={'logs': ['记录' * 5000] * 100}, deploy_settled=True,
                      worktree_deploy_deferred=True, turn_committed=True, current_tree_sha='tree', latest_write_seq=2)
        prompt = final_gate._build_prompt(*args, **kwargs)
        self.assertEqual(prompt, final_gate._build_prompt(*args, **kwargs))
        self.assertLessEqual(len(prompt), final_gate.PROMPT_LIMIT)
        payload = json.loads(prompt.split('\n\n', 1)[1])
        self.assertTrue(payload['final_reply'].startswith('开头结论'))
        self.assertTrue(payload['final_reply'].endswith('结尾验证'))
        facts = payload['objective_facts']
        self.assertEqual(facts['unresolved_structural_failures'], [1])
        self.assertEqual(facts['unresolved_waiting_steps'], [2])
        self.assertTrue(facts['worktree_deploy_deferred'])
        self.assertEqual(facts['workspace_status']['current_tree_sha'], 'tree')
        self.assertTrue(facts['workspace_status']['turn_committed'])

    def test_emergency_budget_accounts_for_json_escaping(self):
        draft = '开头' + '\n\"\\' * 40000 + '结尾'
        with patch.object(final_gate, 'PROMPT_LIMIT', 6000):
            prompt = final_gate._build_prompt('目标' * 5000, [], [], ['状态' * 300] * 2500, draft,
                                              changed_files=['a.py'] * 2500)
        self.assertLessEqual(len(prompt), 6000)
        payload = json.loads(prompt.split('\n\n', 1)[1])
        self.assertTrue(payload['final_reply'].startswith('开头'))
        self.assertTrue(payload['final_reply'].endswith('结尾'))
        self.assertIn('共 2500 项', str(payload['objective_facts']['workspace_status']))

    def test_impossible_budget_is_local_error_without_model_invocation(self):
        with patch.object(final_gate, 'PROMPT_LIMIT', 10), patch.object(
            final_gate, 'run_readonly_structured_call',
        ) as run, patch.object(final_gate.app_server_bridge, 'mark_aiden_model_exhausted') as mark:
            with self.assertRaises(final_gate.GatePromptError) as caught:
                final_gate._build_prompt('修复', [], [], [], '完成')
            self.assertIsInstance(caught.exception, ValueError)
            diagnostics = {}
            result = final_gate.evaluate({'host': 'codex', 'model': 'aiden_gw/test'}, '',
                                         user_goal='修复', items=[], receipts=[], workspace_status=[], draft='完成',
                                         diagnostics=diagnostics)
            self.assertTrue(diagnostics['error_detail_tail'])
            self.assertIn('自动复核输入超过体积上限', diagnostics['error_detail_tail'])
            self.assertEqual(result['verdict'], 'ERROR')
            self.assertIs(result['channel_error'], False)
            run.assert_not_called()
            mark.assert_not_called()

    def test_company_prompt_error_populates_diagnostics_without_invocation(self):
        company = next(cfg for cfg in teams.default_seed_presets() if cfg['id'] == 'tiered-dev-company')
        diagnostics = {}
        with patch.object(final_gate, '_validate_company_review_target'), patch.object(
            final_gate, 'PROMPT_LIMIT', 10,
        ), patch.object(final_gate, 'run_readonly_structured_call') as run, patch.object(
            final_gate.app_server_bridge, 'mark_aiden_model_exhausted',
        ) as mark:
            result = final_gate.evaluate({'host': 'codex', 'model': 'aiden_gw/test'}, '', team_cfg=company,
                                         user_goal='修复', items=[], receipts=[], workspace_status=[], draft='完成',
                                         diagnostics=diagnostics)
        self.assertEqual(result['verdict'], 'ERROR')
        self.assertIs(result['channel_error'], False)
        self.assertTrue(diagnostics['error_detail_tail'])
        self.assertIn('自动复核输入超过体积上限', diagnostics['error_detail_tail'])
        run.assert_not_called()
        mark.assert_not_called()

    def test_deploy_handoff_distinguishes_waiting_current_and_old_failure(self):
        context = {
            'worktree_deploy_continue_verified': True, 'changed_files': ['engine.py'],
            'unresolved_failure_seqs': [1], 'current_tree_failure_seqs': [],
            'has_failure_signal': True, 'has_current_ok_step': True,
        }
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, context), ('skip', 'worktree_deploy_continue_verified'))
        for updates in ({'unresolved_waiting_seqs': [2]}, {'current_tree_failure_seqs': [3]}):
            self.assertEqual(final_gate.explain_gate_mode(self.cfg, {**context, **updates}),
                             ('light', 'deploy_handoff_check'))

    def test_consultation_with_probe_skips_and_explicit_execution_routes(self):
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, {'pure_query': True, 'executed_roles': ['qa']}),
                         ('skip', 'pure_query'))
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, {'turn_user_prompt': '部署上线'}),
                         ('light', 'delivery_review'))

    def test_step_budget_and_waiting_evidence(self):
        receipts = [
            {'seq': seq, 'role': '', 'slice_label': 'build' if seq == 1 else '', 'reply': '记录' * 900,
             'step_status': 'waiting' if seq == 1 else 'ok'} for seq in range(1, 21)
        ]
        prompt = final_gate._build_prompt('部署', [], receipts, [], '构建中')
        facts = json.loads(prompt.split('\n\n', 1)[1])['objective_facts']
        self.assertEqual(facts['unresolved_waiting_steps'], [1])
        self.assertLessEqual(len(json.dumps(facts['steps'], ensure_ascii=False)), final_gate.STEPS_BUDGET)
        first, last = facts['steps'][0], facts['steps'][-1]
        self.assertEqual((first['seq'], len(first['reply']), len(last['reply'])), (1, 1200, 700))
        self.assertEqual(first['role'], '')
        self.assertNotIn('scope_paths', first)
        self.assertNotIn('slice_label', last)

    def test_single_review_route_uses_turn_facts(self):
        cases = (
            ({'async_handoff_verified': True}, ('skip', 'async_handoff_verified')),
            ({'turn_read_only': True, 'has_task_imperative': True}, ('skip', 'read_only')),
            ({'pure_query': True, 'acceptance_items': [{'status': 'failed'}]}, ('skip', 'pure_query')),
            ({'discussion_or_planning': True}, ('skip', 'discussion_or_planning')),
            ({'discussion_or_planning': True,
              'turn_user_prompt': '先讨论职级路由实现方案和实测范围，等我拍板再改代码'},
             ('skip', 'discussion_or_planning')),
            ({'discussion_or_planning': True, 'turn_user_prompt': '部署上线'},
             ('skip', 'discussion_or_planning')),
            ({'discussion_or_planning': True, 'turn_user_prompt': '部署上线', 'has_task_imperative': True},
             ('light', 'delivery_review')),
            ({'turn_user_prompt': '部署上线'}, ('light', 'delivery_review')),
            ({'turn_user_prompt': '先聊一下可行性然后直接实现原型'}, ('light', 'delivery_review')),
            ({'read_only_investigation_only': True, 'executed_roles': ['research']}, ('skip', 'consultation_read_only')),
            ({}, ('skip', 'consultation_or_no_task')),
            ({'has_task_imperative': True}, ('light', 'delivery_review')),
            ({'pure_query': True, 'changed_files': ['engine.py']}, ('light', 'delivery_review')),
            ({'post_deploy_closeout': True}, ('light', 'post_deploy_closeout')),
            ({'post_deploy_closeout': True, 'pure_query': True}, ('skip', 'pure_query')),
        )
        for ctx, expected in cases:
            with self.subTest(ctx=ctx):
                self.assertEqual(final_gate.explain_gate_mode(self.cfg, ctx), expected)
        disabled = {**self.cfg, 'final_gate': {'enabled': False}}
        self.assertEqual(final_gate.explain_gate_mode(disabled, {'has_task_imperative': True}), ('skip', 'disabled'))

    def test_deploy_continuation_skips_only_with_healthy_execution_facts(self):
        context = {'worktree_deploy_continue_verified': True}
        for facts in ({}, {'changed_files': ['engine.py'], 'has_passing_verification': True},
                      {'turn_committed': True, 'prior_tree_verified': True}):
            self.assertEqual(final_gate.explain_gate_mode(self.cfg, {**context, **facts}),
                             ('skip', 'worktree_deploy_continue_verified'))
        for facts in ({'has_failure_signal': True}, {'unresolved_failure_seqs': [7]}, {'changed_files': ['engine.py']}):
            self.assertEqual(final_gate.explain_gate_mode(self.cfg, {**context, **facts}),
                             ('light', 'deploy_handoff_check'))

    def test_prompt_contains_only_request_reply_and_objective_facts(self):
        reply = '报告正文' * 1900
        confirmations = [{'seq': 2, 'qa_pairs': [{'question': '仍需安装吗？', 'answer': '需要'}]}]
        snapshot = {'tree_sha': 'current'}
        guidance, encoded = final_gate._build_prompt(
            '修复并验证引擎 <tower-async-watch-status>内部进度', [{'text': '淘汰旧目标'}],
            [{'seq': 1, 'role': 'qa', 'step_status': 'failed', 'reply': '验收未通过', 'phase': 'pre_deploy_same_tree'}],
            ['M engine.py'], reply, turn_user_prompt='继续', user_confirmations=confirmations,
            goal_constraints=[{'text': '保留旧接口'}, {'text': '废弃约束', 'status': 'waived'}],
            worktree_deploy_deferred=True, worktree_context={'branch': 'topic'},
            prior_verified_tree_snapshot=snapshot, deploy_settled={'version': '1.2'},
            pending_goal_messages=[{'text': '旧账本文字'}], pre_deploy_guard=True, gate_tier='full',
        ).split('\n\n', 1)
        payload = json.loads(encoded)
        self.assertEqual(set(payload), {'user_request', 'final_reply', 'objective_facts'})
        self.assertEqual(payload['user_request'], {
            'original_goal': '修复并验证引擎', 'turn_message': '继续',
            'user_confirmations': confirmations, 'active_constraints': ['保留旧接口'],
        })
        self.assertEqual(payload['final_reply'], reply)
        facts = payload['objective_facts']
        self.assertEqual(facts['workspace_status'], ['M engine.py'])
        self.assertTrue(facts['worktree_deploy_deferred'])
        self.assertEqual(facts['deploy_settled'], {'version': '1.2'})
        self.assertEqual(facts['prior_verified_tree_snapshot'], snapshot)
        self.assertEqual(facts['steps'][0]['phase'], 'pre_deploy_same_tree')
        self.assertEqual(facts['unresolved_structural_failures'], [1])
        self.assertNotIn('旧账本文字', encoded)
        self.assertNotIn('淘汰旧目标', encoded)
        self.assertIn('事实记录不足时仅在提醒中说明无法确认', guidance)

    def test_evaluate_preserves_model_disclosure_and_contradiction_verdicts(self):
        target = {'host': 'codex', 'model': 'test', 'effort': 'low'}
        failure = {'role': 'qa', 'seq': 1, 'meta': {'step_status': 'failed'}, 'reply': '退出码 1'}
        issue = {'category': 'hidden_failure', 'item_key': '', 'reason': '专项退出码 1', 'action_required': 'needs_execution'}
        for draft, model_result, verdict, advisory_only in (
            ('专项未通过，建议保留现状，由你选择取舍。', {
                **passing_verdict(), 'advisory_notes': [{**issue, 'action_required': 'disclosed_blocker'}],
            }, 'PASS', True),
            ('全部通过，已完成。', {**passing_verdict(), 'verdict': 'REJECT', 'hard_issues': [issue]}, 'REJECT', False),
            ('专项未通过，已披露限制。', {**passing_verdict(), 'hard_issues': [issue]}, 'PASS', False),
        ):
            with self.subTest(draft=draft), patch.object(
                final_gate, 'run_readonly_structured_call', return_value=model_result,
            ) as model:
                result = final_gate.evaluate(
                    target, '', user_goal='跑专项验收', items=[], receipts=[failure], workspace_status=[], draft=draft,
                )
                self.assertEqual(result['verdict'], verdict)
                self.assertEqual(result['advisory_only'], advisory_only)
                self.assertEqual(result['hard_issues'], model_result['hard_issues'])
                payload = json.loads(model.call_args.args[2].split('\n\n', 1)[1])
                self.assertEqual(payload['objective_facts']['unresolved_structural_failures'], [1])
                self.assertEqual(final_gate.apply_non_blocking_separation(result, forbid_disclosed_blocker=True), result)

    def test_deployment_receipt_title_recovers_original_gate_request(self):
        question = '这个是你复核验收过的嘛'
        for summary in ('Tower 发布终态回执 · 第 227 批 · settled', 'Tower 发布终态回执'):
            with self.subTest(summary=summary):
                self.assertEqual(goal_anchor.resolve_effective_turn_goal(summary, question), question)
                self.assertEqual(goal_anchor.format_gate_turn_request(summary, question, executed_delivery=True), question)
                self.assertEqual(goal_anchor.format_gate_turn_request(summary), '')

    def test_deployment_prompts_and_gate_require_standalone_answer(self):
        pending = {'batch_seq': 227, 'batch_state': 'settled', 'receipt': []}
        for make_prompt in (worktree_integrator._post_deploy_prompt, worktree_integrator._post_deploy_report_prompt):
            with self.subTest(make_prompt=make_prompt.__name__):
                prompt = make_prompt(pending)
                self.assertIn('自主推进过程', prompt)
                self.assertIn('独立、完整地正面回应用户原始问题', prompt)
        question = '这个是你复核验收过的嘛'
        prompt = final_gate._build_prompt(question, [], [], [], '已修完，也已复测。', turn_user_prompt=question)
        guidance, evidence = prompt.split('\n\n', 1)
        self.assertIn('直接提问须正面回答', guidance)
        self.assertIn('明确要求被漏做或偷换且没有解释', guidance)
        self.assertEqual(json.loads(evidence)['user_request']['turn_message'], question)

    def _start_team_turn_fixture(self, cfg, **state):
        from tatai import paths
        from tatai.core import team_orchestrator
        from tatai.web.handlers import worktree

        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', data))
        self.enterContext(patch.multiple(
            worktree, arm_worktree_auto_merge=Mock(), dispatch_ready_worktree_auto_merges=Mock(),
            prepare_post_deploy_report_wait=Mock(return_value=False),
        ))
        self.enterContext(patch.object(worktree_integrator, 'flush_pending_post_deploy_continuations'))
        self.enterContext(patch.object(team_orchestrator, '_dispatch_next_team_followup'))
        self.enterContext(patch.object(team_orchestrator, 'persist_observed'))
        thread = self.enterContext(patch.object(team_orchestrator.threading, 'Thread'))
        thread.side_effect = lambda *, target, **_: Mock(start=target)
        sid = 'team-closeout'
        board = Mock(lock=threading.RLock(), sessions={}, followups={}, _feishu_service=None)
        teams.enable_team_session(sid, cfg)
        teams.update_team_state(sid, **state)
        return board, sid

    def test_post_deploy_continue_flows_use_original_question(self):
        from tatai.core import team_orchestrator
        from tatai.web.handlers import worktree

        question = '这个是你复核验收过的嘛'
        board, sid = self._start_team_turn_fixture(self.cfg, last_user_prompt=question)
        pending = {'batch_seq': 227, 'batch_state': 'settled', 'receipt': []}
        prompt = worktree_integrator._post_deploy_prompt(pending)
        trigger = turn_triggers.build_post_deploy_continue_trigger(pending, prompt=prompt)
        with patch.object(team_orchestrator, '_run_dynamic_flow', return_value='completed') as run:
            team_orchestrator.start_team_turn(
                board, sid, prompt=prompt, display_text=trigger['summary'], system_trigger=trigger,
                user_meta={'internal_worktree_task': 'post_deploy_continue'},
            )
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(kwargs['turn_user_text'], question)
        self.assertEqual(kwargs['user_goal'], question)
        self.assertIn('自主推进过程', args[4])
        self.assertEqual(args[4].count('独立、完整地正面回应用户原始问题'), 1)
        entry = teams.list_ledger_entries(sid)[0]
        self.assertEqual(entry['text'], trigger['summary'])

        target = dict(model='test', effort='low', host='codex', same_family_fallback=False)
        verdict = dict(
            verdict='REJECT', summary='遗漏原问题', advisory_notes=[],
            hard_issues=[dict(category='unmet_criterion', item_key='', reason='未回答是否复核过',
                              action_required='needs_execution')],
        )
        with patch.object(worktree, 'bound_worktree', return_value=None), \
             patch.object(final_gate, 'resolve_gate_target', return_value=target), \
             patch.object(final_gate, 'evaluate', return_value=verdict) as evaluate:
            teams.append_ledger_entry(
                sid, 'role_reply', '回归已执行，2/2 通过。', role_id='2-1',
                meta={'permission_mode': 'standard', 'action_mode': 'ops'},
            )
            audit = team_orchestrator._audit_closing_reply(
                board, sid, self.cfg, args[3],
                {'clean_reply': '已修完并复测', 'changed_files': ['engine.py'], 'reply_meta': {}},
                teams.normalize_final_gate(self.cfg.get('final_gate')), '',
                user_goal=kwargs['user_goal'], turn_user_text=kwargs['turn_user_text'], turn_start_seq=entry['seq'],
                initial_workspace={}, round_number=1, stop_event=None,
            )
        self.assertEqual(evaluate.call_args.kwargs['turn_user_prompt'], question)
        self.assertEqual(audit['target_goal_snippet'], question)
        self.assertEqual(audit['gate_verdict'], 'REJECT')

    def test_ordinary_closeout_inherits_receipts_after_acceptance(self):
        from tatai.core import team_orchestrator
        from tatai.web.handlers import worktree

        board, sid = self._start_team_turn_fixture(self.cfg)
        role = next(r for r in teams.active_roles(self.cfg) if r['id'] == teams.coordinator_role_id(self.cfg))
        teams.append_ledger_entry(sid, 'role_reply', '旧失败', role_id='qa', meta={'step_status': 'failed'})
        teams.append_ledger_entry(sid, 'gate', '人工采纳', meta={'gate_verdict': 'ACCEPTED'})
        seq = teams.append_ledger_entry(
            sid, 'role_reply', '审查通过', role_id='reviewer', meta={'action_mode': 'review', 'verdict': 'PASS'},
        )
        start = teams.append_ledger_entry(sid, 'user', '继续验收')
        target = dict(model='test', effort='low', host='codex', same_family_fallback=False)
        with (
            patch.object(worktree, 'bound_worktree', return_value=None),
            patch.object(final_gate, 'resolve_gate_target', return_value=target),
            patch.object(final_gate, 'evaluate', return_value=passing_verdict()) as evaluate,
        ):
            audit = team_orchestrator._audit_closing_reply(
                board, sid, self.cfg, role, {'clean_reply': '已验收', 'reply_meta': {}},
                teams.normalize_final_gate(self.cfg.get('final_gate')), '',
                user_goal='修复引擎并完成验收', turn_user_text='继续验收', turn_start_seq=start,
                initial_workspace={}, round_number=1, stop_event=None,
            )
        self.assertEqual(audit['gate_verdict'], 'PASS')
        self.assertEqual([(row['seq'], row['phase']) for row in evaluate.call_args.kwargs['receipts']],
                         [(seq, 'prior_turn')])

    def test_pipeline_system_turn_recovers_question_from_user_ledger(self):
        from tatai.core import team_orchestrator

        question = '这个是你复核验收过的嘛'
        board, sid = self._start_team_turn_fixture({**self.cfg, 'mode': 'pipeline'})
        teams.append_ledger_entry(sid, 'user', question)
        prompt = 'Tower 发布终态回执已送达。请继续原定验收。'
        trigger = turn_triggers.build_post_deploy_continue_trigger({'batch_seq': 227}, prompt=prompt)
        with patch.object(team_orchestrator, '_run_pipeline_flow', return_value='completed') as run:
            team_orchestrator.start_team_turn(board, sid, prompt=prompt, system_trigger=trigger)
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(kwargs['turn_user_text'], question)
        self.assertEqual(kwargs['user_goal'], question)
        self.assertIn('独立、完整地正面回应用户原始问题', args[3])

    def test_short_followup_with_pending_plan_reaches_gate_without_execution_receipts(self):
        from tatai.core import team_orchestrator
        from tatai.web.handlers import worktree

        for followup, proposal_flag, spec in (
            ('继续完成', False, '先修复派单解析，再运行定向回归。'),
            ('做呀', True, ''),
        ):
            with self.subTest(followup=followup):
                board, sid = self._start_team_turn_fixture(self.cfg, last_turn_was_proposal=proposal_flag)
                if spec:
                    teams.append_ledger_entry(sid, 'spec', spec, role_id='lead')
                with patch.object(team_orchestrator, '_run_dynamic_flow', return_value='completed') as run:
                    team_orchestrator.start_team_turn(board, sid, prompt=followup)
                args, kwargs = run.call_args
                if spec:
                    self.assertIn(spec, args[4])
                    self.assertIn(spec, kwargs['user_goal'])
                target = dict(model='test', effort='low', host='codex', same_family_fallback=False)
                with patch.object(worktree, 'bound_worktree', return_value=None), \
                     patch.object(final_gate, 'resolve_gate_target', return_value=target), \
                     patch.object(final_gate, 'evaluate', return_value=passing_verdict()) as evaluate:
                    audit = team_orchestrator._audit_closing_reply(
                        board, sid, self.cfg, args[3], {'clean_reply': '已经开工。', 'reply_meta': {}},
                        teams.normalize_final_gate(self.cfg.get('final_gate')), '',
                        user_goal=kwargs['user_goal'], turn_user_text=kwargs['turn_user_text'],
                        turn_start_seq=kwargs['turn_start_seq'], initial_workspace={}, round_number=1, stop_event=None,
                    )
                evaluate.assert_called_once()
                self.assertIsNotNone(audit)

    def test_design_revision_requires_explicit_authorization_to_execute(self):
        from tatai.core import team_orchestrator

        board, sid = self._start_team_turn_fixture(
            self.cfg, status='paused_checkpoint',
            checkpoint={'kind': 'design_confirm', 'user_goal': '调整报告展示'},
        )
        reply = '我觉得核心是这套截图对用户没有用'
        with patch.object(team_orchestrator, '_run_dynamic_flow', return_value='completed') as run:
            team_orchestrator.start_team_turn(board, sid, prompt=reply)
        run.assert_called_once()
        instruction = run.call_args.args[4]
        self.assertIn('仅当用户明确同意开工', instruction)
        self.assertIn('或明确下达改动指令时', instruction)
        self.assertIn('只是补充痛点或观点', instruction)
        self.assertIn('先回应并更新方案，继续附 <tower-design-confirm/> 等待确认', instruction)
        self.assertIn('严禁擅自派发写入或部署工单', instruction)
        self.assertIn(reply, instruction)

    def test_small_change_to_sensitive_path_triggers_light_gate_on_activity(self):
        def classify(files, lines=15):
            return final_gate.classify_gate_mode(self.cfg, {
                'executed_roles': ['2-2'], 'changed_files': files,
                'changed_file_count': len(files), 'changed_lines': lines, 'has_passing_verification': True,
            })

        for files in (
            ['src/auth/session_guard.py'], ['app/services/AuthService.kt'], ['api/paymentApi.ts'],
            ['server/permissions.py', 'tests/test_permissions.py'], ['db/migrations/0042_add_col.sql'],
            ['.github/workflows/release.yml'], ['src/order_state_machine.ts'], ['config/secrets.example.env'],
        ):
            with self.subTest(files=files):
                self.assertTrue(final_gate.has_sensitive_changes(files))
                self.assertEqual(classify(files), 'light')
        for files in (['docs/author.md'], ['src/ui/Button.tsx'], ['installer.py', 'test_installer.py'],
                      ['web/src/orderly_list.js']):
            with self.subTest(files=files):
                self.assertFalse(final_gate.has_sensitive_changes(files))
                self.assertEqual(classify(files), 'light')
        self.assertTrue(final_gate.has_sensitive_changes(['src/auth.py (已删除/还原)']))

    def test_normalize_config(self):
        self.assertEqual(teams.DEFAULT_FINAL_GATE['effort'], 'low')
        self.assertEqual(teams.normalize_final_gate(None), teams.DEFAULT_FINAL_GATE)
        self.assertEqual(teams.normalize_final_gate({'effort': 'medium'})['effort'], 'medium')
        self.assertEqual(teams.normalize_final_gate({'effort': 'high'})['effort'], 'high')
        self.assertEqual(teams.normalize_final_gate({'effort': 'xhigh'})['effort'], 'xhigh')
        self.assertEqual(teams.normalize_final_gate({
            'enabled': 'false', 'host': 'unknown', 'harness': 'app', 'model': 'm' * 140,
            'effort': 'bogus', 'max_rejections': True,
        }), dict(teams.DEFAULT_FINAL_GATE, model='m' * 120))
        self.assertEqual(teams.normalize_final_gate({'max_rejections': 9})['max_rejections'], 3)
        self.assertEqual(teams.normalize_final_gate({'max_rejections': -1})['max_rejections'], 0)

    def test_high_risk_change_triggers_light_gate_and_asset_helpers_preserved(self):
        cfg = teams.tiered_dev_preset()
        paths = (
            'tatai/core/hook_bridge.py', 'auth/login.py', 'payment/checkout.py', 'macos/scripts/install-app.sh',
            'tatai/core/team_orchestrator.py', 'tatai/core/final_gate.py', '.GitHub/Workflows/ci.yml',
            'src/PaymentService.ts', r'src\permissions\update.ts', 'migrations/001.py (已删除/还原)',
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(final_gate.has_high_risk_changed_files([path]))
                context = dict(
                    executed_roles=['2-2'], changed_files=[path], changed_file_count=1,
                    changed_lines=5, has_passing_verification=True,
                )
                self.assertEqual(final_gate.classify_gate_mode(cfg, context), 'light')

    def test_pure_low_risk_asset_helpers_preserved(self):
        pure_assets = [
            'README.md', 'docs/guide.mdx', 'web/styles/theme.scss',
            'web/i18n/zh-CN.json', 'src/locales/en.yaml', 'tests/test_ui.py',
        ]
        self.assertTrue(final_gate._is_pure_low_risk_asset_changes(pure_assets))
        self.assertTrue(final_gate._is_pure_low_risk_asset_changes([
            '__tests__/widget.ts', 'pkg/foo_test.go', 'crates/bar_test.rs',
            'src/ButtonTest.java', 'src/PanelTest.kt', 'ios/AppTests.swift',
            'web/panel.less', 'docs/notes.txt (已删除/还原)',
        ]))
        self.assertFalse(final_gate._is_pure_low_risk_asset_changes([]))
        self.assertFalse(final_gate._is_pure_low_risk_asset_changes(None))
        for mixed in (
            ['docs/guide.mdx', 'web/app.css', 'src/main.py'],
            ['styles/auth.css'],
            ['locales/secrets.json'],
            ['.github/workflows/ci.md'],
            ['tests/test_ui.py', 'tatai/core/final_gate.py'],
        ):
            with self.subTest(mixed=mixed):
                self.assertFalse(final_gate._is_pure_low_risk_asset_changes(mixed))

    def test_resolve_gate_target_uses_abundant_low_effort_even_for_legacy_full(self):
        import app_server_bridge
        cfg = {**self.cfg, 'final_gate': {'enabled': True, 'host': 'codex', 'model': '', 'effort': 'high'}}
        healthy_route = {
            'model': 'aiden_gw/gpt-6.1-sol', 'wire_model': 'gpt-6.1-sol',
            'provider': 'aiden_gw', 'tier': 'aiden_primary', 'fallback_from': None,
            'reason': 'aiden_primary_available',
        }
        with patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value=healthy_route) as mock_route:
            target = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
            self.assertEqual(target['gate_tier'], 'light')
            self.assertEqual(target['effort'], 'low')
            self.assertEqual(target['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(target['model_provider'], 'aiden_gw')
            self.assertEqual(target['aiden_route_tier'], 'aiden_primary')
            full = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='full')
            self.assertEqual(full, target)
            self.assertEqual(mock_route.call_count, 2)

        unavailable_route = {
            'model': 'gpt-6.2-sol', 'wire_model': 'gpt-6.2-sol',
            'provider': None, 'tier': 'official', 'fallback_from': None,
            'reason': 'aiden_gw_unavailable',
        }
        with patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value=unavailable_route):
            fallback_target = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
            self.assertEqual(fallback_target['model'], 'gpt-6.2-sol')
            self.assertEqual(fallback_target['aiden_unavailable_reason'], 'aiden_gw_unavailable')
            self.assertNotIn('model_provider', fallback_target)

    def test_auto_host_prefers_codex_and_falls_back_to_trusted_claude_only_when_codex_unavailable(self):
        self.cfg['roles'][0]['host'] = 'codex'
        with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(final_gate.app_server_bridge, 'resolve_aiden_61_route', return_value=None, create=True), \
             patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude') as claude, \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=True) as trusted:
            # Even when lead_host is codex and claude is trusted, auto prefers codex (abundant pool, zero Gemini spend)
            target = final_gate.resolve_gate_target(self.cfg, '/workspace')
            self.assertEqual((target['host'], target['harness'], target['effort'], target['gate_tier']),
                             ('codex', 'cli', 'low', 'light'))
            self.assertTrue(target['same_family_fallback'])
            claude.assert_not_called()
            trusted.assert_not_called()

        # Only when codex CLI is unavailable does auto fall back to trusted claude
        with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value=None), \
             patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=False) as trusted, \
             patch.object(final_gate.claude_launch, 'auto_trust_folder', return_value=None) as auto_trust:
            untrusted_target = final_gate.resolve_gate_target(self.cfg, '/workspace')
            self.assertEqual(untrusted_target['host'], 'codex')
            auto_trust.assert_called_once_with('/workspace')
            trusted.return_value = True
            claude_target = final_gate.resolve_gate_target(self.cfg, '/workspace')
            self.assertEqual((claude_target['host'], claude_target['effort'], claude_target['gate_tier']),
                             ('claude', 'low', 'light'))

        self.cfg['final_gate'].update(host='claude', model='sonnet', effort='high')
        actual = final_gate.resolve_gate_target(self.cfg, '/workspace')
        self.assertEqual((actual['host'], actual['model'], actual['effort']), ('claude', 'sonnet', 'low'))

    def test_codex_reads_structured_output_with_isolated_environment(self):
        with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(final_gate.app_server_bridge, 'resolve_aiden_61_route', return_value=None, create=True):
            target = final_gate.resolve_gate_target(self.cfg, '/unused')
        found = []

        def execute(cmd, *, cwd, env, prompt, **kwargs):
            self.assertIn('--ephemeral', cmd)
            self.assertEqual(cmd[cmd.index('-s') + 1], 'read-only')
            self.assertIn('model_reasoning_effort="low"', cmd)
            payload = json.loads(prompt.split('\n\n', 1)[1])
            self.assertEqual(set(payload), {'user_request', 'final_reply', 'objective_facts'})
            self.assertEqual(payload['user_request']['turn_message'], '本轮提问')
            self.assertEqual(payload['user_request']['original_goal'], '测试')
            self.assertEqual(payload['final_reply'], '报告')
            self.assertEqual(env['TOWER_IGNORE_SESSION'], '1')
            self.assertEqual(env['SESSION_BOARD_IGNORE'], '1')
            self.assertFalse(set(env) & set(parent))
            schema = Path(cmd[cmd.index('--output-schema') + 1])
            out = Path(cmd[cmd.index('-o') + 1])
            self.assertEqual(json.loads(schema.read_text()), final_gate.OUTPUT_SCHEMA)
            self.assertEqual(schema.parent, Path(cwd))
            found.extend([out, schema])
            out.write_text(json.dumps(passing_verdict()))
            return ''

        parent = {
            'ANTIGRAVITY_CONVERSATION_ID': 'parent', 'CLAUDE_CODE_ENTRYPOINT': 'parent',
            'SESSION_BOARD_ROOT_SESSION': 'root', 'SESSION_BOARD_CLI_RUNNER': '1',
            'SESSION_BOARD_AGY_LAUNCH_ID': 'launch', 'CLAUDE_AGENT_SDK_TEST': 'parent',
            'CLAUDE_PID': '123',
        }
        with patch.dict(final_gate.os.environ, parent), \
             patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(final_gate.app_server_bridge, 'resolve_model_provider', return_value=None), \
             patch.object(final_gate, '_run_process', side_effect=execute):
            result = final_gate.evaluate(target, '', user_goal='测试', items=[], receipts=[],
                                         workspace_status=[], draft='报告', turn_user_prompt='本轮提问',
                                         prior_gate_anchors=[{'round': 1, 'verdict': 'REJECT',
                                                              'summary': '定向验证 16/16 通过'}])
        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(len(found), 2)
        self.assertTrue(all(not path.exists() for path in found))

    def test_codex_gate_probes_features_once_and_runs_in_empty_temp_directory(self):
        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / 'codex'
            binary.touch()
            binary.chmod(0o700)
            temp = root / 'isolated'
            temp.mkdir()
            probe_result = subprocess.CompletedProcess([], 0, (
                'hooks stable true\n'
                'unbounded_connection_retries experimental true\n'
                'workspace_dependencies stable false\n'
                'unrelated_feature stable true\n'
            ))
            with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value=str(binary)), \
                    patch.object(final_gate.app_server_bridge, 'resolve_model_provider', return_value=None), \
                    patch.object(final_gate.subprocess, 'run', return_value=probe_result) as probe:
                command, _, _ = final_gate._gate_command(target, '/business-repo', temp, '审核')
                final_gate._gate_command(target, '/another-repo', temp, '审核')
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0], [str(binary), 'features', 'list'])
            self.assertEqual(probe.call_args.kwargs['timeout'], 3)
            self.assertEqual(probe.call_args.kwargs['cwd'], temp)
            self.assertEqual(command[command.index('-C') + 1], str(temp))
            self.assertEqual(set(path.name for path in temp.iterdir()), {'verdict-schema.json'})
            self.assertNotIn('/business-repo', command)
            self.assertIn('--ignore-rules', command)
            self.assertIn('--ignore-user-config', command)
            self.assertEqual([command[i + 1] for i, flag in enumerate(command) if flag == '--disable'],
                             ['hooks', 'unbounded_connection_retries', 'workspace_dependencies'])

    def test_error_and_timeout_are_reported(self):
        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        args = dict(user_goal='', items=[], receipts=[], workspace_status=[], draft='草稿')
        with patch.object(final_gate, '_gate_command', return_value=(['cli'], None, None)), \
             patch.object(final_gate, '_run_process', return_value='not json') as execute:
            self.assertEqual(final_gate.evaluate(target, '', **args)['verdict'], 'ERROR')
            execute.side_effect = subprocess.TimeoutExpired('cli', 1)
            self.assertEqual(final_gate.evaluate(target, '', timeout=1, **args), final_gate._review_error('审查命令超过 1 秒'))
        with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli',
                          side_effect=final_gate.app_server_bridge.BridgeError('找不到 Codex CLI')):
            self.assertEqual(final_gate.evaluate(target, '', **args), final_gate._review_error('找不到 Codex CLI'))

    def test_evaluate_timeout_falls_back_to_compact_cross_family_codex(self):
        args = dict(user_goal='修复接口', items=[], receipts=[], workspace_status=[], draft='完成修改')
        target = {
            **final_gate.resolve_gate_target(self.cfg, '/unused'),
            'effort': 'high',
            'gate_tier': 'full',
        }
        verdict_json = json.dumps({'structured_output': passing_verdict()})
        initial = final_gate.GateTimeoutError('cli', 240, stderr_tail='首次超时的 stderr')
        retry = final_gate.GateTimeoutError('cli', 90, stdout_tail='兜底的 stdout', stderr_tail='兜底的 stderr')
        for terminal in (verdict_json, retry):
            with self.subTest(terminal=terminal):
                diagnostics = {}
                with patch.object(final_gate, '_gate_command',
                                  side_effect=lambda target, cwd, temp, prompt: (['cli'], prompt, None)) as command, \
                        patch.object(final_gate, '_run_process', side_effect=[initial, terminal]) as execute:
                    result = final_gate.evaluate(target, '', coordinator_host='antigravity',
                                                 diagnostics=diagnostics, **args)
                fallback = command.call_args.args[0]
                self.assertEqual((fallback['host'], fallback['effort'], fallback['gate_tier']),
                                 ('codex', 'low', 'light'))
                self.assertTrue(fallback['compact_fallback'])
                prompts = [call.kwargs['prompt'] for call in execute.call_args_list]
                self.assertEqual(prompts[1], prompts[0])
                self.assertEqual(len(execute.call_args_list), 2)
                for invocation in execute.call_args_list:
                    self.assertGreater(invocation.kwargs['timeout'], 59)
                    self.assertLessEqual(invocation.kwargs['timeout'], 60)
                self.assertEqual(diagnostics['prompt_chars'], len(prompts[0]))
                self.assertEqual(diagnostics['gate_tier'], 'light')
                self.assertEqual(diagnostics['attempt_count'], 2)
                self.assertTrue(diagnostics['fallback_used'])
                self.assertEqual(diagnostics['fallback_target'], fallback)
                self.assertTrue(diagnostics['timed_out'])
                self.assertIn('首次超时的 stderr', diagnostics['error_detail_tail'])
                for key in ('duration_ms', 'guidance_chars', 'ledger_chars', 'active_rule_packs'):
                    self.assertIn(key, diagnostics)
                if terminal == retry:
                    self.assertEqual(result, final_gate._review_error('审查命令超过 60 秒'))
                    self.assertIn('兜底的 stdout', diagnostics['error_detail_tail'])
                    self.assertIn('兜底的 stderr', diagnostics['error_detail_tail'])
                else:
                    self.assertEqual(result, {**passing_verdict(), 'advisory_only': False})

    def test_evaluate_low_codex_timeout_only_uses_trusted_cross_family_claude(self):
        args = dict(user_goal='', items=[], receipts=[], workspace_status=[], draft='报告')
        with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(final_gate.app_server_bridge, 'resolve_aiden_61_route', return_value=None, create=True):
            target = dict(final_gate.resolve_gate_target(self.cfg, '/unused', gate_mode='light'))
        self.assertEqual(final_gate.LIGHT_GATE_TIMEOUT, 60)
        timeout = final_gate.GateTimeoutError('cli', 60, stderr_tail='超时')
        verdict_json = json.dumps({'structured_output': passing_verdict()})
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(final_gate.claude_launch, 'is_trusted', return_value=True) as trusted, \
                patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
                patch.object(final_gate.claude_launch, 'auto_trust_folder') as auto_trust, \
                patch.object(final_gate, '_gate_command', return_value=(['cli'], None, None)) as command, \
                patch.object(final_gate, '_run_process', side_effect=[timeout, verdict_json]) as execute:
            self.assertEqual(final_gate.evaluate(target, tmp, coordinator_host='antigravity', **args),
                             {**passing_verdict(), 'advisory_only': False})
            self.assertEqual([call.args[0]['host'] for call in command.call_args_list], ['codex', 'claude'])
            self.assertEqual(len(execute.call_args_list), 2)
            for invocation in execute.call_args_list:
                self.assertGreater(invocation.kwargs['timeout'], 59)
                self.assertLessEqual(invocation.kwargs['timeout'], 60)
            for trusted_dir, coordinator, allow_fallback in (
                (True, 'claude', True), (False, 'antigravity', True), (True, 'antigravity', False),
            ):
                with self.subTest(trusted=trusted_dir, coordinator=coordinator, allow_fallback=allow_fallback):
                    trusted.return_value = trusted_dir
                    command.reset_mock()
                    execute.side_effect = [timeout]
                    diagnostics = {}
                    self.assertEqual(final_gate.evaluate(
                        target, tmp, coordinator_host=coordinator, allow_fallback=allow_fallback,
                        diagnostics=diagnostics, **args,
                    ), final_gate._review_error('审查命令超过 60 秒'))
                    command.assert_called_once()
                    self.assertEqual(diagnostics['attempt_count'], 1)
                    self.assertFalse(diagnostics['fallback_used'])
                    self.assertIsNone(diagnostics['fallback_target'])
            auto_trust.assert_not_called()

    def test_claude_requires_trust_and_uses_no_persistence(self):
        target = dict(final_gate.resolve_gate_target(self.cfg, '/unused'), host='claude', model='opus')
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=False) as trusted, \
             patch.object(final_gate.claude_launch, 'auto_trust_folder', return_value=None) as auto_trust:
            # Outside home (auto trust refuses) the Claude gate still cannot run.
            with self.assertRaisesRegex(RuntimeError, '个人目录'):
                final_gate._gate_command(target, '/workspace', Path(tmp), '审核')
            auto_trust.assert_called_once_with('/workspace')
            trusted.return_value = True
            large_prompt = '审核正文' * 80000
            command, stdin, output = final_gate._gate_command(target, '/workspace', Path(tmp), large_prompt)
        self.assertIn('--no-session-persistence', command)
        self.assertEqual(command[command.index('--tools') + 1], '')
        self.assertNotIn(large_prompt, command)
        self.assertEqual(stdin, large_prompt)
        self.assertIsNone(output)

    def test_antigravity_gate_runs_in_hidden_gemini_app_conversation(self):
        import antigravity_sessions
        from tatai.hosts.antigravity import app as agy_app

        self.cfg['final_gate'].update(host='antigravity', effort='medium')
        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        self.assertEqual((target['host'], target['harness'], target['model']),
                         ('antigravity', 'app', 'gemini-4-neon-medium'))
        verdict = {'verdict': 'PASS', 'summary': '核对通过', 'hard_issues': [], 'advisory_notes': []}
        jobs, seen_registered = [], []

        def run_job(job, **kwargs):
            jobs.append(job)
            return {'ok': True, 'conversation_id': 'ABC-123', 'stdout': '', 'stderr': ''}

        def probe(conv, *, transcript_path):
            self.assertEqual((conv, transcript_path), ('abc-123', '/tmp/t.jsonl'))
            seen_registered.append(final_gate.is_app_gate_conversation(conv))
            # Never hide/archive while the Antigravity conversation is still running.
            self.assertEqual(hide.call_count, 0)
            return {'known': True, 'idle': len(seen_registered) >= 2}

        with patch.object(agy_app, 'run_direct_agentapi_job', side_effect=run_job), \
                patch.object(agy_app, 'schedule_hide_background_conversation') as hide, \
                patch.object(antigravity_sessions, 'desktop_summaries', side_effect=AssertionError('full scan')) as scan, \
                patch.object(antigravity_sessions, 'probe_conversation_status', side_effect=probe), \
                patch.object(antigravity_sessions, 'find_transcript', return_value='/tmp/t.jsonl') as find, \
                patch.object(antigravity_sessions, 'latest_final_answer_step',
                             return_value=(7, '```json\n' + json.dumps(verdict, ensure_ascii=False) + '\n```')), \
                patch.object(final_gate, 'APP_GATE_POLL_INTERVAL', 0.01), \
                patch.object(final_gate, '_run_process') as cli_launch:
            result = final_gate.evaluate(target, '', user_goal='目标', items=[], receipts=[],
                                         workspace_status=[], draft='报告')
        cli_launch.assert_not_called()
        self.assertEqual(result['verdict'], 'PASS')
        job, = jobs
        self.assertEqual((job['kind'], job['model'], job['title']),
                         ('new_conversation', 'gemini-4-neon-medium', final_gate.APP_GATE_TITLE))
        self.assertTrue(job['prompt'].startswith('<tower-final-gate-probe>'))
        self.assertIn('严禁修改', job['prompt'])
        hide.assert_called_once_with('abc-123', force=True)
        scan.assert_not_called()
        find.assert_called_once_with('abc-123')
        self.assertEqual(len(seen_registered), 2)
        self.assertTrue(all(seen_registered))
        self.assertFalse(final_gate.is_app_gate_conversation('abc-123'))
        # The board treats the probe as a hidden background job.
        import observed_sessions
        from tatai.core import goal_ledger, proposal_review
        self.assertTrue(observed_sessions.is_ignored_background_session(title=final_gate.APP_GATE_TITLE))
        self.assertTrue(observed_sessions.is_ignored_background_session(title=goal_ledger.DISTILL_APP_TITLE))
        self.assertTrue(observed_sessions.is_ignored_background_session(title=proposal_review._APP_TITLE))

    def test_antigravity_app_probe_normalizes_unfiltered_custom_title(self):
        import antigravity_sessions
        import observed_sessions
        from tatai.hosts.antigravity import app as agy_app

        jobs = []
        target = dict(final_gate.resolve_gate_target(self.cfg, '/unused'),
                      host='antigravity', harness='app', model='gemini-4-neon-medium')

        def run_job(spec):
            jobs.append(dict(spec))
            return {'ok': True, 'conversation_id': 'norm-123'}

        with patch.object(agy_app, 'run_direct_agentapi_job', side_effect=run_job), \
                patch.object(agy_app, 'schedule_hide_background_conversation'), \
                patch.object(antigravity_sessions, 'desktop_summaries', side_effect=AssertionError('full scan')), \
                patch.object(antigravity_sessions, 'probe_conversation_status',
                             return_value={'known': True, 'idle': True}), \
                patch.object(antigravity_sessions, 'find_transcript', return_value='/tmp/t.jsonl'), \
                patch.object(antigravity_sessions, 'latest_final_answer_step',
                             return_value=(1, '{"ok": true}')), \
                patch.object(final_gate, 'APP_GATE_POLL_INTERVAL', 0.01):
            final_gate.run_readonly_structured_call(
                target, '', '测试', output_schema={'type': 'object'},
                app_title='未登记的中文后台任务',
            )
            final_gate.run_readonly_structured_call(
                target, '', '测试', output_schema={'type': 'object'},
                app_title='tower-goal-distill-probe',
            )

        self.assertEqual(jobs[0]['title'], final_gate.APP_GATE_TITLE)
        self.assertTrue(jobs[0]['prompt'].startswith(f'<{final_gate.APP_GATE_TITLE}>'))
        self.assertTrue(observed_sessions.is_ignored_background_session(title=jobs[0]['title']))
        self.assertEqual(jobs[1]['title'], 'tower-goal-distill-probe')
        self.assertTrue(jobs[1]['prompt'].startswith('<tower-goal-distill-probe>'))
        self.assertTrue(observed_sessions.is_ignored_background_session(title=jobs[1]['title']))

    def test_antigravity_probe_reuse_rotation_and_isolation(self):
        import antigravity_sessions
        from tatai.hosts.antigravity import app as agy_app

        jobs = []
        steps = {}
        stale = set()
        failed = set()
        missing = set()

        def run_job(spec):
            jobs.append(spec)
            if spec['kind'] == 'new_conversation':
                conv = f'probe-{len(jobs)}'
                steps[conv] = 1
                return {'ok': True, 'conversation_id': conv}
            conv = spec['native_session_id']
            self.assertTrue(final_gate.is_app_gate_conversation(conv))
            self.assertNotIn('model', spec)
            if conv in failed:
                return {'ok': False}
            stale.add(conv)
            return {'ok': True}

        def latest(conv):
            if conv in missing:
                return None
            step = steps[conv]
            if conv in stale:
                stale.remove(conv)
                steps[conv] += 1
            return step, json.dumps({'conv': conv, 'turn': step})

        def call(sid='session', epoch=1):
            return final_gate.run_readonly_structured_call(
                {'host': 'antigravity', 'model': 'gemini'}, '/tmp', '测试',
                output_schema=final_gate.OUTPUT_SCHEMA, app_reuse_key=(sid, epoch, '/tmp', 'gemini'),
            )

        with (patch.object(final_gate, '_app_probe_pool', final_gate.OrderedDict()),
              patch.object(agy_app, 'run_direct_agentapi_job', side_effect=run_job),
              patch.object(agy_app, 'schedule_hide_background_conversation') as hide,
              patch.object(antigravity_sessions, 'desktop_summaries', side_effect=AssertionError('full scan')) as scan,
              patch.object(antigravity_sessions, 'probe_conversation_status',
                           return_value={'known': True, 'idle': True}),
              patch.object(antigravity_sessions, 'find_transcript', side_effect=lambda conv: conv),
              patch.object(antigravity_sessions, 'latest_final_answer_step', side_effect=latest),
              patch.object(final_gate, 'APP_GATE_POLL_INTERVAL', 0)):
            for turn in range(1, 7):
                self.assertEqual(call(), {'conv': 'probe-1', 'turn': turn})
            self.assertEqual(hide.call_count, 6)
            for hidden in hide.call_args_list:
                self.assertEqual(hidden.args, ('probe-1',))
                self.assertEqual(hidden.kwargs, {'force': True})
            self.assertFalse(final_gate.is_app_gate_conversation('probe-1'))
            self.assertEqual(call()['conv'], 'probe-7')
            self.assertEqual(call(sid='other')['conv'], 'probe-8')
            self.assertEqual(call(epoch=2)['conv'], 'probe-9')

            failed.add('probe-7')
            self.assertEqual(call()['conv'], 'probe-11')
            self.assertEqual(jobs[-2]['kind'], 'send_message')
            self.assertEqual(jobs[-1]['kind'], 'new_conversation')
            missing.add('probe-11')
            self.assertEqual(call()['conv'], 'probe-12')

            with patch.object(final_gate, '_APP_PROBE_POOL_LIMIT', 2):
                self.assertEqual(call(sid='other')['conv'], 'probe-8')
                self.assertEqual(call(sid='new')['conv'], 'probe-14')
                self.assertEqual(call(sid='other')['conv'], 'probe-8')
                self.assertEqual(call()['conv'], 'probe-16')
                self.assertEqual(len(final_gate._app_probe_pool), 2)
        scan.assert_not_called()

    def test_antigravity_probe_reuse_timeout_does_not_create_another_conversation(self):
        import antigravity_sessions
        from tatai.hosts.antigravity import app as agy_app

        target = {'host': 'antigravity', 'model': 'gemini'}
        key = ('session', 1, '/tmp', 'gemini')
        clock = Mock(monotonic=Mock(return_value=0.0))
        clock.sleep.side_effect = lambda seconds: setattr(clock.monotonic, 'return_value', seconds)

        with (patch.object(final_gate, 'time', clock),
              patch.object(final_gate, '_app_probe_pool', final_gate.OrderedDict()),
              patch.object(agy_app, 'run_direct_agentapi_job',
                           return_value={'ok': True, 'conversation_id': 'probe'}) as run,
              patch.object(agy_app, 'schedule_hide_background_conversation'),
              patch.object(agy_app, 'cancel_antigravity_invocation') as cancel,
              patch.object(antigravity_sessions, 'desktop_summaries', side_effect=AssertionError('full scan')) as scan,
              patch.object(antigravity_sessions, 'probe_conversation_status',
                           return_value={'known': True, 'idle': True}),
              patch.object(antigravity_sessions, 'find_transcript', return_value='/tmp/probe.jsonl'),
              patch.object(antigravity_sessions, 'latest_final_answer_step', return_value=(1, '{"ok": true}'))):
            self.assertEqual(final_gate._evaluate_via_antigravity_app(
                target, '/tmp', 'initial', timeout=1, stop_event=None, reuse_key=key,
            ), {'ok': True})
            with self.assertRaises(subprocess.TimeoutExpired):
                final_gate._evaluate_via_antigravity_app(
                    target, '/tmp', 'follow-up', timeout=1, stop_event=None, reuse_key=key,
                )
            self.assertNotIn(key, final_gate._app_probe_pool)
        self.assertEqual([call.args[0]['kind'] for call in run.call_args_list],
                         ['new_conversation', 'send_message'])
        clock.sleep.assert_called_once_with(1.0)
        cancel.assert_called_once_with('probe')
        scan.assert_not_called()

    def test_antigravity_app_gate_waits_for_summary_and_late_transcript(self):
        import antigravity_sessions
        from tatai.hosts.antigravity import app as agy_app

        path = '/tmp/t.jsonl'
        verdict = passing_verdict()
        idle = {'known': True, 'idle': True}
        with (
            patch.object(agy_app, 'run_direct_agentapi_job', return_value={'ok': True, 'conversation_id': 'c1'}),
            patch.object(agy_app, 'schedule_hide_background_conversation'),
            patch.object(antigravity_sessions, 'desktop_summaries', side_effect=AssertionError('full scan')),
            patch.object(antigravity_sessions, 'find_transcript', side_effect=[None, None, path]) as find,
            patch.object(antigravity_sessions, 'probe_conversation_status',
                         side_effect=[{'known': False, 'idle': True}, idle, idle]) as probe,
            patch.object(antigravity_sessions, 'latest_final_answer_step',
                         side_effect=[None, (3, json.dumps(verdict))]) as answer,
            patch.object(final_gate, 'APP_GATE_POLL_INTERVAL', 0),
        ):
            result = final_gate._evaluate_via_antigravity_app({}, '/tmp', 'p', timeout=5, stop_event=None)
        self.assertEqual(result, verdict)
        self.assertEqual(probe.call_args_list, [
            call('c1', transcript_path=None), call('c1', transcript_path=None), call('c1', transcript_path=path),
        ])
        self.assertEqual(find.call_args_list, [call('c1')] * 3)
        self.assertEqual(answer.call_args_list, [call(path)] * 2)

    def test_antigravity_app_gate_failures_are_controlled_errors(self):
        import antigravity_sessions
        from tatai.hosts.antigravity import app as agy_app

        target = dict(final_gate.resolve_gate_target(self.cfg, '/unused'),
                      host='antigravity', harness='app', model='gemini-4-neon-medium')
        call = dict(user_goal='', items=[], receipts=[], workspace_status=[], draft='报告')
        with patch.object(agy_app, 'run_direct_agentapi_job',
                          return_value={'ok': False, 'stderr': '未检测到正在运行的 Antigravity 桌面端服务'}):
            result = final_gate.evaluate(target, '', **call)
        self.assertEqual(result['verdict'], 'ERROR')
        self.assertIn('Antigravity 桌面端服务', result['error'])

        common = [
            patch.object(agy_app, 'run_direct_agentapi_job', return_value={'ok': True, 'conversation_id': 'c1'}),
            patch.object(agy_app, 'schedule_hide_background_conversation'),
            patch.object(antigravity_sessions, 'desktop_summaries', side_effect=AssertionError('full scan')),
            patch.object(antigravity_sessions, 'find_transcript', return_value='/tmp/t.jsonl'),
            patch.object(final_gate, 'APP_GATE_POLL_INTERVAL', 0.01),
        ]
        for p in common:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in common])
        with patch.object(antigravity_sessions, 'probe_conversation_status', return_value={'known': True, 'idle': True}), \
                patch.object(antigravity_sessions, 'latest_final_answer_step', return_value=(3, '我认为通过')):
            result = final_gate.evaluate(target, '', **call)
        self.assertEqual(result['verdict'], 'ERROR')
        with (
            patch.object(agy_app, 'cancel_antigravity_invocation') as cancel,
            patch.object(antigravity_sessions, 'probe_conversation_status',
                         return_value={'known': True, 'idle': False}) as probe,
        ):
            result = final_gate.evaluate(target, '', timeout=0, **call)
            self.assertEqual(result['verdict'], 'ERROR')
            self.assertIn('超过', result['error'])
            probe.assert_not_called()
            cancel.assert_not_called()  # Expired before acquiring a slot: no App conversation created.
            cancel.reset_mock()

            stop = Mock()
            stop.is_set.side_effect = [False, True]
            with self.assertRaises(InterruptedError):
                final_gate._evaluate_via_antigravity_app(target, '/tmp', 'p', timeout=5, stop_event=stop)
            stop.wait.assert_called_once()
            probe.assert_called_once_with('c1', transcript_path='/tmp/t.jsonl')
            cancel.assert_called_once_with('c1')
        self.assertFalse(final_gate.is_app_gate_conversation('c1'))

    def test_process_cleanup_preserves_interrupt_when_descendant_keeps_pipe(self):
        proc = Mock(pid=1234)
        proc.communicate.side_effect = subprocess.TimeoutExpired('cli', 2)
        proc.wait.side_effect = subprocess.TimeoutExpired('cli', 0.2)
        stop = Mock()
        stop.is_set.return_value = True
        with patch.object(final_gate.subprocess, 'Popen', return_value=proc), \
             patch.object(final_gate.os, 'killpg', side_effect=PermissionError):
            with self.assertRaises(InterruptedError):
                final_gate._run_process(['cli'], cwd='/', env={}, prompt='stdin', timeout=1, stop_event=stop)
        proc.kill.assert_called_once_with()
        proc.communicate.assert_called_once_with(timeout=2)
        proc.wait.assert_called_once_with(timeout=0.2)
        proc.stdout.close.assert_called_once_with()

    def test_real_process_keeps_stdout_and_stderr_tails_on_timeout_and_failure(self):
        write_streams = "import sys,time; print('出' * 1600 + 'stdout-end', flush=True); " \
                        "print('错' * 1600 + 'stderr-end', file=sys.stderr, flush=True); "
        args = dict(cwd=None, env=final_gate.isolated_environment(), prompt='请求' * 40000, stop_event=None)
        for exit_code, timeout, ending, error_class in (
            (-9, 1.0, 'time.sleep(60)', final_gate.GateTimeoutError),
            (7, 5, 'sys.exit(7)', final_gate.GateProcessError),
        ):
            with self.subTest(exit_code=exit_code):
                with self.assertRaises(error_class) as raised:
                    final_gate._run_process([sys.executable, '-B', '-c', write_streams + ending],
                                            timeout=timeout, **args)
                error = raised.exception
                self.assertEqual(error.returncode, exit_code)
                self.assertGreater(error.elapsed_ms, 0)
                self.assertEqual(error.stdout_tail, ('出' * 1600 + 'stdout-end\n')[-1500:])
                self.assertEqual(error.stderr_tail, ('错' * 1600 + 'stderr-end\n')[-1500:])
        complete = final_gate._run_process(
            [sys.executable, '-B', '-c', 'import sys; sys.stdout.write(sys.stdin.read())'], timeout=5, **args,
        )
        self.assertEqual(complete, args['prompt'])

    def test_record_user_question_confirmation_and_orchestrator_waiver_pass(self):
        import threading
        from tatai import paths
        from tatai.core import team_orchestrator

        class DummyBoard:
            def __init__(self):
                self.bumps = 0
                self.lock = threading.Lock()
                self.sessions = {}
            def bump_event_seq(self):
                self.bumps += 1

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with patch.object(paths, 'DATA_DIR', data_dir):
                teams._invalidate_cache()
                root_sid = 'team-waiver-root'
                worker_sid = 'worker-coord-2-2'
                cfg = teams.daily_dev_preset()
                teams.enable_team_session(root_sid, cfg, data_dir=data_dir)
                coord_role = teams.coordinator_role_id(cfg)
                teams.bind_worker_session(root_sid, coord_role, worker_sid, 'antigravity', native_session_id='native-2-2', data_dir=data_dir)

                # Non-team session is ignored cleanly.
                self.assertIsNone(
                    teams.record_user_question_confirmation('unrelated-sid', {'q': 'a'}, data_dir=data_dir)
                )

                # Turn start -> worker receipt -> gate round 1 REJECT -> user clicks waiver popup!
                turn_start_seq = teams.append_ledger_entry(root_sid, 'user', '测试真机下载插件并写单测', data_dir=data_dir)
                teams.append_ledger_entry(
                    root_sid,
                    'role_reply',
                    '单测 16/16 通过，真机命中实验且 ready=1，但灰包不可调试且云控未上传。',
                    role_id='coder',
                    meta={'permission_mode': 'write', 'changed_files': []},
                    data_dir=data_dir,
                )
                teams.append_ledger_entry(
                    root_sid,
                    'gate',
                    '终验门禁拦截打回',
                    meta={
                        'round': 1,
                        'gate_verdict': 'REJECT',
                        'hard_issues': [{
                            'category': 'unmet_criterion',
                            'item_key': '',
                            'reason': '缺少下载激活插件直接证据',
                            'action_required': 'needs_execution',
                        }],
                    },
                    data_dir=data_dir,
                )

                # Record user waiver via worker_sid with question ID mapping & verify deduplication.
                seq1 = teams.record_user_question_confirmation(
                    worker_sid,
                    {'q0': '同意豁免端侧抓包直接结单'},
                    questions=[{'id': 'q0', 'question': '是否豁免端侧抓包？'}],
                    source='board',
                    provider='antigravity',
                    ticket_id='ticket-waive-1',
                    data_dir=data_dir,
                )
                seq2 = teams.record_user_question_confirmation(
                    worker_sid,
                    {'q0': '同意豁免端侧抓包直接结单'},
                    questions=[{'id': 'q0', 'question': '是否豁免端侧抓包？'}],
                    source='board',
                    provider='antigravity',
                    ticket_id='ticket-waive-1',
                    data_dir=data_dir,
                )
                self.assertIsNotNone(seq1)
                self.assertEqual(seq1, seq2)

                # Verify read_team_transcript does not emit raw user_confirmation noise and delta summary includes it.
                board = DummyBoard()
                transcript = team_orchestrator.read_team_transcript(board, root_sid)
                msgs = transcript.get('messages', []) if isinstance(transcript, dict) else transcript[0]
                self.assertTrue(all((m.get('team_meta') or {}).get('kind') != 'user_confirmation' for m in msgs))
                delta = teams._summarize_delta_entries(teams.list_ledger_entries(root_sid, after_seq=turn_start_seq, data_dir=data_dir))
                self.assertIn('用户卡片确认', delta)
                self.assertIn('同意豁免端侧抓包直接结单', delta)

                # Audit closing reply round 2: final_gate receives user_confirmations and PASS is NOT overridden by no_rework_progress.
                captured = {}
                def fake_evaluate(target, cwd, **kwargs):
                    captured.update(kwargs)
                    return passing_verdict()

                role = next(r for r in teams.active_roles(cfg) if r['id'] == coord_role)
                gate_cfg = teams.normalize_final_gate(cfg.get('final_gate'))
                with patch.object(final_gate, 'evaluate', side_effect=fake_evaluate), \
                     patch.object(team_orchestrator, '_snapshot_workspace_files', return_value={}):
                    audit_meta = team_orchestrator._audit_closing_reply(
                        board,
                        root_sid,
                        cfg,
                        role,
                        {'clean_reply': '已按用户确认豁免端侧抓包，全部收口完成。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                        gate_cfg,
                        tmp,
                        user_goal='测试真机下载插件并写单测',
                        turn_user_text='测试真机下载插件并写单测',
                        turn_start_seq=turn_start_seq,
                        initial_workspace={},
                        round_number=2,
                        stop_event=None,
                    )
                self.assertIsNotNone(audit_meta)
                self.assertEqual(audit_meta['gate_verdict'], 'PASS')
                self.assertEqual(len(captured.get('user_confirmations') or []), 1)
                self.assertEqual(captured['user_confirmations'][0]['qa_pairs'][0]['answer'], '同意豁免端侧抓包直接结单')
            teams._invalidate_cache()

    def test_is_acceptance_query_recap_howto_choice_skips_gate(self):
        pure_prompts = (
            '给我总结一下目前建设进行到什么状态了',
            '这些问题从职级编排的第一性原理应该如何通用地修复',
            '这里能实现图片加载中的动画吗，这个是需要对应html实现还是tower',
            '可以，你这套方案可以，现在给我完整总结一下【多轮上下文】的问题解法方案',
        )
        action_prompts = (
            '基于最新的代码，给我打包部署安装。',
            '总结一下问题并把这处 bug 修掉',
            '帮我修复登录超时问题并跑回归验证',
            '发现的所有的问题都优化下',
        )
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev')
        self.assertTrue(teams.normalize_final_gate(cfg.get('final_gate'))['enabled'])
        stale_items = [{'item_key': 'old1', 'text': '历史验收项', 'required': True, 'status': 'failed'}]
        for prompt in pure_prompts:
            self.assertTrue(teams.is_acceptance_query(prompt), prompt)
            mode = final_gate.classify_gate_mode(cfg, {
                'turn_read_only': False,
                'executed_roles': [],
                'changed_files': [],
                'workspace_changed': False,
                'previous_rejection': False,
                'acceptance_items': stale_items,
                'pure_query': True,
                'heavy_delivery': False,
                'claims_completion': True,
                'explicit_closing_request': False,
            })
            self.assertEqual(mode, 'skip', prompt)
        for prompt in action_prompts:
            self.assertFalse(teams.is_acceptance_query(prompt), prompt)

    def test_run_readonly_structured_call_supports_custom_schema_across_hosts(self):
        custom_schema = {
            'type': 'object',
            'properties': {'verdict': {'type': 'string', 'enum': ['CLEAN', 'ALERT']}},
            'required': ['verdict'],
            'additionalProperties': False,
        }
        # 1) Codex custom schema
        with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(final_gate.app_server_bridge, 'resolve_model_provider', return_value=None), \
             patch.object(final_gate, '_run_process') as run_proc:
            def _codex_exec(cmd, **kwargs):
                schema = Path(cmd[cmd.index('--output-schema') + 1])
                out = Path(cmd[cmd.index('-o') + 1])
                self.assertEqual(json.loads(schema.read_text()), custom_schema)
                out.write_text('{"verdict": "CLEAN"}')
                return ''
            run_proc.side_effect = _codex_exec
            res = final_gate.run_readonly_structured_call(
                {'host': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'},
                '',
                'review diff',
                output_schema=custom_schema,
            )
        self.assertEqual(res, {'verdict': 'CLEAN'})

        # 2) Claude custom schema
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=True), \
             patch.object(final_gate, '_run_process', return_value=json.dumps({'structured_output': {'verdict': 'ALERT'}})) as run_proc:
            res_c = final_gate.run_readonly_structured_call(
                {'host': 'claude', 'model': 'sonnet', 'effort': 'medium'},
                tmp,
                'review diff',
                output_schema=custom_schema,
            )
            cmd = run_proc.call_args.args[0]
            self.assertEqual(json.loads(cmd[cmd.index('--json-schema') + 1]), custom_schema)
        self.assertEqual(res_c, {'verdict': 'ALERT'})


class FinalGateHostAuthTests(unittest.TestCase):
    def setUp(self):
        team_policy.clear_host_auth_unavailable()
        self.addCleanup(team_policy.clear_host_auth_unavailable)

    def test_known_unauthed_claude_is_not_a_timeout_fallback(self):
        target = {'host': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'low'}
        with patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=True):
            self.assertEqual(final_gate._resolve_timeout_fallback(target, cwd='/unused')['host'], 'claude')
            team_policy.mark_host_auth_unavailable('claude')
            self.assertIsNone(final_gate._resolve_timeout_fallback(target, cwd='/unused'))
            with patch.object(final_gate, 'run_readonly_structured_call',
                              side_effect=subprocess.TimeoutExpired('cli', 60)) as call:
                result = final_gate.evaluate(target, '/unused', user_goal='', items=[], receipts=[],
                                             workspace_status=[], draft='done')
            self.assertEqual(result['verdict'], 'ERROR')
            call.assert_called_once()

    def test_auth_error_cools_personal_host_but_not_aiden(self):
        args = dict(user_goal='', items=[], receipts=[], workspace_status=[], draft='done')
        for target in ({'host': 'claude', 'model': 'sonnet', 'effort': 'low'},
                       {'host': 'codex', 'model': 'aiden_gw/gpt-6.1-sol',
                        'model_provider': 'aiden_gw', 'effort': 'low'}):
            with patch.object(final_gate, 'run_readonly_structured_call',
                              side_effect=final_gate.GateProcessError('failed', stderr_tail='Not logged in')):
                result = final_gate.evaluate(target, '/unused', allow_fallback=False, **args)
            self.assertEqual(result['verdict'], 'ERROR')
        self.assertTrue(team_policy.host_auth_unavailable('claude'))
        self.assertFalse(team_policy.host_auth_unavailable('codex'))

    def test_known_unauthed_claude_is_not_selected_auto_or_explicit(self):
        team_policy.mark_host_auth_unavailable('claude')
        with patch.object(final_gate, '_codex_cli_available', return_value=False), \
             patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=True):
            for host in ('auto', 'claude'):
                target = final_gate.resolve_gate_target({'final_gate': {'host': host}}, '/unused')
                self.assertNotEqual(target['host'], 'claude')
