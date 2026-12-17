"""Exercise the durable stop boundary and the next user turn through the orchestrator."""
from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts
from tatai import paths
from tatai.core import probe_wait, team_orchestrator as orchestrator, teams
from tatai.core.board import Board
from tatai.web.handler import Handler
from tatai.web.handlers import worktree


SID = 'b80dff2f-8812-4f05-a5ff-4e7548fc8417'
WORKER_SID = 'manual-stop-controller'
OLD_GOAL = '执行 wave03，汇总剩余样本。'
OLD_CRITERION = '旧任务必须核对 wave03 全部输出'
PROBE = '<tower-probe expect="nonempty">printf ready</tower-probe>'
DELEGATE = '<tower-delegate to="researcher">核对当前任务的样本</tower-delegate>'


class TeamManualStopTests(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        data = Path(ctx.enter_context(tempfile.TemporaryDirectory()))
        cwd = data / 'workspace'
        cwd.mkdir()
        ctx.enter_context(patch.multiple(
            paths, DATA_DIR=data, CREATED_THREADS_FILE=data / 'created-threads.json',
            ARCHIVED_FILE=data / 'archived.json', READ_MARKERS_FILE=data / 'read-markers.json',
            FOLLOWUP_REQUESTS_FILE=data / 'followup-requests.json',
        ))
        ctx.enter_context(patch.multiple(session_hosts, DATA_DIR=data, DB=data / 'session-hosts.sqlite3'))
        self.board = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(self.board.server_close)
        self.board.sessions[SID] = {
            'session_id': SID, 'provider': 'codex', 'status': 'completed', 'is_team_root': True, 'cwd': str(cwd),
        }
        self.cfg = teams.daily_dev_preset()
        self.cfg['final_gate']['enabled'] = True
        next(role for role in self.cfg['roles'] if role['id'] == 'lead')['mention'] = '3-1'
        teams.enable_team_session(SID, self.cfg)
        teams.upsert_acceptance_items(SID, [OLD_CRITERION])
        ctx.enter_context(patch.object(orchestrator, '_dispatch_next_team_followup'))
        ctx.enter_context(patch.object(worktree, 'dispatch_ready_worktree_auto_merges'))
        self.abort = ctx.enter_context(patch.object(orchestrator, '_abort_single_worker', return_value=True))
        self.audit = ctx.enter_context(patch.object(
            orchestrator, '_audit_closing_reply', return_value={'gate_verdict': 'PASS'},
        ))
        self.review = ctx.enter_context(patch.object(orchestrator, '_maybe_schedule_async_code_review', return_value=None))
        self.probe = ctx.enter_context(patch.object(probe_wait, 'run_probe_wait', return_value={'status': 'matched'}))
        self.release = threading.Event()
        self.addCleanup(self.finish)

    def state(self):
        return teams.get_team_session(SID)['state']

    def settle(self, outcome='completed'):
        deadline = time.monotonic() + 5
        while orchestrator.is_team_run_active(SID) and time.monotonic() < deadline:
            threading.Event().wait(0.01)
        self.assertFalse(orchestrator.is_team_run_active(SID), '编排线程未退出')
        state = self.state()
        self.assertEqual(state['last_turn_outcome'], outcome, state.get('last_error'))
        return state

    def finish(self):
        if orchestrator.is_team_run_active(SID):
            orchestrator.interrupt_team_session(self.board, SID)
            self.release.set()
            self.settle('stopped')

    def start(self, prompt, executor, **options):
        orchestrator.start_team_turn(self.board, SID, prompt=prompt, worker_executor=executor, **options)

    def stop_running_task(self):
        running = threading.Event()

        def executor(_role, _prompt, _instruction, *, on_worker_bound):
            on_worker_bound(WORKER_SID)
            running.set()
            if not self.release.wait(5):
                raise RuntimeError('测试未释放宿主')
            return '晚到的旧任务回复', WORKER_SID

        self.start(OLD_GOAL, executor)
        self.assertTrue(running.wait(5))
        before = teams.list_ledger_entries(SID)
        stopped = orchestrator.interrupt_team_session(self.board, SID)
        self.assertTrue(stopped['ok'])
        self.abort.assert_called_once_with(self.board, WORKER_SID, force=False)
        self.assertTrue(self.state()['manual_stop_active'])
        self.assertEqual(self.state()['manual_stop_seq'], before[-1]['seq'])
        self.release.set()
        settled = self.settle('stopped')
        self.assertTrue(settled['manual_stop_active'])
        self.assertEqual(settled['manual_stop_seq'], before[-1]['seq'])
        self.assertEqual(teams.list_ledger_entries(SID), before)
        return settled['manual_stop_seq']

    def run_query(self, prompt, model_reply, expected_reply, **options):
        def executor(role, full_prompt, _instruction):
            self.assertEqual(role['permission_mode'], 'read_only')
            self.assertIn('上一轮已被用户手动停止 · 本轮仅作答不续跑', full_prompt)
            self.assertNotIn('外部持久任务验收清单', full_prompt)
            self.assertNotIn(OLD_CRITERION, full_prompt)
            self.assertNotIn('<tower-probe', full_prompt)
            self.assertNotIn('<tower-delegate', full_prompt)
            return model_reply, WORKER_SID

        worker = Mock(side_effect=executor)
        self.start(prompt, worker, **options)
        state = self.settle()
        worker.assert_called_once()
        self.assertEqual(worker.call_args.args[0]['id'], 'lead')
        entries = teams.list_ledger_entries(SID, after_seq=state['turn_start_seq'])
        self.assertEqual([entry['entry_kind'] for entry in entries], ['role_reply'])
        self.assertEqual(entries[0]['text'], expected_reply)
        self.assertFalse(entries[0]['meta']['is_intermediate'])
        self.assertTrue(state['manual_stop_active'])
        self.probe.assert_not_called()
        self.audit.assert_not_called()
        self.review.assert_not_called()
        return state

    def test_stop_then_mentioned_and_plain_queries_cannot_restart_old_task(self):
        stop_seq = self.stop_running_task()
        for question, output, answer in (
            ('@3-1 任务进展如何了，为啥这么久了还没收敛', f'首批样本已核对。\n{PROBE}', '首批样本已核对。'),
            ('为啥之前那么慢？', f'当时重试了两批样本。\n{DELEGATE}', '当时重试了两批样本。'),
            ('停在哪里了', PROBE, '本轮未返回可展示的答复。'),
        ):
            with self.subTest(question=question):
                state = self.run_query(question, output, answer)
                self.assertEqual(state['manual_stop_seq'], stop_seq)
        self.assertEqual([item['status'] for item in teams.list_acceptance_items(SID)], ['pending'])

    def test_post_stop_classifies_watch_operations_and_status_separately(self):
        actions = (
            '查一下 1976558 现状并处置守望', '核查 1976558 并清理旧守望',
            '把过期守望注销掉', '删除 sched_xxx', '恢复守望',
            '核查后然后撤销任务', '核查后接着移除旧守望', '核查后顺便处理过期守望',
            '核查后顺手关掉守望', '核查后再重置任务', '取消作业', '暂停定时',
            '重建守望', '重提作业', '停掉守望', '删掉旧守望',
        )
        questions = (
            '守望正常在跑吗', '停在哪里了', '处理到哪一步了', '怎么处置比较好？',
            '能不能清理一下？', '先别处置守望', '不要继续跑', '之前已经清理了',
            '处理状态怎么样', '处理逻辑是什么？', '不要核查并处置守望，状态如何？',
        )
        for expected, prompts in (('new_task', actions), ('query', questions)):
            for prompt in prompts:
                with self.subTest(prompt=prompt):
                    self.assertIs(teams._has_imperative_execution_clause(prompt), expected == 'new_task')
                    self.assertEqual(orchestrator._classify_post_stop_turn(prompt, []), expected)
        self.assertEqual(teams.classify_turn_commitment(actions[0]), teams.TURN_COMMITMENT_AUTHORIZED)

    def test_stopped_watch_query_gets_unlock_guidance_and_keeps_the_boundary(self):
        teams.update_team_state(SID, status='stopped', record_manual_stop=True)
        context = '\n\n<tower-async-watch-status>\n{"name":"核查并清理旧守望"}\n</tower-async-watch-status>'
        self.assertEqual(teams.strip_team_envelopes('守望正常在跑吗' + context), '守望正常在跑吗')
        self.assertEqual(teams.classify_design_confirm_reply('可以' + context), 'approve')
        worker = Mock(return_value=('守望仍在运行。', WORKER_SID))
        self.start('守望正常在跑吗' + context, worker, display_text='守望正常在跑吗')
        self.assertTrue(self.settle()['manual_stop_active'])
        worker.assert_called_once()
        self.assertEqual(worker.call_args.args[0]['permission_mode'], 'read_only')
        self.assertIn('「继续执行」', worker.call_args.args[1])
        self.assertIn('删除守望', worker.call_args.args[1])
        self.assertEqual(next(e['text'] for e in teams.list_ledger_entries(SID) if e['entry_kind'] == 'user'),
                         '守望正常在跑吗')

    def test_legacy_stop_protects_query_with_quoted_execution_context(self):
        teams.update_team_state(SID, status='idle', last_turn_outcome='stopped')
        self.run_query(
            '请回答新的问题。用户新问题：\n为啥这么久\n\n引用消息：\n修复并部署旧任务。',
            f'任务已停在复核阶段。\n{DELEGATE}\n{PROBE}', '任务已停在复核阶段。', display_text='为啥这么久',
        )

    def test_codex_app_query_resumes_same_worker_on_readonly_cli_without_backend_wait(self):
        self.stop_running_task()
        lead = next(role for role in self.cfg['roles'] if role['id'] == 'lead')
        lead.update(host='codex', harness='app', model='gpt-5')
        teams.update_team_session_config(SID, self.cfg)
        teams.bind_worker_session(SID, 'lead', WORKER_SID, 'codex', WORKER_SID, app_model='gpt-5')
        answer = '样本复核时已手动停止。'
        with (
            patch.object(orchestrator, '_launch_or_resume_codex_worker', return_value=(WORKER_SID, 0, 'cli')) as launch,
            patch.object(orchestrator, '_await_worker_completion') as await_completion,
            patch.object(orchestrator, '_extract_latest_assistant_reply', return_value=(
                f'{answer}\n<tower-wait>继续等待旧任务</tower-wait>', 1,
            )),
            patch.object(orchestrator, '_notify_role_delegation'),
            patch.object(self.board, 'available_models', return_value=[{'id': 'gpt-5'}]),
        ):
            self.start('停在哪里了', None)
            state = self.settle()
        launch.assert_called_once()
        self.assertEqual(launch.call_args.kwargs['harness_override'], 'cli')
        self.assertEqual(launch.call_args.args[2]['permission_mode'], 'read_only')
        self.assertEqual(launch.call_args.args[7]['worker_session_id'], WORKER_SID)
        await_completion.assert_called_once()
        reply, = teams.list_ledger_entries(SID, after_seq=state['turn_start_seq'])
        self.assertEqual(reply['text'], answer)
        self.assertTrue(state['manual_stop_active'])
        self.audit.assert_not_called()

    def test_explicit_resume_reuses_old_goal_and_reenables_probe_and_delegation(self):
        self.stop_running_task()
        self.run_query('停在哪里了', '停在样本复核。', '停在样本复核。')
        worker = Mock(side_effect=[(PROBE, WORKER_SID), (DELEGATE, WORKER_SID),
                                   ('样本已核对。', 'research-worker'), ('复核结束。', WORKER_SID)])
        self.start('@3-1 恢复执行', worker)
        state = self.settle()
        self.assertFalse(state['manual_stop_active'])
        first_prompt = worker.call_args_list[0].args[1]
        self.assertIn(f'请延续此前的核心目标与验收要求：{OLD_GOAL}', first_prompt)
        self.assertIn(OLD_CRITERION, first_prompt)
        self.assertIn('<tower-probe', first_prompt)
        self.assertIn('<tower-delegate', first_prompt)
        self.assertNotIn('上一轮已被用户手动停止', first_prompt)
        self.assertEqual([call.args[0]['id'] for call in worker.call_args_list], ['lead', 'lead', 'researcher', 'lead'])
        self.probe.assert_called_once()
        self.audit.assert_called_once()

    def test_new_execution_receives_stop_notice_and_can_delegate(self):
        self.stop_running_task()
        worker = Mock(side_effect=[(DELEGATE, WORKER_SID), ('已核对登录路径。', 'research-worker'),
                                   ('登录问题已处理。', WORKER_SID)])
        self.start('别管旧任务了，帮我修 login.py 的 bug', worker)
        state = self.settle()
        self.assertFalse(state['manual_stop_active'])
        first_prompt = worker.call_args_list[0].args[1]
        self.assertIn('上一轮已被用户手动停止，本轮请仅响应用户的新指令', first_prompt)
        self.assertIn('<tower-delegate', first_prompt)
        self.assertIn('<tower-probe', first_prompt)
        self.assertEqual([call.args[0]['id'] for call in worker.call_args_list], ['lead', 'researcher', 'lead'])
        self.audit.assert_called_once()

    def test_post_stop_intent_distinguishes_commands_questions_and_negation(self):
        for expected, prompts in (
            ('resume', ('继续', '继续跑', '恢复执行', '请恢复旧任务', '接着跑', '重新跑一下')),
            ('query', ('为啥这么久', '停在哪里了', '继续吗？', '继续之前的任务吗', '不要继续跑', '先别恢复任务')),
            ('new_task', ('别管旧任务了，帮我修 login.py 的 bug', '不要继续跑，帮我修 login.py 的 bug')),
        ):
            for prompt in prompts:
                with self.subTest(prompt=prompt):
                    self.assertEqual(orchestrator._classify_post_stop_turn(prompt, self.cfg['roles']), expected)

    def test_restart_does_not_recover_late_updates_to_a_stopped_turn(self):
        stop_seq = self.stop_running_task()
        teams.update_team_state(SID, status='running', inflight_checkpoint={'user_goal': OLD_GOAL})
        with patch.object(orchestrator, '_ensure_native_resume_watcher') as watch:
            orchestrator.reconcile_interrupted_team_sessions(self.board)
        watch.assert_not_called()
        self.assertEqual(self.state()['status'], 'stopped')
        self.assertEqual(self.state()['manual_stop_seq'], stop_seq)
        self.assertIsNone(self.state()['inflight_checkpoint'])
