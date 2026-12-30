import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_launch

from tatai import paths
from tatai.core import dispatch
from tatai.core.worktree_guard import MAIN_READONLY_REASON
from tatai.hosts.codex import watch
from tatai.hosts.trae.adapter import TraeAdapter
from tatai.web.handlers import worktree as handlers


class ClaudeWorktreeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.data = self.root / 'tower-data'
        self.worktree = self.data / 'worktrees' / 'project' / 'task'
        self.worktree.mkdir(parents=True)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.config = self.root / 'claude.json'

    def test_project_picker_hides_managed_worktrees_but_keeps_explicit_trust(self):
        adjacent = self.data / 'worktrees-manual' / 'task'
        adjacent.mkdir(parents=True)
        alias = self.root / 'worktree-link'
        alias.symlink_to(self.worktree, target_is_directory=True)
        self.assertFalse(claude_launch.is_trusted(self.worktree, self.config))
        for path in (self.worktree, self.repo, adjacent):
            claude_launch.ensure_trusted_folder(path, self.config)
        with patch.object(claude_launch, 'TEMPORARY_ROOTS', ()), patch.object(paths, 'DATA_DIR', self.data):
            projects = claude_launch.trusted_projects(self.config, self.data)
            self.assertEqual(claude_launch.needs_trust(self.config), [])
        self.assertEqual({p['rootPath'] for p in projects}, {str(self.repo), str(adjacent)})
        self.assertTrue(claude_launch.is_trusted(self.worktree, self.config))
        self.assertTrue(claude_launch.is_managed_worktree_path(alias, self.data))
        self.assertFalse(claude_launch.is_managed_worktree_path(adjacent, self.data))
        self.assertFalse(claude_launch.is_managed_worktree_path(self.data / 'worktrees', self.data))

    def test_revoke_preserves_settings_and_runs_after_directory_cleanup(self):
        config = {'theme': 'dark', 'projects': {
            str(self.worktree): {'hasTrustDialogAccepted': True, 'enabledMcpjsonServers': ['tools']},
            str(self.repo): {'hasTrustDialogAccepted': True},
        }}
        self.config.write_text(json.dumps(config), encoding='utf-8')
        self.worktree.rmdir()
        with patch.object(claude_launch.os, 'replace', wraps=claude_launch.os.replace) as replace:
            self.assertTrue(claude_launch.revoke_trusted_folder(self.worktree, self.config))
            self.assertFalse(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        replace.assert_called_once()
        self.assertEqual(replace.call_args.args[1], self.config)
        self.assertFalse(replace.call_args.args[0].exists())
        del config['projects'][str(self.worktree)]['hasTrustDialogAccepted']
        self.assertEqual(json.loads(self.config.read_text(encoding='utf-8')), config)

    def test_revoke_removes_trust_only_entry_and_preserves_file_on_failure(self):
        claude_launch.ensure_trusted_folder(self.worktree, self.config)
        original = self.config.read_bytes()
        with patch.object(claude_launch.os, 'replace', side_effect=OSError('simulated replacement failure')):
            self.assertFalse(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(list(self.root.glob('.claude.json.*')), [])
        self.assertTrue(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        self.assertEqual(json.loads(self.config.read_bytes()), {'projects': {}})

    def test_revoke_ignores_missing_or_malformed_config(self):
        self.assertFalse(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        self.config.write_text('invalid json', encoding='utf-8')
        self.assertFalse(claude_launch.revoke_trusted_folder(self.worktree, self.config))
        self.assertEqual(self.config.read_text(encoding='utf-8'), 'invalid json')


class CodexWorktreeTests(unittest.TestCase):
    def test_refresh_uses_worktree_main_project_and_keeps_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo, worktree = root / 'main', root / 'random-worktree-name'
            repo.mkdir()
            git = ['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null', '-c', 'init.templateDir=']
            for args in (
                ['init'],
                ['-c', 'user.name=Tower', '-c', 'user.email=tower@example.invalid',
                 '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-m', 'Initial'],
                ['worktree', 'add', '--detach', str(worktree)],
            ):
                subprocess.run(git + args, check=True, capture_output=True, text=True)
            nested = worktree / 'src'
            nested.mkdir()
            state = root / 'state.json'
            state.write_text(json.dumps({
                'local-projects': {
                    'main': {'name': '主仓项目', 'rootPaths': [str(repo)]},
                    'explicit': {'name': '明确分配', 'rootPaths': []},
                },
                'thread-project-assignments': {'assigned': {'projectId': 'explicit'}},
            }), encoding='utf-8')
            tasks = {sid: {'provider': 'codex', 'observed_by_board': True}
                     for sid in ('isolated', 'direct', 'assigned')}
            board = SimpleNamespace(lock=threading.Lock(), sessions=tasks, rollout_paths={})
            results = [{'thread': {'cwd': str(cwd)}} for cwd in (nested, repo, worktree)]
            with patch.object(paths, 'GLOBAL_STATE', state), patch.object(paths, 'DATA_DIR', root), \
                 patch.object(watch, 'query_app_server', return_value=results), \
                 patch.object(watch, 'sync_codex_app_unread'), patch.object(watch, 'persist_observed'), \
                 patch.object(watch.time, 'sleep', side_effect=StopIteration):
                with self.assertRaises(StopIteration):
                    watch.refresh_display_metadata(board)
            self.assertEqual(tasks['isolated']['cwd'], str(nested))
            self.assertEqual(tasks['isolated']['project_name'], '主仓项目')
            self.assertEqual(tasks['direct']['project_name'], '主仓项目')
            self.assertEqual(tasks['assigned']['project_name'], '明确分配')
            self.assertEqual(watch._display_project_name(str(nested), None, {}), repo.name)


class TraeWorktreeTests(unittest.TestCase):
    def test_trae_declares_worktree_capability_for_frontend(self):
        adapter = TraeAdapter()
        self.assertIs(adapter.supports_worktree, False)
        capabilities = adapter.capabilities()['trae']
        self.assertIs(capabilities['supports_worktree'], False)
        self.assertIs(capabilities['supports_new_session'], False)
        self.assertIs(capabilities['supports_followup'], True)
        self.assertIn('只读观测与项目归并', capabilities['worktree_reason'])


class MainReadonlyHostTests(unittest.TestCase):
    def test_followups_recover_readonly_from_storage_for_every_cli_host(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(paths, 'DATA_DIR', Path(directory)):
            root = str(Path(directory) / 'repo')
            sid = 'readonly-session'
            board = SimpleNamespace(lock=threading.RLock(), sessions={sid: {'cwd': '/stale', 'native_session_id': sid}})
            handlers._bind_main_readonly(board, sid, root)
            self.assertNotIn('main_readonly', board.sessions[sid])
            for provider in ('codex', 'claude', 'antigravity'):
                with self.subTest(provider=provider), patch.object(dispatch, f'launch_{provider}_followup') as launch:
                    dispatch._launch_cli_followup_spec(board, sid, {
                        'provider': provider, 'request_id': 'request-1', 'prompt': '读取代码',
                    })
                    options = launch.call_args.kwargs
                    self.assertTrue(options['read_only'])
                    self.assertEqual(options['cwd'], root)
                    self.assertIn(MAIN_READONLY_REASON, options['prompt'])
                    if provider == 'claude':
                        self.assertTrue(options['read_only_shell'])


class HostStopHandoffTests(unittest.TestCase):
    def _context(self, provider, **fields):
        from tatai.web.handlers import claude, antigravity
        module = claude if provider == 'claude' else antigravity
        cls = module.ClaudeHandlers if provider == 'claude' else module.AntigravityHandlers
        handler = cls()
        handler.server = SimpleNamespace()
        event = {'session_id': 'root', 'hook_event_name': 'Stop', 'fully_idle': True}
        event.update(fields)
        return module, handler, event

    def test_normal_stop_prepares_before_completion(self):
        for provider in ('claude', 'antigravity'):
            with self.subTest(provider=provider):
                module, handler, event = self._context(provider)
                with patch.object(module.worktree, 'settle_background_periodic_watch'), \
                     patch.object(module.schedule_store, 'session_watch_armed_at', return_value=17), \
                     patch('tatai.core.team_orchestrator.is_team_run_active', return_value=False), \
                     patch.object(module.worktree, 'prepare_post_deploy_report_wait', return_value=True) as prepare, \
                     patch.object(module.worktree, 'handoff_completion_suppressed') as suppress:
                    self.assertEqual(getattr(handler, f'_{provider}_completion_context')(event), (True, 17))
                    prepare.assert_called_once_with(handler.server, 'root')
                    suppress.assert_not_called()

    def test_error_cancel_and_non_stop_do_not_suppress(self):
        for provider in ('claude', 'antigravity'):
            for fields in ({'error': 'failed'}, {'user_canceled': True}, {'board_stopped': True},
                           {'hook_event_name': 'StopFailure'}, {'hook_event_name': 'SessionEnd'}):
                with self.subTest(provider=provider, fields=fields):
                    module, handler, event = self._context(provider, **fields)
                    with patch.object(module.worktree, 'settle_background_periodic_watch'), \
                         patch.object(module.schedule_store, 'session_watch_armed_at', return_value=17), \
                         patch.object(module.worktree, 'prepare_post_deploy_report_wait') as prepare, \
                         patch.object(module.worktree, 'handoff_completion_suppressed') as suppress:
                        self.assertEqual(getattr(handler, f'_{provider}_completion_context')(event), (False, 17))
                        prepare.assert_not_called()
                        suppress.assert_not_called()

    def test_continuing_stop_skips_preparation(self):
        for provider in ('claude', 'antigravity'):
            with self.subTest(provider=provider):
                module, handler, event = self._context(provider)
                with patch.object(module.worktree, 'prepare_post_deploy_report_wait') as prepare, \
                     patch.object(module.worktree, 'settle_background_periodic_watch') as settle:
                    self.assertEqual(getattr(handler, f'_{provider}_completion_context')(event, continuing=True),
                                     (False, None))
                    prepare.assert_not_called()
                    settle.assert_not_called()

    def test_child_busy_and_non_idle_stop_use_existing_suppression(self):
        for provider in ('claude', 'antigravity'):
            cases = [({'subagent': True}, False), ({'is_child_continuation': True}, False), ({}, True)]
            if provider == 'antigravity':
                cases.append(({'fully_idle': False}, False))
            for fields, busy in cases:
                with self.subTest(provider=provider, fields=fields, busy=busy):
                    module, handler, event = self._context(provider, **fields)
                    with patch.object(module.worktree, 'settle_background_periodic_watch'), \
                         patch.object(module.schedule_store, 'session_watch_armed_at', return_value=17), \
                         patch('tatai.core.team_orchestrator.is_team_run_active', return_value=busy), \
                         patch.object(module.worktree, 'prepare_post_deploy_report_wait') as prepare, \
                         patch.object(module.worktree, 'handoff_completion_suppressed', return_value=True) as suppress:
                        self.assertEqual(getattr(handler, f'_{provider}_completion_context')(event), (True, 17))
                        prepare.assert_not_called()
                        suppress.assert_called_once_with(handler.server, 'root')

    def test_prepare_failure_does_not_hide_completion(self):
        for provider in ('claude', 'antigravity'):
            with self.subTest(provider=provider):
                module, handler, event = self._context(provider)
                with patch.object(module.worktree, 'settle_background_periodic_watch'), \
                     patch.object(module.schedule_store, 'session_watch_armed_at', return_value=17), \
                     patch('tatai.core.team_orchestrator.is_team_run_active', return_value=False), \
                     patch.object(module.worktree, 'prepare_post_deploy_report_wait', side_effect=RuntimeError):
                    self.assertEqual(getattr(handler, f'_{provider}_completion_context')(event), (False, 17))

    def test_claude_http_stop_prepares_and_suppresses_unread(self):
        from tests import test_claude_http as fixture_module
        from tatai.web.handlers import claude
        fixture = fixture_module.ClaudeHTTPTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        sid = fixture.hook('UserPromptSubmit', prompt='检查任务')[1]['session_id']

        def prepare(board, session_id):
            self.assertEqual(session_id, sid)
            self.assertEqual(board.sessions[sid]['status'], 'running')
            self.assertFalse(board.lock._is_owned())
            return True

        with patch.object(claude.worktree, 'prepare_post_deploy_report_wait', side_effect=prepare) as prepare_mock:
            fixture.hook('Stop')
            prepare_mock.assert_called_once()
        self.assertEqual(fixture.board.sessions[sid]['status'], 'completed')
        self.assertFalse(fixture.board.sessions[sid]['app_unread'])

    def test_claude_http_policy_block_passes_continuing(self):
        from tests import test_claude_http as fixture_module
        from tatai.web.handlers import claude
        fixture = fixture_module.ClaudeHTTPTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hook('UserPromptSubmit', prompt='继续任务')
        with patch.object(claude.hook_bridge, 'request_policy', return_value={'block': True}), \
             patch.object(claude.worktree, 'prepare_post_deploy_report_wait') as prepare:
            fixture.hook('Stop')
            prepare.assert_not_called()

    def test_antigravity_http_idle_stop_prepares_and_suppresses_unread(self):
        from tests import test_antigravity_http as fixture_module
        from tatai.web.handlers import antigravity
        fixture = fixture_module.AntigravityHttpTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        sid = fixture.hook('PreInvocation', invocationNum=1)['session_id']

        def prepare(board, session_id):
            self.assertEqual(session_id, sid)
            self.assertEqual(board.sessions[sid]['status'], 'running')
            self.assertFalse(board.lock._is_owned())
            return True

        with patch.object(antigravity.worktree, 'prepare_post_deploy_report_wait', side_effect=prepare) as prepare_mock:
            fixture.hook('Stop', executionNum=1, terminationReason='SUCCESS', fullyIdle=True)
            prepare_mock.assert_called_once()
        self.assertEqual(fixture.board.sessions[sid]['status'], 'completed')
        self.assertFalse(fixture.board.sessions[sid]['app_unread'])

    def test_antigravity_http_policy_block_passes_continuing(self):
        from tests import test_antigravity_http as fixture_module
        from tatai.web.handlers import antigravity
        fixture = fixture_module.AntigravityHttpTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hook('PreInvocation', invocationNum=1)
        with patch.object(antigravity.hook_bridge, 'request_policy', return_value={'block': True}), \
             patch.object(antigravity.worktree, 'prepare_post_deploy_report_wait') as prepare:
            fixture.hook('Stop', executionNum=1, terminationReason='SUCCESS', fullyIdle=True)
            prepare.assert_not_called()

    def _codex_handler(self):
        from tatai.web.handlers import codex
        handler = codex.CodexHandlers()
        handler.server = SimpleNamespace(lock=threading.RLock(), sessions={
            'root': {'session_id': 'root', 'status': 'running', 'title': '检查任务'}},
            excluded_sessions=set(), followups={}, rollout_paths={})
        handler.valid_local_tool = Mock(return_value=True)
        handler.send_json = Mock()
        handler.send_error = Mock()
        return codex, handler

    def _codex_stop(self, module, handler, entry, **fields):
        if entry == 'plugin':
            handler.record_plugin_activity({'hook_event_name': 'Stop', 'session_id': 'root', **fields})
        else:
            body = json.dumps({'event': 'Stop', 'session_id': 'root', **fields}).encode()
            handler.headers = {'Content-Type': 'application/json', 'Content-Length': str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.handle_hook()
            handler.send_json.assert_called_once_with(200, {'ok': True})

    def test_codex_stop_prepares_outside_lock_before_completed(self):
        for entry in ('plugin', 'legacy'):
            with self.subTest(entry=entry):
                module, handler = self._codex_handler()

                def prepare(board, sid):
                    self.assertEqual(sid, 'root')
                    self.assertEqual(board.sessions[sid]['status'], 'running')
                    self.assertFalse(board.lock._is_owned())
                    return True

                with patch.object(module.cli_continuations, 'root_for_child', return_value=None), \
                     patch.object(module, 'persist_observed'), patch.object(module, 'wake_worktree_waiters'), \
                     patch.object(module.team_orchestrator, 'is_team_run_active', return_value=False), \
                     patch.object(module.worktree_handlers, 'prepare_post_deploy_report_wait', side_effect=prepare) as prepare_mock:
                    self._codex_stop(module, handler, entry)
                    prepare_mock.assert_called_once_with(handler.server, 'root')
                self.assertEqual(handler.server.sessions['root']['status'], 'completed')

    def test_codex_active_team_stop_preserves_root_status(self):
        for entry in ('plugin', 'legacy'):
            with self.subTest(entry=entry):
                module, handler = self._codex_handler()
                with patch.object(module.cli_continuations, 'root_for_child', return_value=None), \
                     patch.object(module, 'persist_observed'), patch.object(module, 'wake_worktree_waiters'), \
                     patch.object(module.team_orchestrator, 'is_team_run_active', return_value=True), \
                     patch.object(module.worktree_handlers, 'prepare_post_deploy_report_wait') as prepare:
                    self._codex_stop(module, handler, entry)
                    prepare.assert_not_called()
                self.assertEqual(handler.server.sessions['root']['status'], 'running')
                self.assertEqual(handler.server.sessions['root']['worker_status'], 'completed')

    def test_codex_child_and_trae_stop_skip_preparation(self):
        for fields, child in (({'cli_runner': True}, None), ({}, 'root'),
                              ({'provider': 'trae', 'native_session_id': 'root'}, None)):
            with self.subTest(fields=fields, child=child):
                module, handler = self._codex_handler()
                with patch.object(module.cli_continuations, 'root_for_child', return_value=child), \
                     patch.object(module, 'persist_observed'), patch.object(module, 'wake_worktree_waiters'), \
                     patch.object(module.team_orchestrator, 'is_team_run_active', return_value=False), \
                     patch.object(module.worktree_handlers, 'prepare_post_deploy_report_wait') as prepare:
                    self._codex_stop(module, handler, 'plugin', **fields)
                    prepare.assert_not_called()

    def test_codex_prepare_failure_still_completes(self):
        for entry in ('plugin', 'legacy'):
            with self.subTest(entry=entry):
                module, handler = self._codex_handler()
                with patch.object(module.cli_continuations, 'root_for_child', return_value=None), \
                     patch.object(module, 'persist_observed'), patch.object(module, 'wake_worktree_waiters'), \
                     patch.object(module.team_orchestrator, 'is_team_run_active', return_value=False), \
                     patch.object(module.worktree_handlers, 'prepare_post_deploy_report_wait', side_effect=RuntimeError):
                    self._codex_stop(module, handler, entry)
                self.assertEqual(handler.server.sessions['root']['status'], 'completed')


if __name__ == '__main__':
    unittest.main()
