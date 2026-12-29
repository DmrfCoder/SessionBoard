"""Operator prompt exemption and per-worker role binding at orchestration dispatch."""
from contextlib import ExitStack
from pathlib import Path
import sys
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai import paths
from tatai.core import team_orchestrator as orch, teams, worktree_guard
from tatai.web.handlers import worktree as handlers
from tests.test_worktree_core import GitWorktreeFixture


class OperatorWorktreePromptTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.sid = str(uuid.uuid4())
        _, self.checkout = self.create(self.sid, host='team')
        self.board = SimpleNamespace(
            lock=RLock(), sessions={self.sid: {'session_id': self.sid, 'provider': 'codex',
                'cwd': str(self.checkout), 'title': '隔离测试', 'status': 'completed'}},
            followups={}, rollout_paths={}, worktree_store=self.store,
            update_followup=Mock(), bump_event_seq=Mock(),
        )
        self.cfg = teams.validate_team_config({'id': 'operator-test', 'mode': 'dynamic', 'roles': [
            {'id': rid, 'name': rid, 'mention': rid, 'host': 'codex'}
            for rid in ('3-1', '2-1', 'operator', 'browser')]})
        teams.enable_team_session(self.sid, self.cfg)
        self.enterContext(patch.object(orch, 'register_followup_intent'))
        self.enterContext(patch.object(orch, 'read_raw_host_transcript', return_value={'messages': []}))
        self.enterContext(patch.object(orch, '_format_worker_app_title', return_value='Worker'))

    def role(self, rid='operator', **kwargs):
        return dict(next(r for r in self.cfg['roles'] if r['id'] == rid), **kwargs)

    def assert_exempt(self, prompt):
        for marker in (worktree_guard.WORKTREE_DEPLOY_INTRO, worktree_guard.WORKTREE_DEPLOY_NOTICE,
                       '<tower-worktree-status>', '<tower-worktree-context>'):
            self.assertNotIn(marker, prompt)

    def assert_binding(self, sid, binding):
        self.assertEqual(self.board.sessions[sid]['team_role_id'], binding)
        self.assertEqual(self.board.followups[sid]['team_role_id'], binding)

    def test_unified_dispatch_only_exempts_operator_and_browser(self):
        for rid in ('operator', 'browser', '3-1', '2-1'):
            with self.subTest(role=rid):
                delivered = []
                def stop_at_dispatch(*args, **kwargs):
                    delivered.append(sys._getframe(1).f_locals['full_prompt'])
                    raise RuntimeError('dispatch-boundary')
                with patch.object(orch, '_wait_workspace_accessible', new=stop_at_dispatch), \
                     patch.object(handlers, 'worktree_deploy_prompt', wraps=handlers.worktree_deploy_prompt) as inject:
                    with self.assertRaisesRegex(RuntimeError, '^dispatch-boundary$'):
                        orch._execute_role_attempt(self.board, self.sid, self.cfg, self.role(rid),
                                                   '打开浏览器', worker_executor=Mock())
                self.assertEqual(len(delivered), 1)
                if rid in ('operator', 'browser'):
                    inject.assert_not_called()
                    self.assert_exempt(delivered[0])
                else:
                    inject.assert_called_once()
                    self.assertIn(worktree_guard.WORKTREE_DEPLOY_NOTICE, delivered[0])

    def test_codex_new_and_reuse_bind_exact_slot_on_app_and_cli(self):
        for harness in ('app', 'cli'):
            with self.subTest(harness=harness), ExitStack() as stack:
                worker = str(uuid.uuid4())
                binding = 'operator#codex-app' if harness == 'app' else 'operator#codex:aiden_gw:'
                bridge = Mock(task_id=worker, start_error=None)
                for name, value in (
                    ('check_native_harness_ready', (True, '', {})), ('codex_app_runs_unattended', True),
                    ('codex_project_for', 'main-project'), ('start_named_thread', {'id': worker}),
                    ('AppNativeBridge', bridge), ('AppServerBridge', bridge)):
                    stack.enter_context(patch.object(orch, name, return_value=value))
                stack.enter_context(patch.object(orch.app_server_bridge, 'wait_for_bridge_thread_ready', return_value=True))
                stack.enter_context(patch.object(orch, 'cli_dispatch_prompt', side_effect=lambda b, p, s, text, r: text))
                def followup(board, sid, **kwargs):
                    self.assertEqual(board.sessions[sid]['team_role_id'], binding)
                    board.followups[sid] = {'status': 'running'}
                stack.enter_context(patch.object(orch, 'launch_codex_followup', side_effect=followup))
                args = (self.board, self.sid, self.role(harness=harness), str(self.checkout), '打开浏览器', '打开浏览器', [])
                sid, _, actual = orch._launch_or_resume_codex_worker(*args, None, binding_role_id=binding)
                self.assertEqual(actual, harness)
                self.assert_binding(sid, binding)
                self.board.sessions[sid]['team_role_id'] = '2-1'
                orch._launch_or_resume_codex_worker(*args, {'worker_session_id': sid}, binding_role_id=binding)
                self.assert_binding(sid, binding)

    def test_claude_new_and_reuse_bind_slot_before_followup(self):
        binding = 'operator#claude'
        with patch.object(orch.claude_launch, 'is_trusted', return_value=True), \
             patch.object(orch.cli_turn_runner, 'build_claude_command', return_value=['claude']), \
             patch.object(orch.cli_turn_runner, 'CliTurnRunner'):
            args = (self.board, self.sid, self.role(host='claude'), str(self.checkout), '打开浏览器', '打开浏览器', [])
            sid, _, _ = orch._launch_or_resume_claude_worker(*args, None, binding_role_id=binding)
        self.assert_binding(sid, binding)
        def followup(board, sid, **kwargs):
            self.assertEqual(kwargs['task']['team_role_id'], binding)
            board.followups[sid] = {'status': 'running'}
        self.board.sessions[sid]['team_role_id'] = '2-1'
        with patch.object(orch.claude_launch, 'is_trusted', return_value=True), \
             patch.object(orch, 'cli_dispatch_prompt', side_effect=lambda b, p, s, text, r: text), \
             patch.object(orch, 'launch_claude_followup', side_effect=followup):
            orch._launch_or_resume_claude_worker(*args, {'worker_session_id': sid}, binding_role_id=binding)
        self.assert_binding(sid, binding)

    def test_antigravity_cli_new_and_reuse_bind_exact_slot(self):
        binding = 'operator#antigravity-cli'
        native = str(uuid.uuid4())
        def runner_factory(**kwargs):
            runner = Mock()
            runner.start.side_effect = lambda: kwargs['on_session_id'](native, runner)
            return runner
        with patch.object(orch, '_use_legacy_agy_cli', return_value=False), \
             patch.object(orch.agy_acp, 'AcpTurnRunner', side_effect=runner_factory), \
             patch.object(orch, 'cli_dispatch_prompt', side_effect=lambda b, p, s, text, r: text), \
             patch.object(orch, 'persist_observed'), \
             patch.object(orch, 'schedule_hide_background_conversation'):
            args = (self.board, self.sid, self.role(host='antigravity', harness='cli'),
                    str(self.checkout), '打开浏览器', '打开浏览器', [])
            sid, _, harness = orch._launch_or_resume_antigravity_worker(*args, None, binding_role_id=binding)
            self.assertEqual(harness, 'cli')
            self.assert_binding(sid, binding)
            self.board.sessions[sid]['team_role_id'] = '2-1'
            def followup(board, sid, **kwargs):
                self.assertEqual(kwargs['task']['team_role_id'], binding)
                board.followups[sid] = {'status': 'running'}
            with patch.object(orch, 'launch_antigravity_followup', side_effect=followup):
                orch._launch_or_resume_antigravity_worker(*args, {'worker_session_id': sid}, binding_role_id=binding)
            self.assert_binding(sid, binding)

    def test_antigravity_app_keeps_main_project_and_exempts_first_and_reused_prompt(self):
        for rid in ('operator', 'browser', '2-1'):
            with self.subTest(role=rid), ExitStack() as stack:
                worker, native = str(uuid.uuid4()), str(uuid.uuid4())
                binding = rid + '#antigravity-app'
                stack.enter_context(patch.object(orch, 'check_native_harness_ready', return_value=(True, '', {'direct': True})))
                project = stack.enter_context(patch.object(orch, 'resolve_project_id_for_cwd', return_value='main-project'))
                inject = stack.enter_context(patch.object(handlers, 'antigravity_worktree_prompt', wraps=handlers.antigravity_worktree_prompt))
                stack.enter_context(patch.object(orch, 'schedule_hide_background_conversation'))
                stack.enter_context(patch.object(teams, 'bind_worker_session'))
                def launch(job, **kwargs):
                    self.assertEqual(job['project_id'], 'main-project')
                    self.assertEqual(job['cwd'], str(self.repo))
                    if rid in ('operator', 'browser'):
                        self.assert_exempt(job['prompt'])
                    else:
                        self.assertIn('<tower-worktree-context>', job['prompt'])
                    self.board.sessions[worker] = {'native_session_id': native}
                    self.board.followups[worker] = {}
                    orch.antigravity_launches(self.board)[job['launch_id']]['session_id'] = worker
                    return {'ok': True, 'conversation_id': native}
                stack.enter_context(patch.object(orch, 'run_direct_agentapi_job', side_effect=launch))
                args = (self.board, self.sid, self.role(rid, host='antigravity', harness='app'),
                        str(self.checkout), '打开浏览器', '打开浏览器', [])
                sid, _, _ = orch._launch_or_resume_antigravity_worker(*args, None, binding_role_id=binding)
                project.assert_called_once_with(str(self.repo))
                self.assert_binding(sid, binding)
                self.assertEqual(inject.call_count, int(rid == '2-1'))
                self.board.sessions[sid]['team_role_id'] = '3-1'
                def followup(board, sid, spec):
                    self.assertEqual(board.sessions[sid]['team_role_id'], binding)
                    self.assertEqual(spec['team_role_id'], binding)
                    if rid in ('operator', 'browser'):
                        self.assert_exempt(spec['prompt'])
                send = stack.enter_context(patch.object(orch, 'dispatch_antigravity_sidecar_followup', side_effect=followup))
                orch._launch_or_resume_antigravity_worker(*args, {'worker_session_id': sid}, binding_role_id=binding)
                send.assert_called_once()


if __name__ == '__main__':
    unittest.main()
