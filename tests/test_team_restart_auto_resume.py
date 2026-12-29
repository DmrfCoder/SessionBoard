from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError
from unittest.mock import Mock
import sys
import tempfile
import threading
import time
import uuid
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT_DIR / 'scripts'
for _p in (str(ROOT_DIR), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tatai import paths, storage
from tatai.core import team_orchestrator, teams
from tatai.core.board import Board
from tatai.core.followup_state import session_busy
from contextlib import closing
from tatai.core.orchestration import runtime_bridge as bridge
from tatai.core.orchestration.contracts import DeliveryState, NodeStatus, RunRecord, RunStatus, TaskNode
from tatai.core.orchestration.store import OrchestrationStore


def _wait_until(predicate, timeout=6.0, interval=0.03):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class _DummyBoard:
    reconcile_created_team_thread = Board.reconcile_created_team_thread

    def __init__(self, workspace):
        self.lock = threading.RLock()
        self.sessions = {}
        self.followups = {}
        self.event_seq = 0
        self.workspace = str(workspace)

    def bump_event_seq(self):
        self.event_seq += 1

    def record_followup_request(self, *a, **kw):
        pass


class TeamRestartAutoResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / 'data'
        self.workspace = Path(self.tmp.name) / 'ws'
        self.data.mkdir(parents=True, exist_ok=True)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.board = _DummyBoard(self.workspace)
        self._patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(team_orchestrator, 'persist_observed', lambda *a, **kw: None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        stop = getattr(self.board, '_team_native_resume_stop', None)
        if stop is not None:
            stop.set()
        for p in reversed(self._patches):
            p.stop()
        self.tmp.cleanup()

    def test_control_plane_event_blocks_restart_until_ready_idempotently(self):
        sid = self._seed_created_session()
        cp = self._seed_restart_pause(sid)
        self.board._http_serving = threading.Event()
        self.assertFalse(team_orchestrator._probe_local_control_plane_ready(self.board))
        with patch.object(team_orchestrator, 'start_team_turn') as start:
            team_orchestrator._poll_native_resume(self.board, {sid: cp}, set())
            waiting = teams.get_team_session(sid)['state']['checkpoint']
            self.assertTrue(waiting['control_plane_blocked'])
            self.assertIn('等待本地编排控制面就绪', waiting['reason'])
            seq = self.board.event_seq
            team_orchestrator._poll_native_resume(self.board, {sid: waiting}, set())
            self.assertEqual(seq, self.board.event_seq)
            start.assert_not_called()
            self.board._http_serving.set()
            team_orchestrator._poll_native_resume(self.board, {sid: waiting}, set())
            start.assert_called_once()
        self.assertTrue(team_orchestrator._probe_local_control_plane_ready(self.board))
        del self.board._http_serving
        self.assertTrue(team_orchestrator._probe_local_control_plane_ready(self.board))
        self.board._http_serving = Mock()
        self.assertTrue(team_orchestrator._probe_local_control_plane_ready(self.board))

    def test_control_plane_ready_budget_expires_before_general_resume_window(self):
        sid = self._seed_created_session()
        cp = self._seed_restart_pause(sid)
        now = time.time()
        cp.update(paused_at=now - team_orchestrator.RESTART_CONTROL_PLANE_READY_TIMEOUT,
                  auto_resume_until=now + 1800)
        teams.update_team_state(sid, checkpoint=cp)
        self.board._http_serving = threading.Event()
        with patch.object(team_orchestrator, 'start_team_turn') as start, \
                patch.object(team_orchestrator.time, 'time', return_value=now):
            team_orchestrator._poll_native_resume(self.board, {sid: cp}, set())
        start.assert_not_called()
        self._assert_settled(sid, 'failed', '本地编排控制面未能就绪')

    def test_control_plane_wait_never_extends_auto_resume_deadline(self):
        sid = self._seed_created_session()
        cp = self._seed_restart_pause(sid)
        now = time.time()
        cp.update(paused_at=now, auto_resume_until=now, control_plane_blocked=True)
        teams.update_team_state(sid, checkpoint=cp)
        self.board._http_serving = threading.Event()
        with patch.object(team_orchestrator, 'start_team_turn') as start, \
                patch.object(team_orchestrator.time, 'time', return_value=now):
            team_orchestrator._poll_native_resume(self.board, {sid: cp}, set())
        start.assert_not_called()
        self._assert_settled(sid, 'failed', '本地编排控制面未能就绪')

    def _bare_http_board(self, handler):
        board = Board.__new__(Board)
        board._http_serving = threading.Event()
        board.token = 'isolated-test-token'
        HTTPServer.__init__(board, ('127.0.0.1', 0), handler)
        self.addCleanup(HTTPServer.server_close, board)
        return board

    def test_real_http_control_plane_ready_before_during_and_after_serving(self):
        seen = []
        accepted = threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get('X-Board-Token')))
                self.send_response(403)
                self.end_headers()
                accepted.set()
            def log_message(self, *args):
                pass
        board = self._bare_http_board(Handler)
        self.assertFalse(board.is_http_serving())
        with patch.object(team_orchestrator, 'build_opener') as opener:
            self.assertFalse(team_orchestrator._probe_local_control_plane_ready(board))
        opener.assert_not_called()
        worker = threading.Thread(target=board.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        worker.start()
        try:
            self.assertTrue(board._http_serving.wait(1))
            self.assertTrue(team_orchestrator._probe_local_control_plane_ready(board))
            self.assertTrue(accepted.is_set())
            self.assertEqual(seen, [('/internal/team/control/tools', 'isolated-test-token')])
        finally:
            board.shutdown()
            worker.join(2)
        self.assertFalse(board.is_http_serving())
        self.assertFalse(team_orchestrator._probe_local_control_plane_ready(board))

    def test_control_plane_probe_status_failures_and_redirect_guard(self):
        board = self._bare_http_board(BaseHTTPRequestHandler)
        board._http_serving.set()
        opener = Mock()
        for code in (401, 403, 404, 502, 503, 504, 302):
            with self.subTest(code=code), patch.object(team_orchestrator, 'build_opener', return_value=opener) as build:
                opener.open.side_effect = HTTPError('http://127.0.0.1', code, 'test', {}, None)
                self.assertEqual(team_orchestrator._probe_local_control_plane_ready(board), code < 500 and code >= 400)
                proxy, redirects = build.call_args.args
                self.assertEqual(proxy.proxies, {})
                self.assertIsNone(redirects.redirect_request(None, None, 302, '', {}, 'https://example.test'))
                self.assertEqual(opener.open.call_args.kwargs['timeout'], 1.5)
        opener.open.side_effect = None
        response = Mock()
        for code in (200, 204, 500):
            response.status = code
            opener.open.return_value = closing(response)
            with patch.object(team_orchestrator, 'build_opener', return_value=opener):
                self.assertEqual(team_orchestrator._probe_local_control_plane_ready(board), code < 300)
        for error in (URLError('unreachable'), TimeoutError('timeout'), OSError('offline')):
            opener.open.side_effect = error
            with patch.object(team_orchestrator, 'build_opener', return_value=opener):
                self.assertFalse(team_orchestrator._probe_local_control_plane_ready(board, timeout=0.05))

    def test_board_serving_event_clears_on_exception(self):
        board = self._bare_http_board(BaseHTTPRequestHandler)
        def fail(*args, **kwargs):
            self.assertTrue(board.is_http_serving())
            raise RuntimeError('test stop')
        with patch.object(HTTPServer, 'serve_forever', side_effect=fail), self.assertRaisesRegex(RuntimeError, 'test stop'):
            board.serve_forever()
        self.assertFalse(board.is_http_serving())

    def test_control_plane_unready_refuses_real_cli_worker(self):
        for host in ('codex', 'claude', 'antigravity'):
            with self.subTest(host=host):
                cfg = self._make_dynamic_cfg()
                role = dict(cfg['roles'][0], host=host, harness='cli')
                cfg = dict(cfg, roles=[role, *cfg['roles'][1:]])
                sid = self._seed_created_session()
                teams.update_team_session_config(sid, cfg)
                self.board._http_serving = threading.Event()
                with patch.object(bridge, 'current_control_env', return_value={'TOWER_TEAM_STEP_TOKEN': 'test'}), \
                        patch.object(bridge, 'finish_current_step'), \
                        patch.object(team_orchestrator, '_normalize_codex_model_effort', return_value=('gpt-6.1', 'high')), \
                        patch.object(team_orchestrator, '_launch_or_resume_codex_worker') as launch, \
                        patch.object(team_orchestrator, '_launch_or_resume_claude_worker') as resume, \
                        self.assertRaisesRegex(RuntimeError, '本地编排控制面未就绪'):
                    team_orchestrator._execute_role_attempt(self.board, sid, cfg, role, '继续执行')
                launch.assert_not_called()
                resume.assert_not_called()

    def test_light_readonly_inquiry_positive_and_negative_cases(self):
        from tatai.core import team_policy
        for text in ['权益监控是不是还没打通真机巡检', '当前支持真机巡检吗？', '今天运行正常吗', '现状如何', '什么原因？']:
            self.assertTrue(team_policy.is_light_readonly_inquiry(text), text)
        for text in ['', '请修复这个问题好吗？', '设计一个方案？', '部署了吗？', '帮我画个编队图',
                     '优化现状如何？', '实现真机巡检支持', '请写代码', 'a' * 141 + '?', '开始吧']:
            self.assertFalse(team_policy.is_light_readonly_inquiry(text), text)

    def test_light_frontline_downgrades_only_initial_status_inquiry(self):
        role = {'id': '2-2', 'host': 'codex', 'model': 'gpt-6.1', 'effort': 'high'}
        options = dict(user_goal='当前支持真机巡检吗？', entry_id='2-2', initial_user_step=True,
                       is_coordinator=True)
        updated, prompt, codex = team_orchestrator._prepare_light_inquiry_step(role, '询问', ('gpt-6.1', 'high'), **options)
        self.assertEqual(updated['effort'], 'medium')
        self.assertEqual(codex, ('gpt-6.1', 'medium'))
        self.assertIn('【轻问答快查】', prompt)
        self.assertEqual(role['effort'], 'high')
        for override in [dict(initial_user_step=False), dict(is_coordinator=False), dict(effort_override='high'),
                         dict(design_confirm_mode=True), dict(user_goal='请修复真机巡检')]:
            actual, prompt, _ = team_orchestrator._prepare_light_inquiry_step(role, '询问', None, **{**options, **override})
            self.assertEqual(actual['effort'], 'high')
            self.assertNotIn('轻问答快查', prompt)
        rework = dict(role, _is_rework_step=True)
        actual, _, _ = team_orchestrator._prepare_light_inquiry_step(rework, '询问', None, **options)
        self.assertEqual(actual['effort'], 'high')

    def test_restart_cancels_stale_runs_only_for_inactive_sessions(self):
        sid = str(uuid.uuid4())
        self._seed_session(sid, self._make_dynamic_cfg())
        teams.update_team_state(sid, status='idle')
        with patch.object(team_orchestrator.runtime_bridge, 'cancel_stale_runs') as cancel, \
                patch.object(team_orchestrator, 'is_team_run_active', return_value=False):
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        cancel.assert_called_once_with(sid, reason='service_restart')
        with patch.object(team_orchestrator.runtime_bridge, 'cancel_stale_runs') as cancel, \
                patch.object(team_orchestrator, 'is_team_run_active', return_value=True):
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        cancel.assert_not_called()

    def test_initial_frontline_light_inquiry_reaches_executor_downgraded(self):
        cfg = self._make_dynamic_cfg()
        cfg.update(entry_role='2-2', coordinator_role='2-2')
        cfg['roles'][0].update(id='2-2', mention='2-2', effort='high', model='gpt-6.1')
        sid = str(uuid.uuid4())
        self._seed_session(sid, cfg)
        seen = []
        def executor(role, full_prompt, instruction):
            seen.append((role['effort'], instruction))
            return '当前尚未支持真机巡检。', sid
        team_orchestrator.start_team_turn(self.board, sid, prompt='目前支持真机巡检吗？', worker_executor=executor)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertTrue(seen)
        self.assertEqual(seen[0][0], 'medium')
        self.assertIn('【轻问答快查】', seen[0][1])

    def test_restart_preserves_unknown_external_receipt_before_stale_cleanup(self):
        sid = str(uuid.uuid4())
        self._seed_session(sid, self._make_dynamic_cfg(auto_resume=False))
        cp = dict(dynamic_resume_role_id='coder', pending_instruction='核验已有回执', updated_at=time.time())
        teams.update_team_state(sid, status='running', active_role_id='coder', inflight_checkpoint=cp)
        with patch.object(team_orchestrator.runtime_bridge, 'needs_external_recovery', return_value=True), \
                patch.object(team_orchestrator.runtime_bridge, 'evaluate_restart_recovery',
                             return_value={'safe_to_resume': False, 'reason': '外部回执未知'}), \
                patch.object(team_orchestrator.runtime_bridge, 'cancel_stale_runs') as cancel:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        cancel.assert_not_called()
        self.assertEqual(teams.get_team_session(sid)['state']['checkpoint']['kind'], 'recovery_human_verify')

        reason = teams.get_team_session(sid)['state']['checkpoint']['reason']
        self.assertIn('已关闭重启自动恢复', reason)
        self.assertIn('外部操作结果不明', reason)

    def _external_restart(self, *, messages=None, reply='', unreadable=False, auto=True, extra=None):
        sid = str(uuid.uuid4())
        self._seed_session(sid, self._make_dynamic_cfg(auto_resume=auto))
        cp = dict(dynamic_resume_role_id='coder', dynamic_coordinator_role_id='lead',
                  pending_instruction='继续核验和补齐', updated_at=time.time(), side_effect_class='external_side_effect',
                  worker_attaches={'coder': {'worker_sid': 'interrupted', 'baseline_count': 0, 'harness': 'cli'}})
        cp.update(extra or {})
        teams.update_team_state(sid, status='running', active_role_id='coder', inflight_checkpoint=cp)
        transcript = {} if unreadable else {'messages': messages or []}
        with patch.object(bridge, 'needs_external_recovery', return_value=True), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value=reply), \
             patch.object(team_orchestrator, 'read_raw_host_transcript', return_value=transcript), \
             patch.object(team_orchestrator, '_ensure_native_resume_watcher'), \
             patch.object(bridge, 'cancel_stale_runs') as cancel, \
             patch.object(bridge, 'evaluate_restart_recovery',
                          side_effect=lambda root, cp, role, probe_fn: {
                              'safe_to_resume': probe_fn(None) != 'unknown', 'reason': '结果不明'}) as evaluate:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        return sid, teams.get_team_session(sid)['state'], cancel, evaluate

    def test_external_restart_three_states_and_prompt_hard_constraint(self):
        cases = [
            ([{'type': 'function_call', 'name': 'exec_command', 'arguments': {'cmd': 'ls'}, 'output': 'ok'}], '', False, 'not_started'),
            ([{'type': 'function_call', 'name': 'exec_command', 'arguments': {'cmd': 'ssh host "touch /tmp/result"'}, 'output': 'ok'}], '', False, 'ambiguous'),
            ([{'type': 'function_call', 'name': 'exec_command', 'arguments': {'cmd': 'ls'}, 'call_id': 'pending'}], '', False, 'ambiguous'),
            ([], '', True, 'ambiguous'),
            ([], '已有终稿', True, 'completed'),
        ]
        for messages, reply, unreadable, status in cases:
            with self.subTest(status=status, unreadable=unreadable):
                sid, st, cancel, evaluate = self._external_restart(messages=messages, reply=reply, unreadable=unreadable)
                cp = st['checkpoint']
                self.assertEqual(cp['kind'], 'service_restart')
                self.assertEqual(cp['external_recovery_verify']['status'], status)
                self.assertEqual(sum(c.args[0] == sid for c in cancel.call_args_list), 1)
                evaluate.assert_called_once()
                seen = []
                def worker(role, prompt, instruction):
                    seen.append((role['id'], prompt, instruction))
                    return ('已完成', sid)
                with patch.object(team_orchestrator, '_try_attach_inflight_worker', return_value=(None, None, None, None, False)):
                    team_orchestrator.start_team_turn(self.board, sid, resume_checkpoint=True, worker_executor=worker)
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                self.assertTrue(seen)
                if status == 'ambiguous':
                    self.assertIn('外部操作先核验再动作', seen[0][1])
                    self.assertIn('严禁盲目重做', seen[0][2])

    def test_completed_restart_attaches_existing_reply_without_dispatch(self):
        sid, st, _, _ = self._external_restart(reply='已有终稿')
        self.assertEqual(st['checkpoint']['external_recovery_verify']['status'], 'completed')
        with patch.object(team_orchestrator, '_try_attach_inflight_worker',
                          return_value=('已有终稿', 'interrupted', 0, 'cli', True)) as attach, \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value='已有终稿'):
            from unittest.mock import Mock
            worker = Mock(return_value=('汇总完成', sid))
            team_orchestrator.start_team_turn(self.board, sid, resume_checkpoint=True, worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        attach.assert_called()
        self.assertNotIn('coder', [call.args[0]['id'] for call in worker.call_args_list])

    def test_deploy_restart_context_keeps_deploy_and_external_verify(self):
        from tatai.core import worktree_integrator
        cp = {'external_recovery_verify': {'status': 'ambiguous', 'unresolved_actions': ['上传回执待核验']}}
        with patch.object(worktree_integrator, 'active_deploy_batch_for_session', return_value=('root', {'id': 'batch'})), \
             patch.object(worktree_integrator, 'build_deploy_restart_resume_context', return_value='部署批次续跑上下文'):
            context = team_orchestrator._build_service_restart_context(self.board, 'root', cp)
        self.assertIn('部署批次续跑上下文', context)
        self.assertIn('【Tower 重启自动续跑 · 外部操作先核验再动作】', context)

    def test_restart_wave_nonfirst_item_receives_verify_and_later_checkpoint_is_clean(self):
        sid = self._seed_created_session()
        cp = self._seed_restart_pause(sid)
        cp.update(pending_instruction='第一路核验', dynamic_handoff_logged=False, slice='one', scope=['a.txt'],
                  dynamic_remaining_delegations=[{'role_id': 'coder', 'brief': '第二路核验', 'slice': 'two', 'scope': ['b.txt'], 'handoff_logged': False}],
                  external_recovery_verify={'status': 'ambiguous', 'unresolved_actions': ['上传回执待核验']})
        teams.update_team_state(sid, checkpoint=cp)
        seen, snapshots = [], []
        def worker(role, prompt, instruction):
            if role['id'] == 'coder':
                seen.append((prompt, instruction))
            snapshots.append((teams.get_team_session(sid)['state'].get('inflight_checkpoint') or {}).copy())
            return '核验完成', 'worker-' + role['id']
        with patch.object(team_orchestrator, '_try_attach_inflight_worker', return_value=(None, None, None, None, False)):
            team_orchestrator.start_team_turn(self.board, sid, resume_checkpoint=True, worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual(len(seen), 2)
        for prompt, instruction in seen:
            self.assertIn('【Tower 重启自动续跑 · 外部操作先核验再动作】', instruction)
            self.assertIn('外部操作先核验再动作', prompt)
        self.assertTrue(snapshots)
        self.assertTrue(all('external_recovery_verify' not in cp for cp in snapshots))

    def test_external_restart_disabled_guardrails_preserve_unknown_runs(self):
        cases = [(False, {}, '已关闭重启自动恢复'),
                 (True, {'updated_at': time.time() - 1900}, '时效窗口'),
                 (True, {'dynamic_resume_role_id': '', 'pending_stage_plan': []}, '缺少可续跑断点')]
        for auto, extra, reason in cases:
            with self.subTest(reason=reason):
                _, st, cancel, _ = self._external_restart(auto=auto, extra=extra, unreadable=True)
                self.assertEqual(st['checkpoint']['kind'], 'recovery_human_verify')
                self.assertIn(reason, st['checkpoint']['reason'])
                self.assertIn('服务重启打断', st['checkpoint']['reason'])
                cancel.assert_not_called()
        sid, _, _, _ = self._external_restart(unreadable=True)
        cp = dict(dynamic_resume_role_id='coder', side_effect_class='external_side_effect', updated_at=time.time(), worker_attaches={'coder': {'worker_sid': 'interrupted'}})
        teams.update_team_state(sid, status='running', checkpoint=None, inflight_checkpoint=cp,
                                restart_recovery_attempts=[time.time()] * team_orchestrator.RESTART_AUTO_RESUME_MAX_RETRIES)
        with patch.object(bridge, 'needs_external_recovery', return_value=True), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value=''), \
             patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={}), \
             patch.object(bridge, 'cancel_stale_runs') as cancel:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        self.assertIn('防循环', teams.get_team_session(sid)['state']['checkpoint']['reason'])
        cancel.assert_not_called()

    def test_restart_probe_worker_union_handles_redaction_and_limits(self):
        roles = {'coder': {'name': '开发', 'harness': 'cli'}, 'lead': {'name': '主控'}}
        cp = {'dynamic_resume_role_id': 'coder', 'worker_attaches': {
            'coder': {'worker_sid': 'one', 'baseline_count': 2, 'harness': 'app'}}}
        st = {'active_roles': [{'role_id': 'lead', 'worker_sid': 'two', 'worker_baseline': 3}],
              'active_worker_sid': 'three'}
        reasons = ['外部写 [敏感文档链接已脱敏] '
                   '[敏感仓链接已脱敏] ' + str(i) for i in range(10)]
        with patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value='') as extract, \
             patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': []}), \
             patch.object(team_orchestrator, '_classify_company_fallback_progress', return_value={
                 'state': 'ambiguous_external_write', 'actions': [], 'ambiguous_reasons': reasons}):
            progress = team_orchestrator._inspect_restart_external_progress(self.board, st, cp, roles)
        self.assertEqual(extract.call_count, 3)
        self.assertEqual(extract.call_args_list[0].args[2], 2)
        self.assertEqual(extract.call_args_list[1].args[2], 3)
        self.assertEqual(progress['status'], 'ambiguous')
        context = team_orchestrator._build_external_restart_verify_context(progress)
        self.assertNotIn('feishu.cn', str(progress) + context)
        self.assertNotIn('code.byted.org', str(progress) + context)
        self.assertIn('脱敏', context)
        self.assertEqual(len(progress['unresolved_actions']), 8)
        for cp, expected in [({}, 'ambiguous'), ({'external_handle': 'job'}, 'ambiguous'),
                             ({'dynamic_resume_role_id': 'coder'}, 'not_started')]:
            result = team_orchestrator._inspect_restart_external_progress(self.board, {}, cp, roles)
            self.assertEqual(result['status'], expected)
        self.assertFalse(team_orchestrator._is_resumable_inflight_checkpoint({'pending_stage_plan': 'bad'}))
        self.assertTrue(team_orchestrator._is_resumable_inflight_checkpoint({'pending_stage_plan': [{}]}))

    def test_external_restart_second_startup_preserves_both_pause_semantics(self):
        for kind in ('service_restart', 'recovery_human_verify'):
            sid = self._seed_created_session()
            cp = dict(self._seed_restart_pause(sid), kind=kind,
                      external_recovery_verify={'status': 'ambiguous', 'unresolved_actions': ['upload']})
            teams.update_team_state(sid, checkpoint=cp)
            with patch.object(bridge, 'needs_external_recovery') as needs, \
                 patch.object(bridge, 'evaluate_restart_recovery') as evaluate, \
                 patch.object(bridge, 'cancel_stale_runs') as cancel, \
                 patch.object(team_orchestrator, '_ensure_native_resume_watcher'):
                team_orchestrator.reconcile_interrupted_team_sessions(self.board)
            needs.assert_not_called()
            evaluate.assert_not_called()
            self.assertEqual(teams.get_team_session(sid)['state']['checkpoint'], cp)
            if kind == 'recovery_human_verify':
                cancel.assert_not_called()
            teams.disable_team_session(sid)

    def test_manual_stop_with_external_task_never_schedules_restart(self):
        sid = self._seed_created_session()
        teams.update_team_state(sid, status='running', manual_stop_active=True,
                                inflight_checkpoint={'dynamic_resume_role_id': 'coder'})
        with patch.object(bridge, 'needs_external_recovery') as needs, \
             patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watcher:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        needs.assert_not_called()
        watcher.assert_not_called()
        self.assertEqual(teams.get_team_session(sid)['state']['status'], 'stopped')

    def test_codex_priority_lane_contract_at_all_launch_boundaries(self):
        import ast
        import inspect
        from tatai.hosts.codex import turns
        self.assertEqual(inspect.signature(turns.launch_codex_followup).parameters['lane'].default, 'worker')
        tree = ast.parse(inspect.getsource(team_orchestrator._launch_or_resume_codex_worker))
        lane_calls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and any(kw.arg == 'lane' for kw in node.keywords):
                lane = next(kw.value for kw in node.keywords if kw.arg == 'lane')
                for coordinator, expected in [(True, 'priority'), (False, 'worker')]:
                    self.assertEqual(eval(compile(ast.Expression(lane), '<lane>', 'eval'), {'is_coordinator': coordinator}), expected)
                lane_calls.append(node)
        self.assertEqual(len(lane_calls), 2)
        caller = inspect.getsource(team_orchestrator._execute_role_attempt)
        self.assertIn('is_coordinator=is_coordinator,', caller)
        self.assertIn('lane=lane,', inspect.getsource(turns.launch_codex_followup))

    def _make_dynamic_cfg(self, *, auto_resume=True, coder_harness='cli'):
        return teams.validate_team_config({
            'id': 'restart-test-team',
            'name': '重启恢复测试编队',
            'mode': 'dynamic',
            'coordinator_role': 'lead',
            'entry_role': 'lead',
            'max_hops': 8,
            'auto_resume_on_restart': auto_resume,
            'final_gate': {'enabled': False},
            'roles': [
                {
                    'id': 'lead', 'mention': 'lead', 'name': '总控', 'host': 'codex',
                    'harness': 'cli', 'can_delegate': True, 'permission_mode': 'read_only',
                },
                {
                    'id': 'coder', 'mention': 'coder', 'name': '开发', 'host': 'codex',
                    'harness': coder_harness, 'can_delegate': False, 'permission_mode': 'write',
                },
                {
                    'id': 'reviewer', 'mention': 'reviewer', 'name': '审查', 'host': 'claude',
                    'harness': 'cli', 'can_delegate': False, 'permission_mode': 'read_only', 'review_gate': True,
                },
            ],
        })

    def _seed_session(self, sid, cfg):
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'codex',
            'cwd': str(self.workspace),
            'status': 'running',
            'updated_at': time.time(),
        }
        teams.enable_team_session(sid, cfg, data_dir=self.data)

    def _seed_created_session(self, *, coder_harness='cli'):
        sid = str(uuid.uuid4())
        self._seed_session(sid, self._make_dynamic_cfg(coder_harness=coder_harness))
        self.board.sessions[sid].update(created_by_board=True, is_team_root=True)
        self._persist_running_thread(sid)
        return sid

    def _persist_running_thread(self, sid):
        threads = storage.load_created_threads(self.data)
        threads[sid] = dict(self.board.sessions[sid], status='running', status_pending=True)
        storage.save_created_threads(self.data, threads)

    def _seed_restart_pause(self, sid, *, expired=False, required_hosts=()):
        now = time.time()
        cp = {
            'checkpoint_id': 'restart-1',
            'kind': 'service_restart',
            'auto_resume_at': now - 10,
            'auto_resume_until': now - 1 if expired else now + 60,
            'dynamic_resume_role_id': 'coder',
            'dynamic_coordinator_role_id': 'lead',
            'pending_instruction': '继续执行',
            'required_hosts': list(required_hosts),
        }
        teams.update_team_state(sid, status='paused_checkpoint', checkpoint=cp, phase_label='重启恢复中')
        return cp

    def _assert_settled(self, sid, status, reason=None):
        state = teams.get_team_session(sid)['state']
        self.assertEqual(state['status'], status)
        self.assertIsNone(state['checkpoint'])
        self.assertIsNone(state.get('inflight_checkpoint'))
        self.assertIsNone(state.get('phase_label'))
        self.assertFalse(session_busy(self.board, sid))
        persisted = storage.load_created_threads(self.data)[sid]
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')
        self.assertEqual(persisted['status'], 'completed')
        self.assertFalse(persisted['status_pending'])
        if reason:
            for record in (state, self.board.sessions[sid], persisted):
                self.assertIn(reason, record['last_error'])

    def test_reconcile_schedules_precise_checkpoint_auto_resume_and_completes(self):
        sid = self._seed_created_session()
        now = time.time()
        inflight = {
            'dynamic_resume_role_id': 'coder',
            'dynamic_coordinator_role_id': 'lead',
            'dynamic_remaining_delegations': [
                {'role_id': 'reviewer', 'brief': '复核改动', 'handoff_logged': False},
            ],
            'dynamic_feedback_blocks': ['已完成前期调研'],
            'dynamic_hops': 1,
            'dynamic_hop_budget': 8,
            'dynamic_handoff_logged': True,
            'pending_instruction': '实现重启恢复逻辑',
            'user_goal': '支持服务重启自动恢复',
            'role_mandates': {},
            'worker_attaches': {},
            'updated_at': now - 5,
        }
        teams.update_team_state(
            sid,
            status='running',
            turn_id='team_req_before_restart',
            last_user_prompt='支持服务重启自动恢复',
            active_role_id='coder',
            inflight_checkpoint=inflight,
        )

        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch_mock:
            count = team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        self.assertEqual(count, 1)
        watch_mock.assert_called_once_with(self.board, [sid])

        st = teams.get_team_session(sid)['state']
        self.assertEqual(st['status'], 'paused_checkpoint')
        self.assertEqual(storage.load_created_threads(self.data)[sid]['status'], 'completed')
        self.assertIsNone(st['inflight_checkpoint'])
        self.assertEqual(len(st['restart_recovery_attempts']), 1)
        cp = st['checkpoint']
        self.assertEqual(cp['kind'], 'service_restart')
        self.assertEqual(cp['dynamic_resume_role_id'], 'coder')
        self.assertEqual(cp['dynamic_coordinator_role_id'], 'lead')
        self.assertEqual(cp['required_hosts'], [])
        self.assertEqual(cp['restart_attempt'], 1)

        # Before auto_resume_at grace period passes, watcher should wait
        executed_roles = []
        orig_start = team_orchestrator.start_team_turn

        def fake_exec(role, full_prompt, instruction):
            executed_roles.append(role['id'])
            if role['id'] == 'coder':
                return ('开发已完成实现', 'worker-coder-1')
            if role['id'] == 'reviewer':
                return ('<tower-verdict status="PASS">审查通过</tower-verdict>', 'worker-rev-1')
            return ('全部开发与审查已完成，交付成功。', sid)

        with patch.object(
            team_orchestrator,
            'start_team_turn',
            side_effect=lambda *a, **kw: orig_start(*a, worker_executor=fake_exec, **kw),
        ) as start_mock:
            # Too early -> not triggered
            team_orchestrator._poll_native_resume(self.board, {sid: cp}, set())
            start_mock.assert_not_called()

            # Past grace delay -> triggered immediately for CLI-only step
            cp_ready = dict(cp, auto_resume_at=time.time() - 1)
            teams.update_team_state(sid, checkpoint=cp_ready)
            self._persist_running_thread(sid)
            team_orchestrator._poll_native_resume(self.board, {sid: cp_ready}, set())
            start_mock.assert_called_once()

        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self._assert_settled(sid, 'idle')
        # Resumed directly at coder -> reviewer -> lead (never re-ran initial lead!)
        self.assertEqual(executed_roles, ['coder', 'reviewer', 'lead'])
        final_st = teams.get_team_session(sid)['state']
        self.assertIsNone(final_st.get('inflight_checkpoint'))
        self.assertEqual(final_st.get('restart_recovery_attempts'), [])

    def test_plain_ops_checkpoint_and_sqlite_node_auto_resume_after_restart(self):
        for key in ('action_mode', 'task_kind'):
            with self.subTest(key=key):
                sid = self._seed_created_session()
                cp = dict(dynamic_resume_role_id='coder', pending_instruction='核对已有进展', updated_at=time.time(),
                          active_roles=[{'role_id': 'coder', key: 'ops', 'permission_mode': 'write'}])
                teams.update_team_state(sid, status='running', active_role_id='coder', inflight_checkpoint=cp,
                                        active_roles=cp['active_roles'])
                effect = bridge.classify_checkpoint_side_effect({}, {key: 'ops', 'permission_mode': 'write'})
                with closing(OrchestrationStore(self.data / 'orchestration.sqlite3')) as store:
                    store.create_run(RunRecord(sid + ':run', sid))
                    store.add_nodes(sid + ':run', [TaskNode(sid + ':node', task_kind='ops',
                        status=NodeStatus.RUNNING, side_effect_class=effect)])
                with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch:
                    team_orchestrator.reconcile_interrupted_team_sessions(self.board)
                state = teams.get_team_session(sid)['state']
                self.assertEqual(state['checkpoint']['kind'], 'service_restart')
                self.assertIn(sid, watch.call_args.args[1])
                seen = []
                def run_dynamic(*args, resume_frame, **kwargs):
                    seen.append(resume_frame.get('restart_context', ''))
                    return 'completed'
                with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=run_dynamic):
                    team_orchestrator.start_team_turn(self.board, sid, resume_checkpoint=True)
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                self.assertEqual(len(seen), 1)
                self.assertIn('先只读核对', seen[0])
                self.assertIn('外部平台/页面', seen[0])
                self.assertIn('重复提交', seen[0])

    def test_human_recovery_resume_or_new_prompt_unlocks_sqlite_pause(self):
        for resume in (True, False):
            with self.subTest(resume=resume):
                sid = self._seed_created_session()
                cp = dict(self._seed_restart_pause(sid), kind='recovery_human_verify',
                          dynamic_convergence_state={'marker': 'kept'}, worker_attaches={'coder': {'worker_sid': 'existing'}})
                teams.update_team_state(sid, checkpoint=cp)
                with closing(OrchestrationStore(self.data / 'orchestration.sqlite3')) as store:
                    store.create_run(RunRecord(sid + ':run', sid, status=RunStatus.PAUSED,
                                               delivery_state=DeliveryState.PAUSED_NEEDS_HUMAN))
                    store.add_nodes(sid + ':run', [TaskNode(sid + ':node', status=NodeStatus.PAUSED_NEEDS_HUMAN,
                                                          error='unknown receipt')])
                seen = []
                def run_dynamic(*args, resume_frame=None, **kwargs):
                    seen.append(resume_frame)
                    self.assertIsNone(teams.get_team_session(sid)['state']['checkpoint'])
                    return 'completed'
                with patch.object(bridge, 'clear_human_recovery_pause', wraps=bridge.clear_human_recovery_pause) as clear, \
                     patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=run_dynamic):
                    team_orchestrator.start_team_turn(self.board, sid, resume_checkpoint=resume,
                                                     prompt='' if resume else '继续核对进展')
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                    clear.assert_called_once_with(sid)
                self.assertEqual(len(seen), 1)
                if resume:
                    self.assertEqual(seen[0]['convergence_state'], cp['dynamic_convergence_state'])
                    self.assertEqual(seen[0]['worker_attaches'], cp['worker_attaches'])
                with closing(OrchestrationStore(self.data / 'orchestration.sqlite3')) as store:
                    self.assertEqual(store.get_node(sid + ':node').status, NodeStatus.PENDING)
                    self.assertEqual(store.get_node(sid + ':node').error, '')
                    self.assertEqual(store.get_run(sid + ':run').delivery_state, DeliveryState.IN_PROGRESS)
                    self.assertEqual(store.get_run(sid + ':run').status, RunStatus.RUNNING)

    def test_manual_checkpoint_resumes_reset_stage_budget_and_auto_resumes_keep_it(self):
        cases = (
            ('hop_limit_guard', {'hop_limit_kind': 'stage_budget'}, False),
            ('hop_limit_guard', {'hop_limit_kind': 'budget'}, False),
            ('hop_limit_guard', {'hop_limit_kind': 'safety_cap'}, False),
            ('convergence_guard', {'stage_budget_bypassed': True}, False),
            ('harness_unavailable', {'blocked_host': 'codex'}, False),
            ('service_restart', {}, False),
            ('harness_unavailable', {'blocked_host': 'codex'}, True),
            ('service_restart', {'resume_guard_kind': 'hop_limit_guard', 'hop_limit_kind': 'stage_budget'}, True),
        )
        for kind, extra, auto in cases:
            with self.subTest(kind=kind, extra=extra, auto=auto):
                sid = str(uuid.uuid4())
                self._seed_session(sid, self._make_dynamic_cfg())
                cp = dict(self._seed_restart_pause(sid), kind=kind, stage_exec_secs=5400.0,
                          stage_uncached_tokens=3_500_000, **extra)
                teams.update_team_state(sid, checkpoint=cp)
                seen = []

                def run_dynamic(board, root_sid, cfg, role, instruction, *, resume_frame, **kwargs):
                    seen.append((teams.get_team_session(root_sid)['state']['inflight_checkpoint'], resume_frame))
                    return 'completed'

                with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=run_dynamic):
                    team_orchestrator.start_team_turn(
                        self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
                        auto_resume_until=cp['auto_resume_until'] if auto else None,
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                frames, = seen
                for frame in frames:
                    self.assertEqual((frame['stage_exec_secs'], frame['stage_uncached_tokens']),
                                     (5400.0, 3_500_000) if auto else (0.0, 0))
                    self.assertEqual(frame.get('stage_budget_bypassed', False), extra.get('stage_budget_bypassed', False))

    def test_stage_budget_bypass_survives_harness_checkpoint_and_restart_until_next_turn(self):
        sid = str(uuid.uuid4())
        cfg = dict(self._make_dynamic_cfg(), stage_budget_minutes=0, stage_budget_uncached_tokens=100)
        self._seed_session(sid, cfg)
        teams.update_team_state(sid, status='paused_checkpoint', checkpoint={
            'checkpoint_id': 'stage-budget', 'kind': 'hop_limit_guard', 'hop_limit_kind': 'stage_budget',
            'dynamic_resume_role_id': 'lead', 'dynamic_handoff_logged': False,
            'stage_exec_secs': 6000, 'stage_uncached_tokens': 100,
            'pending_instruction': '继续第一阶段',
        })
        calls = []
        inflight_before_disconnect = []

        def worker(role, full_prompt, instruction):
            rid = role['id']
            calls.append(rid)
            if rid == 'coder':
                if not inflight_before_disconnect:
                    inflight_before_disconnect.append(teams.get_team_session(sid)['state']['inflight_checkpoint'])
                    raise team_orchestrator._HarnessUnavailablePause(role=role, host='codex', reason='桌面断连')
                return '第一阶段完成。', 'coder'
            if rid == 'reviewer':
                return '<tower-verdict status="PASS">核验通过</tower-verdict>', 'reviewer'
            if '第一阶段完成。' in instruction:
                return '<tower-delegate to="reviewer" mode="review">核验功能</tower-delegate>', 'lead'
            if '核验通过' in instruction:
                return '本轮完成。', 'lead'
            return '<tower-delegate to="coder" mode="code">继续实现</tower-delegate>', 'lead'

        with patch.object(team_orchestrator, '_extract_step_turn_metrics', return_value={'input_tokens': 100}), \
                patch.object(team_orchestrator, '_ensure_native_resume_watcher'):
            team_orchestrator.start_team_turn(self.board, sid, resume_checkpoint=True,
                                              bypass_stage_budget=True, worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
            self.assertEqual(calls, ['lead', 'coder'])
            state = teams.get_team_session(sid)['state']
            self.assertEqual(state['status'], 'paused_checkpoint')
            self.assertEqual(state['checkpoint']['kind'], 'harness_unavailable')
            self.assertIs(state['checkpoint']['stage_budget_bypassed'], True)
            saved, = inflight_before_disconnect
            self.assertIs(saved['stage_budget_bypassed'], True)
            self.assertEqual(saved['stage_uncached_tokens'], 100)

            teams.update_team_state(sid, status='running', checkpoint=None, inflight_checkpoint=saved)
            self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 1)
            restart_cp = teams.get_team_session(sid)['state']['checkpoint']
            self.assertEqual(restart_cp['kind'], 'service_restart')
            self.assertIs(restart_cp['stage_budget_bypassed'], True)
            self.assertEqual(restart_cp['stage_uncached_tokens'], 100)
            team_orchestrator.start_team_turn(
                self.board, sid, resume_checkpoint=True, expected_checkpoint_id=restart_cp['checkpoint_id'],
                auto_resume_until=restart_cp['auto_resume_until'], worker_executor=worker,
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
            self.assertEqual(calls, ['lead', 'coder', 'coder', 'lead', 'reviewer', 'lead'])
            self.assertEqual(teams.get_team_session(sid)['state']['status'], 'idle')

            team_orchestrator.start_team_turn(self.board, sid, prompt='执行新的任务', worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
            self.assertEqual(calls[-1], 'lead')
            new_cp = teams.get_team_session(sid)['state']['checkpoint']
            self.assertEqual(new_cp['hop_limit_kind'], 'stage_budget')
            self.assertFalse(new_cp.get('stage_budget_bypassed'))

        notes = [entry for entry in teams.list_ledger_entries(sid) if entry['meta'].get('kind') == 'stage_budget_bypassed']
        self.assertEqual([entry['entry_kind'] for entry in notes], ['system'])

    def test_workspace_probe_reports_blocked_missing_and_reuses_stuck_probe(self):
        ok_dir = self.workspace / 'ok'
        ok_dir.mkdir()
        self.assertEqual(team_orchestrator.probe_workspace_access(str(ok_dir)), (True, ''))
        self.assertEqual(team_orchestrator.probe_workspace_access(str(self.workspace / 'gone')), (False, 'missing'))
        self.assertEqual(team_orchestrator.probe_workspace_access(''), (True, ''))

        release = threading.Event()
        calls = []
        real_scandir = team_orchestrator.os.scandir

        def stuck_scandir(path):
            calls.append(path)
            release.wait(5)
            return real_scandir(path)

        blocked_dir = str(self.workspace / 'blocked')
        os_path = Path(blocked_dir)
        os_path.mkdir()
        with patch.object(team_orchestrator.os, 'scandir', side_effect=stuck_scandir):
            self.assertEqual(team_orchestrator.probe_workspace_access(blocked_dir, timeout=0.1), (False, 'blocked'))
            # A stuck probe is reused rather than stacking another blocked thread.
            self.assertEqual(team_orchestrator.probe_workspace_access(blocked_dir, timeout=0.1), (False, 'blocked'))
            self.assertEqual(len(calls), 1)
            release.set()
            self.assertEqual(team_orchestrator.probe_workspace_access(blocked_dir, timeout=2), (True, ''))

    def test_restart_resume_waits_with_hint_while_workspace_is_blocked(self):
        sid = 'restart-workspace-blocked'
        cfg = self._make_dynamic_cfg(auto_resume=True, coder_harness='cli')
        self._seed_session(sid, cfg)
        teams.update_team_state(
            sid, status='running', turn_id='team_req_blocked', last_user_prompt='恢复测试',
            inflight_checkpoint={
                'dynamic_resume_role_id': 'coder', 'dynamic_coordinator_role_id': 'lead',
                'pending_instruction': '继续开发', 'user_goal': '恢复测试', 'worker_attaches': {},
                'updated_at': time.time() - 2,
            },
        )
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher'):
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        cp = dict(teams.get_team_session(sid)['state']['checkpoint'], auto_resume_at=time.time() - 1)
        teams.update_team_state(sid, checkpoint=cp)
        with patch.object(team_orchestrator, 'probe_workspace_access', return_value=(False, 'blocked')), \
                patch.object(team_orchestrator, 'start_team_turn') as start_mock:
            team_orchestrator._poll_native_resume(self.board, {sid: cp}, set())
        start_mock.assert_not_called()
        st = teams.get_team_session(sid)['state']
        self.assertEqual(st['status'], 'paused_checkpoint')
        self.assertIn('可移除宗卷', st['checkpoint']['reason'])
        self.assertTrue(st['checkpoint']['workspace_blocked'])
        # Once readable, the same watcher resumes normally.
        with patch.object(team_orchestrator, 'probe_workspace_access', return_value=(True, '')), \
                patch.object(team_orchestrator, 'start_team_turn') as start_mock:
            team_orchestrator._poll_native_resume(self.board, {sid: st['checkpoint']}, set())
        start_mock.assert_called_once()

    def test_step_waits_for_blocked_workspace_and_surfaces_why(self):
        sid = 'step-workspace-wait'
        cfg = self._make_dynamic_cfg(auto_resume=True)
        self._seed_session(sid, cfg)
        results = iter([(False, 'blocked'), (False, 'blocked'), (True, '')])
        stop = threading.Event()
        seen = {}

        def fake_probe(path, timeout=None):
            outcome = next(results)
            if outcome[0]:
                seen['phase_while_blocked'] = teams.get_team_session(sid)['state'].get('phase_label')
                seen['brief_while_blocked'] = teams.get_team_session(sid)['state'].get('active_task_brief')
            return outcome

        with patch.object(team_orchestrator, 'probe_workspace_access', side_effect=fake_probe), \
                patch.object(team_orchestrator, 'WORKSPACE_WAIT_INTERVAL', 0.01):
            team_orchestrator._wait_workspace_accessible(self.board, sid, str(self.workspace), stop)
        self.assertEqual(seen['phase_while_blocked'], '等待访问工作目录')
        self.assertIn('可移除宗卷', seen['brief_while_blocked'])
        self.assertIsNone(teams.get_team_session(sid)['state'].get('phase_label'))
        # Missing / denied folders do not wait; stop interrupts a blocked wait.
        with patch.object(team_orchestrator, 'probe_workspace_access', return_value=(False, 'missing')):
            team_orchestrator._wait_workspace_accessible(self.board, sid, '/nope', stop)
        stop.set()
        with patch.object(team_orchestrator, 'probe_workspace_access', return_value=(False, 'blocked')):
            with self.assertRaises(InterruptedError):
                team_orchestrator._wait_workspace_accessible(self.board, sid, str(self.workspace), stop)

    def test_native_host_restart_waits_for_host_readiness(self):
        sid = 'restart-native-wait'
        cfg = self._make_dynamic_cfg(auto_resume=True, coder_harness='app')
        self._seed_session(sid, cfg)
        teams.update_team_state(
            sid,
            status='running',
            turn_id='team_req_native',
            last_user_prompt='测试原生等待',
            inflight_checkpoint={
                'dynamic_resume_role_id': 'coder',
                'dynamic_coordinator_role_id': 'lead',
                'pending_instruction': '继续开发',
                'user_goal': '测试原生等待',
                'worker_attaches': {},
                'updated_at': time.time() - 2,
            },
        )
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher'):
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        cp = teams.get_team_session(sid)['state']['checkpoint']
        self.assertEqual(cp['required_hosts'], ['codex'])
        cp['auto_resume_at'] = time.time() - 1
        teams.update_team_state(sid, checkpoint=cp)

        with patch.object(team_orchestrator, 'start_team_turn') as start_mock:
            # Host offline -> does not resume
            with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(False, 'offline', {})):
                ready1 = team_orchestrator._poll_native_resume(self.board, {sid: cp}, set())
            self.assertEqual(ready1, set())
            start_mock.assert_not_called()

            # Host online first poll -> records steady key
            with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, 'ready', {})):
                ready2 = team_orchestrator._poll_native_resume(self.board, {sid: cp}, set())
                self.assertEqual(len(ready2), 1)
                start_mock.assert_not_called()
                # Host online second poll -> triggers resume
                team_orchestrator._poll_native_resume(self.board, {sid: cp}, ready2)
            start_mock.assert_called_once()

    def test_try_attach_inflight_worker_harvests_finished_and_awaits_running_app(self):
        sid = 'restart-attach-root'
        cfg = self._make_dynamic_cfg(auto_resume=True, coder_harness='app')
        self._seed_session(sid, cfg)
        role = cfg['roles'][1]  # coder (codex, app)
        stop_ev = threading.Event()

        # Case 1: Worker already finished on disk -> harvest directly
        wsid_done = 'worker-already-done'
        self.board.sessions[wsid_done] = {'session_id': wsid_done, 'provider': 'codex', 'status': 'completed'}
        attach_done = {
            'worker_sid': wsid_done, 'baseline_count': 2, 'host': 'codex',
            'harness': 'app', 'dispatched_at': time.time() - 10,
        }
        with patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value='已完成的子会话回执'):
            reply, wsid, base, harness, attached = team_orchestrator._try_attach_inflight_worker(
                self.board, sid, role, attach_done, stop_ev,
            )
        self.assertTrue(attached)
        self.assertEqual(reply, '已完成的子会话回执')
        self.assertEqual(wsid, wsid_done)
        self.assertEqual(base, 2)
        self.assertEqual(harness, 'app')

        # Case 2: Desktop-native worker still running -> attach and await completion
        wsid_run = 'worker-still-running'
        self.board.sessions[wsid_run] = {'session_id': wsid_run, 'provider': 'codex', 'status': 'running'}
        attach_run = {
            'worker_sid': wsid_run, 'baseline_count': 4, 'host': 'codex',
            'harness': 'app', 'dispatched_at': time.time() - 15,
        }
        with patch.object(team_orchestrator, '_await_worker_reply', return_value='等待到的桌面端回执') as await_mock:
            reply, wsid, base, harness, attached = team_orchestrator._try_attach_inflight_worker(
                self.board, sid, role, attach_run, stop_ev,
            )
        self.assertTrue(attached)
        self.assertEqual(reply, '等待到的桌面端回执')
        self.assertEqual(wsid, wsid_run)
        await_mock.assert_called_once()

        # Case 3: CLI worker whose process died with no reply -> do not attach, fall back to dispatch
        wsid_cli = 'worker-cli-dead'
        self.board.sessions[wsid_cli] = {'session_id': wsid_cli, 'provider': 'codex', 'status': 'running'}
        attach_cli = {
            'worker_sid': wsid_cli, 'baseline_count': 1, 'host': 'codex',
            'harness': 'cli', 'dispatched_at': time.time() - 10,
        }
        _, _, _, _, attached_cli = team_orchestrator._try_attach_inflight_worker(
            self.board, sid, role, attach_cli, stop_ev,
        )
        self.assertFalse(attached_cli)

    def test_guardrails_disabled_expired_and_crash_loop_circuit_breaker(self):
        now = time.time()

        # 1. Setting disabled -> marks failed, no auto-resume
        sid_off = 'restart-guard-off'
        self._seed_session(sid_off, self._make_dynamic_cfg(auto_resume=False))
        teams.update_team_state(
            sid_off, status='running',
            inflight_checkpoint={'dynamic_resume_role_id': 'lead', 'pending_instruction': 'x', 'updated_at': now - 2},
        )
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch_mock:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        watch_mock.assert_not_called()
        st_off = teams.get_team_session(sid_off)['state']
        self.assertEqual(st_off['status'], 'failed')
        self.assertIn('已关闭重启自动恢复', st_off['last_error'])

        # 2. Expired freshness window (> 30 min) -> marks failed, no auto-resume
        sid_old = 'restart-guard-old'
        self._seed_session(sid_old, self._make_dynamic_cfg(auto_resume=True))
        teams.update_team_state(
            sid_old, status='running',
            inflight_checkpoint={
                'dynamic_resume_role_id': 'lead', 'pending_instruction': 'x',
                'updated_at': now - (team_orchestrator.RESTART_AUTO_RESUME_MAX_AGE + 120),
            },
        )
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch_mock:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        watch_mock.assert_not_called()
        st_old = teams.get_team_session(sid_old)['state']
        self.assertEqual(st_old['status'], 'failed')
        self.assertIn('时效窗口', st_old['last_error'])

        # 3. Five recent recoveries are allowed before the circuit breaker trips.
        sid_loop = 'restart-guard-loop'
        self._seed_session(sid_loop, self._make_dynamic_cfg(auto_resume=True))
        inflight = {'dynamic_resume_role_id': 'lead', 'pending_instruction': 'x', 'updated_at': now - 3}
        for attempt in range(1, 6):
            teams.update_team_state(sid_loop, status='running', checkpoint=None, inflight_checkpoint=inflight)
            with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch_mock:
                self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 1)
            st_loop = teams.get_team_session(sid_loop)['state']
            self.assertEqual(st_loop['status'], 'paused_checkpoint')
            self.assertEqual(st_loop['checkpoint']['restart_attempt'], attempt)
            watch_mock.assert_called_once_with(self.board, [sid_loop])
        teams.update_team_state(sid_loop, status='running', checkpoint=None, inflight_checkpoint=inflight)
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch_mock:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        watch_mock.assert_not_called()
        st_loop = teams.get_team_session(sid_loop)['state']
        self.assertEqual(st_loop['status'], 'failed')
        self.assertIn('防循环保护', st_loop['last_error'])

    def test_conflict_repair_resumes_as_the_same_internal_team_turn(self):
        sid = self._seed_created_session()
        request_id = 'worktree_conflict_restart_test'
        teams.update_team_state(
            sid, status='running', turn_id=request_id, active_internal_worktree_task='resolve_conflict',
            inflight_checkpoint={
                'dynamic_resume_role_id': 'coder', 'pending_instruction': '解冲突并复测',
                'updated_at': time.time(),
            },
        )
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch:
            self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 1)
            # A second startup before the watcher dispatches must preserve the repair marker.
            self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 0)
        watch.assert_called_with(self.board, [sid])
        st = teams.get_team_session(sid)['state']
        cp = st['checkpoint']
        self.assertEqual(cp['kind'], 'service_restart')
        self.assertEqual(cp['active_internal_worktree_task'], 'resolve_conflict')
        self.assertEqual(st['active_internal_worktree_task'], 'resolve_conflict')

        def resume(board, root_sid, cfg, role, instruction, **kwargs):
            self.assertEqual(root_sid, sid)
            self.assertEqual(kwargs['root_req_id'], request_id)
            self.assertEqual(teams.get_team_session(sid)['state']['active_internal_worktree_task'], 'resolve_conflict')
            self.assertIn('请先只读核对当前工作区或外部平台/页面已有进展', instruction)
            self.assertFalse(cfg['final_gate']['enabled'])
            return 'completed'

        with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=resume) as flow:
            team_orchestrator.start_team_turn(
                self.board, sid, resume_checkpoint=True, record_user_entry=False,
                expected_checkpoint_id=cp['checkpoint_id'], auto_resume_until=cp['auto_resume_until'],
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        flow.assert_called_once()
        self.assertEqual(teams.get_team_session(sid)['state']['last_turn_outcome'], 'completed')

    def test_manual_stop_cancels_pending_service_restart_recovery(self):
        sid = self._seed_created_session()
        teams.update_team_state(
            sid, status='running',
            inflight_checkpoint={'dynamic_resume_role_id': 'lead', 'pending_instruction': 'x', 'updated_at': time.time() - 2},
        )
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher'):
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        paused = teams.get_team_session(sid)['state']
        self.assertEqual(paused['status'], 'paused_checkpoint')
        self._persist_running_thread(sid)

        team_orchestrator.interrupt_team_session(self.board, sid)
        stale_candidate = dict(paused['checkpoint'], auto_resume_until=time.time() - 1)
        team_orchestrator._poll_native_resume(self.board, {sid: stale_candidate}, set())
        self._assert_settled(sid, 'stopped', '在看板上停止')
        st = teams.get_team_session(sid)['state']
        self.assertEqual(st['restart_recovery_attempts'], [])
        self.assertFalse(team_orchestrator._is_auto_resumable(st, time.time()))

    def test_startup_expires_restart_checkpoint_and_reconciles_legacy_terminal_threads(self):
        expired_sid = self._seed_created_session()
        cp = self._seed_restart_pause(expired_sid, expired=True)
        terminal_sessions = {}
        for status in ('stopped', 'failed', 'completed', 'idle'):
            sid = self._seed_created_session()
            terminal_sessions[status] = sid
            teams.update_team_state(
                sid, status=status, checkpoint=cp, phase_label='重启恢复中',
                last_turn_outcome='completed' if status == 'idle' else status,
            )
        # The newer observed record may already be complete when the created-thread row is stale.
        self.board.sessions[terminal_sessions['completed']]['status'] = 'completed'
        unrelated = str(uuid.uuid4())
        self.board.sessions[unrelated] = {'session_id': unrelated, 'status': 'running'}
        self._persist_running_thread(unrelated)
        unrelated_before = storage.load_created_threads(self.data)[unrelated]

        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch:
            self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 1)
        watch.assert_not_called()
        self._assert_settled(expired_sid, 'failed', '超过时效窗口')
        for status, sid in terminal_sessions.items():
            with self.subTest(status=status):
                self._assert_settled(sid, status)
        self.assertEqual(storage.load_created_threads(self.data)[unrelated], unrelated_before)

    def test_offline_native_host_fails_when_running_watcher_reaches_deadline(self):
        sid = self._seed_created_session(coder_harness='app')
        cp = self._seed_restart_pause(sid, required_hosts=['codex'])
        with patch.object(team_orchestrator, 'NATIVE_AUTO_RESUME_INTERVAL', 0.01), \
                patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(False, 'offline', {})) as health, \
                patch.object(team_orchestrator, 'start_team_turn') as start:
            team_orchestrator._ensure_native_resume_watcher(self.board, [sid])
            self.assertTrue(_wait_until(lambda: health.called))
            self.assertEqual(teams.get_team_session(sid)['state']['status'], 'paused_checkpoint')
            teams.update_team_state(sid, checkpoint=dict(cp, auto_resume_until=time.time() - 1))
            self.assertTrue(_wait_until(lambda: self.board._team_native_resume_thread is None))
        start.assert_not_called()
        self._assert_settled(sid, 'failed', '所需宿主通道未能就绪')

    def test_restart_executor_start_failure_clears_checkpoint(self):
        sid = self._seed_created_session()
        cp = self._seed_restart_pause(sid)
        with patch.object(team_orchestrator.threading.Thread, 'start', side_effect=RuntimeError('执行器无法启动')), \
                patch.object(team_orchestrator, 'probe_workspace_access', return_value=(True, '')), \
                self.assertLogs(team_orchestrator._LOG, level='ERROR'):
            team_orchestrator._poll_native_resume(self.board, {sid: cp}, set())
        self._assert_settled(sid, 'failed', '执行器无法启动')

    def test_restart_executor_disconnect_after_start_settles_instead_of_pausing_again(self):
        sid = self._seed_created_session(coder_harness='app')
        cp = self._seed_restart_pause(sid, required_hosts=['codex'])

        def disconnected(role, _prompt, _instruction):
            raise team_orchestrator._HarnessUnavailablePause(role=role, host='codex', reason='执行器已失联')

        team_orchestrator.start_team_turn(
            self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
            auto_resume_until=cp['auto_resume_until'], worker_executor=disconnected,
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self._assert_settled(sid, 'failed', '执行器已失联')

    def test_interrupt_team_session_cancels_antigravity_remote_and_supports_force_and_cleanup(self):
        sid = 'team-agy-stop-root'
        wsid = 'team-agy-stop-worker'
        cfg = self._make_dynamic_cfg(auto_resume=True)
        self._seed_session(sid, cfg)
        self.board.sessions[sid]['provider'] = 'antigravity'
        self.board.sessions[wsid] = {
            'session_id': wsid,
            'native_session_id': wsid,
            'provider': 'antigravity',
            'status': 'running',
        }
        teams.update_team_state(
            sid,
            status='running',
            active_role_id='lead',
            active_worker_sid=wsid,
            active_roles=[{'role_id': 'lead', 'worker_sid': wsid}],
        )
        ev = threading.Event()
        team_orchestrator._active_stop_events[sid] = ev
        try:
            with patch.object(team_orchestrator, 'cancel_antigravity_invocation', return_value=True) as cancel_mock:
                res = team_orchestrator.interrupt_team_session(self.board, sid)
            self.assertTrue(res['ok'])
            self.assertTrue(res.get('canceled_remote'))
            self.assertTrue(ev.is_set())
            cancel_mock.assert_called_once_with(wsid)
            self.assertIn(wsid, team_orchestrator.antigravity_stops(self.board))

            # Force stop clears stop markers and immediately completes stuck sessions
            team_orchestrator.antigravity_stops(self.board)[sid] = time.time() - 10
            teams.update_team_state(
                sid, status='running', active_worker_sid=wsid,
                active_roles=[{'role_id': 'lead', 'worker_sid': wsid}],
            )
            self.board.sessions[sid]['status'] = 'running'
            self.board.sessions[wsid]['status'] = 'running'
            with patch.object(team_orchestrator, 'cancel_antigravity_invocation', return_value=True) as cancel_mock2:
                res_force = team_orchestrator.interrupt_team_session(self.board, sid, force=True)
            self.assertEqual(res_force.get('status'), 'stopped')
            cancel_mock2.assert_called_once_with(wsid)
            self.assertNotIn(sid, team_orchestrator.antigravity_stops(self.board))
            self.assertNotIn(wsid, team_orchestrator.antigravity_stops(self.board))
            self.assertEqual(self.board.sessions[sid]['status'], 'completed')
            self.assertEqual(self.board.sessions[wsid]['status'], 'completed')
        finally:
            team_orchestrator._active_stop_events.pop(sid, None)

        # Starting a new turn clears any stale stop marker left on root_session_id
        team_orchestrator.antigravity_stops(self.board)[sid] = time.time() - 5
        team_orchestrator.start_team_turn(
            self.board,
            sid,
            prompt='新的一轮',
            worker_executor=lambda role, fp, ins: ('已完成', sid),
        )
        self.assertTrue(_wait_until(lambda: teams.get_team_session(sid)['state']['status'] == 'idle'))
        self.assertNotIn(sid, team_orchestrator.antigravity_stops(self.board))

    def test_user_confirmation_and_worker_activity_refresh_restart_freshness_window(self):
        now = time.time()
        stale_ts = now - (team_orchestrator.RESTART_AUTO_RESUME_MAX_AGE + 300)

        # 1. Answering a question card refreshes inflight_checkpoint.updated_at on a running turn
        sid_confirm = 'restart-fresh-confirm'
        wsid_confirm = 'worker-fresh-confirm'
        self._seed_session(sid_confirm, self._make_dynamic_cfg(auto_resume=True))
        teams.bind_worker_session(sid_confirm, 'lead', wsid_confirm, 'antigravity', 'native-confirm')
        turn_seq = teams.append_ledger_entry(sid_confirm, 'user', '部署本机客户端')
        teams.update_team_state(
            sid_confirm,
            status='running',
            turn_start_seq=turn_seq,
            active_role_id='lead',
            active_worker_sid=wsid_confirm,
            inflight_checkpoint={
                'dynamic_resume_role_id': 'lead',
                'pending_instruction': '继续安装',
                'updated_at': stale_ts,
                'worker_attaches': {'lead': {'worker_sid': wsid_confirm, 'baseline_count': 0}},
            },
        )
        teams.record_user_question_confirmation(
            wsid_confirm,
            {'q0': '强制立即覆盖安装'},
            questions=[{'id': 'q0', 'question': '如何处理在途协同任务？'}],
            source='board_desktop',
            provider='antigravity',
            ticket_id='desktop-1:worker-fresh-confirm',
        )
        refreshed = teams.get_team_session(sid_confirm)['state']['inflight_checkpoint']
        self.assertGreater(refreshed['updated_at'], stale_ts)
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch_mock:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        watch_mock.assert_called_once()
        st_confirm = teams.get_team_session(sid_confirm)['state']
        self.assertEqual(st_confirm['status'], 'paused_checkpoint')
        self.assertEqual(st_confirm['checkpoint']['kind'], 'service_restart')

        # 2. Even if inflight_checkpoint.updated_at is stale, recent attached worker activity keeps it resumable
        sid_worker = 'restart-fresh-worker'
        wsid_worker = 'worker-fresh-active'
        self._seed_session(sid_worker, self._make_dynamic_cfg(auto_resume=True))
        teams.bind_worker_session(sid_worker, 'lead', wsid_worker, 'antigravity', 'native-worker')
        turn_seq2 = teams.append_ledger_entry(sid_worker, 'user', '部署本机客户端')
        teams.advance_worker_cursor(sid_worker, 'lead', turn_seq2)
        teams.update_team_state(
            sid_worker,
            status='running',
            turn_start_seq=turn_seq2,
            active_role_id='lead',
            active_worker_sid=wsid_worker,
            inflight_checkpoint={
                'dynamic_resume_role_id': 'lead',
                'pending_instruction': '继续安装',
                'updated_at': stale_ts,
                'worker_attaches': {'lead': {'worker_sid': wsid_worker, 'baseline_count': 0}},
            },
        )
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch_mock2:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        watch_mock2.assert_called_once()
        st_worker = teams.get_team_session(sid_worker)['state']
        self.assertEqual(st_worker['status'], 'paused_checkpoint')
        self.assertEqual(st_worker['checkpoint']['kind'], 'service_restart')

        # 3. Stale checkpoint + recent user_confirmation ledger entry without checkpoint touch still resumes
        sid_ledger = 'restart-fresh-ledger'
        wsid_ledger = 'worker-fresh-ledger'
        self._seed_session(sid_ledger, self._make_dynamic_cfg(auto_resume=True))
        turn_seq3 = teams.append_ledger_entry(sid_ledger, 'user', '部署本机客户端')
        teams.append_ledger_entry(sid_ledger, 'user_confirmation', '- 是否强制安装？：是', role_id='lead')
        teams.update_team_state(
            sid_ledger,
            status='running',
            turn_start_seq=turn_seq3,
            active_role_id='lead',
            active_worker_sid=wsid_ledger,
            inflight_checkpoint={
                'dynamic_resume_role_id': 'lead',
                'pending_instruction': '继续安装',
                'updated_at': stale_ts,
                'worker_attaches': {'lead': {'worker_sid': wsid_ledger, 'baseline_count': 0}},
            },
        )
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch_mock3:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        watch_mock3.assert_called_once()
        st_ledger = teams.get_team_session(sid_ledger)['state']
        self.assertEqual(st_ledger['status'], 'paused_checkpoint')
        self.assertEqual(st_ledger['checkpoint']['kind'], 'service_restart')

    def test_interpreter_shutdown_during_subtask_dispatch_preserves_checkpoint_for_restart_resume(self):
        """Regression: `cannot schedule new futures after interpreter shutdown` during Tower restart
        must NOT overwrite durable `running` + `inflight_checkpoint` with `status='failed'`.
        """
        import concurrent.futures

        sid = self._seed_created_session()
        self.addCleanup(team_orchestrator.reset_service_shutdown)

        def fail_on_submit(*_args, **_kwargs):
            # Simulate `@3-1` having already persisted its delegation inflight checkpoint
            # right before Python entered interpreter shutdown and ThreadPoolExecutor.submit rejected work.
            teams.update_team_state(
                sid,
                inflight_checkpoint={
                    'dynamic_resume_role_id': 'coder',
                    'dynamic_coordinator_role_id': 'lead',
                    'pending_instruction': '核对 6032630 漏斗数据',
                    'updated_at': time.time(),
                },
            )
            raise RuntimeError('cannot schedule new futures after interpreter shutdown')

        with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=fail_on_submit):
            team_orchestrator.start_team_turn(self.board, sid, prompt='核对 6032630 漏斗数据')
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        # Durable state must stay `running` with its inflight_checkpoint intact and NO `last_error`.
        st_after_shutdown = teams.get_team_session(sid)['state']
        self.assertEqual(st_after_shutdown['status'], 'running')
        self.assertIsNone(st_after_shutdown.get('last_error'))
        self.assertEqual(
            (st_after_shutdown.get('inflight_checkpoint') or {}).get('dynamic_resume_role_id'),
            'coder',
        )

        # On next Tower startup, reconcile_interrupted_team_sessions automatically schedules restart resume.
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch_mock:
            self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 1)
        watch_mock.assert_called_once_with(self.board, [sid])
        st_reconciled = teams.get_team_session(sid)['state']
        self.assertEqual(st_reconciled['status'], 'paused_checkpoint')
        self.assertEqual(st_reconciled['checkpoint']['kind'], 'service_restart')

        # Direct `_run_team_subtasks` guard converts ThreadPoolExecutor interpreter shutdown error cleanly.
        from types import SimpleNamespace
        fake_ctx = SimpleNamespace(
            lock=threading.RLock(),
            subtasks=[],
            phase='coordinator',
            stop_event=threading.Event(),
            wakeup_event=threading.Event(),
            mid_turn_inbox=[],
            coordinator_busy=False,
        )
        fake_handle = SimpleNamespace(future=None)
        with patch.object(
            concurrent.futures.ThreadPoolExecutor,
            'submit',
            side_effect=RuntimeError('cannot schedule new futures after interpreter shutdown'),
        ):
            with self.assertRaises(team_orchestrator._ServiceShutdownInterrupt):
                team_orchestrator._run_team_subtasks(
                    fake_ctx, [fake_handle], lambda *_: None, lambda *_: None,
                )

    def test_begin_service_shutdown_wakes_and_exits_active_turn_without_marking_failed_or_stopped(self):
        sid = self._seed_created_session()
        self.addCleanup(team_orchestrator.reset_service_shutdown)
        entered = threading.Event()

        def waiting_flow(board, root_sid, cfg, role, instruction, **kwargs):
            teams.update_team_state(
                root_sid,
                inflight_checkpoint={
                    'dynamic_resume_role_id': 'lead',
                    'pending_instruction': instruction,
                    'updated_at': time.time(),
                },
            )
            entered.set()
            while not team_orchestrator.is_service_shutting_down():
                time.sleep(0.01)
            team_orchestrator._check_step_cancellation(kwargs.get('stop_event'))
            return 'completed'

        with patch.object(team_orchestrator, '_run_dynamic_flow', side_effect=waiting_flow):
            team_orchestrator.start_team_turn(self.board, sid, prompt='执行巡检核对')
            self.assertTrue(entered.wait(3.0))
            team_orchestrator.begin_service_shutdown()
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        team_orchestrator.reset_service_shutdown()
        st = teams.get_team_session(sid)['state']
        self.assertEqual(st['status'], 'running')
        self.assertIsNone(st.get('last_error'))
        self.assertIsNotNone(st.get('inflight_checkpoint'))
        self.assertFalse(st.get('manual_stop_active'))

    def test_dag_executor_propagates_interpreter_shutdown_without_marking_node_failed(self):
        import concurrent.futures
        from tatai.core.orchestration import dag_executor
        from tatai.core.orchestration.contracts import NodeStatus, RunRecord, SideEffectClass, TaskKind, TaskNode
        from tatai.core.orchestration.store import OrchestrationStore

        store = OrchestrationStore(self.data / 'orchestration.sqlite3')
        self.addCleanup(store.close)
        run_id = 'dag-shutdown-test'
        store.create_run(RunRecord(run_id, 'sess-1', coordinator_role='3-1'))
        store.add_nodes(run_id, [TaskNode(
            'n1', role_id='1-2', task_kind=TaskKind.RESEARCH,
            side_effect_class=SideEffectClass.READ_ONLY_IDEMPOTENT,
        )])
        with patch.object(
            concurrent.futures.ThreadPoolExecutor,
            'submit',
            side_effect=RuntimeError('cannot schedule new futures after interpreter shutdown'),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                dag_executor.execute_dag(store, run_id, lambda *_, **__: {'status': 'completed'})
        self.assertIn('interpreter shutdown', str(ctx.exception))
        node = store.list_nodes(run_id)[0]
        self.assertNotEqual(node.status, NodeStatus.FAILED)


if __name__ == '__main__':
    unittest.main()
