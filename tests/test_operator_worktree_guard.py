"""Worker-local operator exemptions must not weaken other roles or host policies."""
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import cli_restart_resume, dispatch, teams, worktree_guard
from tatai.web.handlers import antigravity, followups, worktree as handlers


class OperatorIdentityTests(unittest.TestCase):
    def test_role_ids(self):
        for rid in ('operator', 'browser', 'computer', 'ui_operator', 'runner',
                    ' operator ', 'operator#codex-app', 'operator#codex:aiden_gw:', 'operator#slot2'):
            with self.subTest(rid=rid):
                self.assertTrue(teams.is_operator_role_id(rid))
                self.assertTrue(teams.is_operator_role({'id': rid}))
        for rid in (None, '', ' ', 1, {}, [], '2-1', '3-1', 'operatorx', 'qa#operator'):
            with self.subTest(rid=rid):
                self.assertFalse(teams.is_operator_role_id(rid))
                self.assertFalse(teams.is_operator_role({'id': rid}))
        self.assertFalse(teams.is_operator_role('operator'))

    def test_origin_matches_native_and_history_prefers_exact_then_latest_without_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / 'teams.sqlite3'
            conn = sqlite3.connect(db)
            for table in ('team_workers', 'team_worker_history'):
                conn.execute(f'CREATE TABLE {table} (root_session_id TEXT, role_id TEXT, worker_session_id TEXT, '
                             'native_session_id TEXT, updated_at REAL)')
            conn.executemany('INSERT INTO team_workers VALUES (?, ?, ?, ?, ?)', [
                ('root', 'operator#codex-app', 'worker', 'native', 1),
                ('other', '2-1', 'other-worker', 'worker', 99),
            ])
            conn.executemany('INSERT INTO team_worker_history VALUES (?, ?, ?, ?, ?)', [
                ('root', 'browser', 'old-worker', 'old-native', 10),
                ('root', 'computer', 'older-worker', 'old-native', 5),
                ('old-root', 'qa', 'worker', 'past-native', 0),
            ])
            conn.commit()
            schema = conn.execute('SELECT sql FROM sqlite_master ORDER BY name').fetchall()
            for sid, root, rid in (('worker', 'root', 'operator#codex-app'),
                                   ('native', 'root', 'operator#codex-app'),
                                   ('old-worker', 'root', 'browser'), ('old-native', 'root', 'browser')):
                with self.subTest(sid=sid):
                    self.assertEqual(teams.resolve_worker_session_origin(sid, data_dir=directory),
                                     {'root_session_id': root, 'role_id': rid})
            self.assertIsNone(teams.resolve_worker_session_origin('missing', data_dir=directory))
            self.assertEqual(conn.execute('SELECT sql FROM sqlite_master ORDER BY name').fetchall(), schema)
            conn.close()
            missing = Path(directory) / 'missing'
            self.assertIsNone(teams.resolve_worker_session_origin('worker', data_dir=missing))
            self.assertFalse(missing.exists())


class OperatorWorktreeTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.data = Path(self.directory)
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        checkout = self.data / 'checkout'
        checkout.mkdir()
        self.record = {'session_id': 'root', 'host': 'codex', 'managed_by_tower': True, 'worktree_path': str(checkout),
                       'repo_root': str(self.data / 'main'), 'branch_name': 'tower/test', 'meta': {}}
        self.store = Mock(data_dir=self.data)
        self.store.get_settings.return_value = {'auto_merge_on_complete': False, 'auto_deploy_after_merge': False}
        self.store.get_worktree.return_value = self.record
        self.store.update_worktree_meta.return_value = None
        self.board = SimpleNamespace(lock=RLock(), sessions={}, followups={}, antigravity_launches={},
                                     worktree_store=self.store, bump_event_seq=Mock())
        self.enterContext(patch.object(handlers, 'worktree_store', return_value=self.store))
        self.origin = self.enterContext(patch.object(teams, 'resolve_worker_session_origin', return_value=None))

    def test_resolution_order_and_no_shared_active_role_guess(self):
        self.board.sessions = {'root': {'team_role_id': '3-1'}, 'worker': {'team_role_id': 'operator'}}
        self.board.active_role_id = 'operator'
        self.assertFalse(handlers.is_operator_worktree_exempt(self.board, 'root', 'worker'))
        self.assertTrue(handlers.is_operator_worktree_exempt(self.board, 'root', native_id='worker'))
        self.assertFalse(handlers.is_operator_worktree_exempt(self.board, 'worker', role_id='2-1'))
        self.assertFalse(handlers.is_operator_worktree_exempt(self.board, 'ordinary'))
        self.board.antigravity_launches['launch'] = {'team_role_spec': {'id': 'browser#slot2'}}
        self.assertTrue(handlers.is_operator_worktree_exempt(self.board, 'root', launch_id='launch'))
        self.board.antigravity_launches['launch']['team_role_id'] = 'qa'
        self.assertFalse(handlers.is_operator_worktree_exempt(self.board, 'worker', launch_id='launch'))
        self.origin.assert_called()

    def test_followups_canonical_native_and_lightweight_board(self):
        native = '271982f5-948c-4797-a32f-1677a4ba5e89'
        import session_hosts
        canonical = session_hosts.canonical('antigravity', native)
        self.board.followups[canonical] = {'team_meta': {'role_id': 'operator#codex-app'}}
        self.assertTrue(handlers.is_operator_worktree_exempt(self.board, 'root', native_id=native))
        self.assertTrue(handlers.is_operator_worktree_exempt(SimpleNamespace(followups={
            'worker': {'team_role_id': 'computer'}}), 'worker'))
        self.assertFalse(handlers.is_operator_worktree_exempt(None, 'ordinary'))
        self.assertTrue(handlers.is_operator_worktree_exempt(None, role_id='runner'))
        self.assertFalse(handlers.is_operator_worktree_exempt(SimpleNamespace(), None, 1, ''))

    def test_persisted_continuation_and_history_fallback_short_circuit(self):
        def origin(sid, data_dir=None):
            return {'role_id': 'operator#codex:aiden_gw:', 'root_session_id': 'root'} if (
                sid == 'continuation' and data_dir == self.data) else None
        self.origin.side_effect = origin
        self.assertTrue(handlers.is_operator_worktree_exempt(self.board, 'continuation', 'root'))
        self.origin.assert_any_call('continuation', data_dir=self.data)
        self.origin.reset_mock()
        self.origin.side_effect = None
        self.origin.return_value = {'role_id': '2-1', 'root_session_id': 'root'}
        self.assertFalse(handlers.is_operator_worktree_exempt(self.board, 'old', 'operator-worker'))
        self.origin.assert_called_once_with('old')

    def test_operator_hosts_skip_all_guard_evaluations_and_accounting(self):
        with patch.object(handlers, 'check_main_readonly_guard') as readonly, \
             patch.object(handlers, 'bound_worktree') as bound, \
             patch.object(worktree_guard, 'evaluate_worktree_deploy_command') as evaluate:
            for host in ('codex', 'claude', 'antigravity'):
                for identity in ('task', 'continuation', 'launch', 'history'):
                    with self.subTest(host=host, identity=identity):
                        self.board.sessions.clear()
                        self.board.antigravity_launches.clear()
                        self.origin.return_value = None
                        options = {}
                        if identity == 'task':
                            self.board.sessions['worker'] = {'provider': host, 'team_role_id': 'operator'}
                        elif identity == 'continuation':
                            self.board.sessions['native'] = {'provider': host, 'team_role_id': 'browser'}
                            options['native_id'] = 'native'
                        elif identity == 'launch':
                            self.board.antigravity_launches['launch'] = {'team_role_id': 'computer'}
                            options['launch_id'] = 'launch'
                        else:
                            self.origin.return_value = {'role_id': 'runner', 'root_session_id': 'root'}
                        self.assertIsNone(handlers.check_worktree_deploy_guard(
                            self.board, 'worker', 'Bash', {'command': 'make macos-install'}, **options))
                        self.assertFalse(handlers.record_main_deploy_activity(
                            self.board, 'worker', 'Bash', {'command': 'make macos-install'}, **options))
            readonly.assert_not_called()
            bound.assert_not_called()
            evaluate.assert_not_called()
            self.store.update_worktree_meta.assert_not_called()

    def test_nonoperators_still_block_real_deploy_command_and_main_readonly(self):
        with patch.object(handlers, 'check_main_readonly_guard', return_value=None), \
             patch.object(handlers, 'bound_worktree', return_value=self.record), \
             patch.object(handlers, '_flush_deferred_auto_merge_arms'), \
             patch.object(handlers, '_auto_merge_metadata_lock', return_value=RLock()), \
             patch.object(handlers, '_auto_deploy_enabled', return_value=False), \
             patch.object(handlers, '_auto_merge_turn_state', return_value='completed'):
            for rid in ('3-1', '2-1', '1-2', 'qa', 'deepseek', None):
                with self.subTest(rid=rid):
                    self.board.sessions['root'] = {'team_role_id': rid}
                    verdict = handlers.check_worktree_deploy_guard(
                        self.board, 'root', 'Bash', {'command': 'make macos-install'})
                    self.assertFalse(verdict['allow'])
                    self.assertIn('deferred_deploy', self.store.update_worktree_meta.call_args.args[1])
        self.board.sessions['root'] = {'team_role_id': '2-1'}
        with patch.object(handlers, 'check_main_readonly_guard', return_value={'allow': False}) as readonly:
            self.assertEqual(handlers.check_worktree_deploy_guard(self.board, 'root', 'Bash', {}), {'allow': False})
            readonly.assert_called_once()

    def test_prompt_exemptions_and_nonoperators_keep_both_notices(self):
        for prompt_fn in (handlers.worktree_deploy_prompt, handlers.antigravity_worktree_prompt):
            for rid in ('operator#codex-app', 'browser', '2-1', '3-1', None):
                with self.subTest(prompt_fn=prompt_fn.__name__, rid=rid):
                    result = prompt_fn('操作电脑', self.record, board=self.board, role_id=rid)
                    if teams.is_operator_role_id(rid):
                        self.assertEqual(result, '操作电脑')
                    else:
                        self.assertIn(worktree_guard.WORKTREE_DEPLOY_NOTICE, result)
                        if prompt_fn is handlers.antigravity_worktree_prompt:
                            self.assertIn(worktree_guard.WORKTREE_CONTEXT_MARKER, result)
            self.board.sessions['worker'] = {'team_role_id': 'operator'}
            self.assertEqual(prompt_fn('操作电脑', self.record, board=self.board, session_id='worker'), '操作电脑')

    def test_antigravity_operator_skips_isolation_evaluation_only(self):
        handler = SimpleNamespace(server=self.board, _antigravity_worktree_released=Mock(return_value=False))
        event = {'hook_event_name': 'PreToolUse', 'session_id': 'worker', 'tool_name': 'run_command',
                 'tool_input': {'command': 'touch /main/file'}, 'worktree_record': self.record}
        with patch.object(antigravity, 'evaluate_antigravity_tool_call', return_value={
                'allow': False, 'reason': 'still blocked'}) as evaluate, \
             patch.object(antigravity, 'check_worktree_deploy_guard', return_value=None) as guard:
            self.board.sessions['worker'] = {'team_role_id': 'operator'}
            self.assertIsNone(antigravity.AntigravityHandlers._worktree_tool_denial(handler, event))
            evaluate.assert_not_called()
            guard.assert_not_called()
            self.board.sessions['worker']['team_role_id'] = '2-1'
            denial = antigravity.AntigravityHandlers._worktree_tool_denial(handler, event)
            self.assertIsNotNone(denial)
            evaluate.assert_called_once()

    def test_dispatch_sidecar_without_checkout_skips_main_readonly(self):
        with patch.object(handlers, 'bound_worktree', return_value=None), \
             patch.object(handlers, 'main_readonly_root', return_value='/main') as readonly, \
             patch.object(dispatch, '_record_system_trigger'), \
             patch.object(dispatch, 'register_followup_intent'), \
             patch.object(dispatch, 'dispatch_app_followup') as launch:
            for rid in ('operator', '2-1'):
                spec = {'team_role_id': rid, 'prompt': '操作电脑', 'request_id': '271982f5-948c-4797-a32f-1677a4ba5e89'}
                dispatch._dispatch_antigravity_sidecar_followup(self.board, 'worker', spec)
                sent = launch.call_args.args[2]['prompt']
                if rid == 'operator':
                    self.assertEqual(sent, '操作电脑')
                    readonly.assert_not_called()
                else:
                    self.assertNotEqual(sent, '操作电脑')
                    readonly.assert_called_once()

    def test_dispatch_sidecar_with_checkout_forwards_operator_role(self):
        with patch.object(handlers, 'bound_worktree', return_value=self.record), \
             patch.object(handlers, 'arm_worktree_auto_merge'), \
             patch.object(dispatch, '_record_system_trigger'), \
             patch.object(dispatch, 'register_followup_intent'), \
             patch.object(dispatch, 'dispatch_app_followup') as launch:
            for rid in ('operator#codex-app', '2-1'):
                spec = {'team_role_id': rid, 'prompt': '操作电脑', 'request_id': '271982f5-948c-4797-a32f-1677a4ba5e89',
                        'team_step_model': 'test-model'}
                dispatch._dispatch_antigravity_sidecar_followup(self.board, 'worker', spec)
                sent = launch.call_args.args[2]['prompt']
                if teams.is_operator_role_id(rid):
                    self.assertNotIn(worktree_guard.WORKTREE_CONTEXT_MARKER, sent)
                    self.assertNotIn(worktree_guard.WORKTREE_DEPLOY_NOTICE, sent)
                else:
                    self.assertIn(worktree_guard.WORKTREE_CONTEXT_MARKER, sent)
                    self.assertIn(worktree_guard.WORKTREE_DEPLOY_NOTICE, sent)

    def test_cli_dispatch_all_hosts_skips_only_worktree_readonly(self):
        with patch.object(handlers, 'bound_worktree', return_value=self.record), \
             patch.object(handlers, 'main_readonly_root', return_value='/main'), \
             patch.object(handlers, 'arm_worktree_auto_merge'), \
             patch.object(dispatch, 'cli_dispatch_prompt', side_effect=lambda b, p, s, text, r, **kw: text), \
             patch.object(dispatch, '_record_system_trigger'), patch.object(dispatch, 'register_followup_intent'), \
             patch.object(dispatch, 'sticky_model_effort', return_value=(None, None)):
            for host in ('codex', 'claude', 'antigravity'):
                with patch.object(dispatch, f'launch_{host}_followup') as launch:
                    for rid, extra in (('operator', {}), ('2-1', {}), ('operator', {'read_only': True}),
                                       ('operator', {'guest_tool_policy': 'readonly'})):
                        with self.subTest(host=host, rid=rid, extra=extra):
                            self.board.sessions['worker'] = {'team_role_id': rid, 'native_session_id': 'native'}
                            spec = {'provider': host, 'request_id': '271982f5-948c-4797-a32f-1677a4ba5e89', 'prompt': '操作电脑', **extra}
                            dispatch._launch_cli_followup_spec(self.board, 'worker', spec)
                            options = launch.call_args.kwargs
                            if rid == 'operator':
                                self.assertEqual(options['prompt'], '操作电脑')
                                self.assertEqual(options['cwd'], self.record['worktree_path'])
                            else:
                                self.assertIn(worktree_guard.WORKTREE_DEPLOY_NOTICE, options['prompt'])
                                self.assertEqual(options['cwd'], '/main')
                            self.assertEqual(options['read_only'], rid != 'operator' or bool(extra))

    def test_codex_restart_skips_injected_notices_keeps_explicit_readonly(self):
        sid = 'worker'
        self.board._cli_restart_checkpoints = {}
        self.board._pending_cli_restart_resumes = {}
        # Use the actual containers, without depending on their attribute names.
        cli_restart_resume._checkpoints(self.board)[sid] = {'request_id': 'parent'}
        cli_restart_resume._pending(self.board)[sid] = {'resume_request_id': 'resume'}
        self.board.followups[sid] = {'client_request_id': 'resume'}
        spec = {'request_id': 'resume', 'prompt': '操作电脑', 'clean_prompt': '操作电脑',
                '_restart_replay': False, '_restart_parent_request_id': 'parent',
                '_restart_recovery_attempts': 1, 'image_paths': []}
        with patch.object(handlers, 'worktree_gc_admission', side_effect=lambda *a: RLock()), \
             patch.object(handlers, 'restore_cleaned_worktree_cwd'), \
             patch.object(handlers, 'bound_worktree', return_value=self.record), \
             patch.object(handlers, 'main_readonly_root', return_value='/main'), \
             patch.object(handlers, 'arm_worktree_auto_merge'), \
             patch.object(dispatch, '_preserve_outbox_suppression', side_effect=lambda *a: RLock()), \
             patch.object(dispatch, 'cli_dispatch_prompt', side_effect=lambda b, p, s, text, r, **kw: text), \
             patch.object(dispatch, 'register_followup_intent'), \
             patch('tatai.hosts.codex.turns.launch_codex_followup') as launch:
            for rid in ('operator', '2-1'):
                self.board.sessions[sid] = {'team_role_id': rid}
                cli_restart_resume._launch_channel_bound_codex_restart(self.board, sid, spec)
                options = launch.call_args.kwargs
                if rid == 'operator':
                    self.assertEqual(options['prompt'], '操作电脑')
                    self.assertFalse(options['read_only'])
                else:
                    self.assertIn(worktree_guard.WORKTREE_DEPLOY_NOTICE, options['prompt'])
                    self.assertTrue(options['read_only'])

    def test_followup_call_sites_forward_worker_identity(self):
        # Both queued delivery and direct App follow-up pass the same worker identity.
        import ast
        tree = ast.parse(Path(followups.__file__).read_text())
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and
                 isinstance(node.func, ast.Name) and node.func.id == 'antigravity_worktree_prompt']
        self.assertEqual(len(calls), 2)
        for call in calls:
            keywords = {kw.arg: kw.value for kw in call.keywords}
            self.assertEqual(ast.unparse(keywords['session_id']), 'session_id')
            self.assertEqual(ast.unparse(keywords['role_id']), "task.get('team_role_id')")


if __name__ == '__main__':
    unittest.main()
