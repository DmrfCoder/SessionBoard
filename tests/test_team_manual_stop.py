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
from tatai.core import probe_wait, goal_anchor, team_orchestrator as orchestrator, teams
from tatai.core.board import Board
from tatai.web.handler import Handler
from tatai.web.handlers import worktree


SID = 'b80dff2f-8812-4f05-a5ff-4e7548fc8417'
WORKER_SID = 'manual-stop-controller'
OLD_GOAL = '执行 wave03，汇总剩余样本。'
OLD_CRITERION = '旧任务必须核对 wave03 全部输出'
PROBE = '<tower-probe expect="nonempty">printf ready</tower-probe>'
STOP_NOTICE = '上下文提示：上一轮曾被用户手动停止；本轮消息由用户本人手动发出，具备正常执行与委派权限'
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
        ctx.enter_context(patch.object(orchestrator.hook_bridge, 'needs_entry_policy_preflight', return_value=False))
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
        self.assertEqual(self.state()['status'], 'stopped')
        self.assertEqual(self.state()['last_turn_outcome'], 'stopped')
        for key in ('checkpoint', 'inflight_checkpoint', 'post_stop_turn'):
            self.assertIsNone(self.state()[key])
        self.release.set()
        settled = self.settle('stopped')
        self.assertTrue(settled['manual_stop_active'])
        self.assertEqual(settled['manual_stop_seq'], before[-1]['seq'])
        self.assertEqual(teams.list_ledger_entries(SID), before)
        return settled['manual_stop_seq']

    def assert_normal_controller(self, role, prompt, *, notice=True, probe_enabled=True):
        self.assertNotEqual(role.get('permission_mode'), 'read_only')
        self.assertFalse(self.state()['manual_stop_active'])
        self.assertEqual(self.state()['post_stop_turn'], 'followup' if notice else None)
        if notice:
            self.assertIn(STOP_NOTICE, prompt)
        else:
            self.assertNotIn(STOP_NOTICE, prompt)
        for restriction in ('仅作答不续跑', '禁止委派', '回复继续执行解锁'):
            self.assertNotIn(restriction, prompt)
        self.assertIn('<tower-delegate', prompt)
        if probe_enabled:
            self.assertIn('<tower-probe', prompt)

    def test_stop_cancels_worker_and_discards_late_reply(self):
        self.stop_running_task()
        state = self.state()
        self.assertEqual(state['status'], 'stopped')
        self.assertEqual(state['last_turn_outcome'], 'stopped')
        for key in ('checkpoint', 'inflight_checkpoint', 'post_stop_turn'):
            self.assertIsNone(state[key])

    def test_manual_questions_mentions_quotes_and_watch_context_have_normal_permissions(self):
        context = '\n\n<tower-async-watch-status>\n{"name":"核查并清理旧守望"}\n</tower-async-watch-status>'
        for prompt, options in (
            ('为啥之前那么慢？', {}),
            ('@3-1 任务进展如何了？', {}),
            ('请回答新的问题。用户新问题：\n为啥这么久\n\n引用消息：\n修复并部署旧任务。',
             {'display_text': '为啥这么久'}),
            ('守望正常在跑吗' + context, {'display_text': '守望正常在跑吗'}),
        ):
            with self.subTest(prompt=prompt):
                teams.update_team_state(SID, status='stopped', record_manual_stop=True)

                def executor(role, full_prompt, instruction):
                    self.assert_normal_controller(role, full_prompt)
                    return '此前停在复核阶段，本轮直接说明原因。', WORKER_SID

                worker = Mock(side_effect=executor)
                self.start(prompt, worker, **options)
                state = self.settle()
                worker.assert_called_once()
                self.assertFalse(state['manual_stop_active'])
                self.assertIsNone(state['post_stop_turn'])
                reply, = teams.list_ledger_entries(SID, after_seq=state['turn_start_seq'])
                self.assertEqual(reply['text'], '此前停在复核阶段，本轮直接说明原因。')
                self.assertFalse(reply['meta']['is_intermediate'])
        self.probe.assert_not_called()

    def test_second_manual_message_has_no_stop_notice(self):
        self.stop_running_task()
        for notice in (True, False):
            def executor(role, prompt, instruction):
                self.assert_normal_controller(role, prompt, notice=notice)
                return '原因已说明。', WORKER_SID
            self.start('为什么停了？', Mock(side_effect=executor))
            self.assertIsNone(self.settle()['post_stop_turn'])

    def test_legacy_stopped_outcome_also_unlocks_on_manual_message(self):
        teams.update_team_state(SID, status='idle', last_turn_outcome='stopped')

        def executor(role, prompt, instruction):
            self.assert_normal_controller(role, prompt)
            return '原因已说明。', WORKER_SID

        self.start('为什么停了？', Mock(side_effect=executor))
        self.assertFalse(self.settle()['manual_stop_active'])

    def test_codex_app_manual_question_preserves_native_channel_and_worker(self):
        self.stop_running_task()
        lead = next(role for role in self.cfg['roles'] if role['id'] == 'lead')
        lead.update(host='codex', harness='app', model='gpt-5')
        teams.update_team_session_config(SID, self.cfg)
        teams.bind_worker_session(SID, 'lead', WORKER_SID, 'codex', WORKER_SID, app_model='gpt-5')
        self.board.sessions[WORKER_SID] = {'provider': 'codex', 'native_session_id': WORKER_SID, 'status': 'completed'}
        with (
            patch.object(orchestrator, 'check_native_harness_ready', return_value=(True, '', {})),
            patch.object(orchestrator, '_launch_or_resume_codex_worker', return_value=(WORKER_SID, 0, 'app')) as launch,
            patch.object(orchestrator, '_await_worker_completion') as await_completion,
            patch.object(orchestrator, '_extract_latest_assistant_reply', return_value=('样本复核时已手动停止。', 1)),
            patch.object(orchestrator, '_notify_role_delegation'),
            patch.object(self.board, 'available_models', return_value=[{'id': 'gpt-5'}]),
        ):
            self.start('停在哪里了', None)
            state = self.settle()
        launch.assert_called_once()
        self.assertIsNone(launch.call_args.kwargs['harness_override'])
        self.assertNotEqual(launch.call_args.args[2]['permission_mode'], 'read_only')
        self.assertEqual(launch.call_args.args[2]['harness'], 'app')
        self.assertEqual(launch.call_args.args[7]['worker_session_id'], WORKER_SID)
        self.assertIn(STOP_NOTICE, launch.call_args.args[4])
        await_completion.assert_called_once()
        self.assertFalse(state['manual_stop_active'])
        self.assertIsNone(state['post_stop_turn'])

    def test_short_resume_commands_continue_goal_and_allow_probe_delegate_audit(self):
        for command in ('@3-1 恢复执行', '继续执行', '恢复任务', '接着跑'):
            with self.subTest(command=command):
                teams.append_ledger_entry(SID, 'user', OLD_GOAL)
                teams.update_team_state(SID, status='stopped', record_manual_stop=True)
                replies = iter((PROBE, DELEGATE, '样本已核对。', '复核结束。'))

                def executor(role, prompt, instruction):
                    if role['id'] == 'lead':
                        self.assert_normal_controller(role, prompt)
                    else:
                        self.assertNotIn(STOP_NOTICE, prompt)
                    return next(replies), WORKER_SID if role['id'] == 'lead' else 'research-worker'

                worker = Mock(side_effect=executor)
                with patch.object(goal_anchor, 'continue_team_goal', wraps=goal_anchor.continue_team_goal) as anchor:
                    self.start(command, worker)
                    state = self.settle()
                anchor.assert_called()
                self.assertFalse(state['manual_stop_active'])
                self.assertIsNone(state['post_stop_turn'])
                self.assertIn(f'请延续此前的核心目标与验收要求：{OLD_GOAL}', worker.call_args_list[0].args[1])
                self.assertIn(OLD_CRITERION, worker.call_args_list[0].args[1])
                self.assertEqual([call.args[0]['id'] for call in worker.call_args_list],
                                 ['lead', 'lead', 'researcher', 'lead'])
                self.probe.assert_called_once()
                self.audit.assert_called_once()
                self.probe.reset_mock()
                self.audit.reset_mock()

    def test_new_manual_task_can_delegate_without_downstream_stop_notice(self):
        self.stop_running_task()
        replies = iter((DELEGATE, '已核对登录路径。', '登录问题已处理。'))

        def executor(role, prompt, instruction):
            if role['id'] == 'lead':
                self.assert_normal_controller(role, prompt)
            else:
                self.assertNotIn(STOP_NOTICE, prompt)
            return next(replies), WORKER_SID if role['id'] == 'lead' else 'research-worker'

        worker = Mock(side_effect=executor)
        self.start('别管旧任务了，帮我修 login.py 的 bug', worker)
        self.assertFalse(self.settle()['manual_stop_active'])
        self.assertEqual([call.args[0]['id'] for call in worker.call_args_list], ['lead', 'researcher', 'lead'])
        self.audit.assert_called_once()

    def test_manual_retry_without_new_ledger_entry_unlocks_execution(self):
        self.stop_running_task()
        before_users = [e for e in teams.list_ledger_entries(SID) if e['entry_kind'] == 'user']

        def executor(role, prompt, instruction):
            self.assert_normal_controller(role, prompt)
            return '重试完成。', WORKER_SID

        self.start('重试本轮操作', Mock(side_effect=executor), record_user_entry=False)
        state = self.settle()
        self.assertFalse(state['manual_stop_active'])
        self.assertIsNone(state['post_stop_turn'])
        self.assertEqual([e for e in teams.list_ledger_entries(SID) if e['entry_kind'] == 'user'], before_users)

    def test_pipeline_first_step_receives_nonblocking_notice(self):
        self.cfg.update(mode='pipeline', final_gate={'enabled': False})
        self.cfg['roles'] = [dict(role, review_gate=False, pause_after=False)
                             for role in self.cfg['roles'] if role['id'] in ('lead', 'researcher')]
        teams.update_team_session_config(SID, self.cfg)
        teams.update_team_state(SID, status='stopped', record_manual_stop=True)

        def executor(role, prompt, instruction):
            self.assertFalse(self.state()['manual_stop_active'])
            if role['id'] == 'lead':
                self.assert_normal_controller(role, prompt, probe_enabled=False)
            else:
                self.assertNotIn(STOP_NOTICE, prompt)
            return '当前步骤已完成。', None

        worker = Mock(side_effect=executor)
        self.start('执行本轮新任务', worker)
        self.assertIsNone(self.settle()['post_stop_turn'])
        self.assertEqual([call.args[0]['id'] for call in worker.call_args_list], ['lead', 'researcher'])

    def test_restart_does_not_recover_late_updates_to_a_stopped_turn(self):
        stop_seq = self.stop_running_task()
        teams.update_team_state(SID, status='running', inflight_checkpoint={'user_goal': OLD_GOAL})
        with patch.object(orchestrator, '_ensure_native_resume_watcher') as watch:
            orchestrator.reconcile_interrupted_team_sessions(self.board)
        watch.assert_not_called()
        self.assertEqual(self.state()['status'], 'stopped')
        self.assertEqual(self.state()['manual_stop_seq'], stop_seq)
        self.assertTrue(self.state()['manual_stop_active'])
        for key in ('checkpoint', 'inflight_checkpoint', 'post_stop_turn'):
            self.assertIsNone(self.state()[key])

    def test_checkpoint_resume_is_rejected_while_manual_stop_is_active(self):
        self.stop_running_task()
        worker = Mock()
        with self.assertRaisesRegex(orchestrator.TeamBusyError, '上一轮已手动停止，请直接发送新消息继续'):
            self.start('恢复旧检查点', worker, resume_checkpoint=True,
                       override_checkpoint={'user_goal': OLD_GOAL})
        worker.assert_not_called()
        self.assertTrue(self.state()['manual_stop_active'])
        self.assertFalse(orchestrator.is_team_run_active(SID))
