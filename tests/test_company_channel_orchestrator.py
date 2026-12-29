"""Exercise channel admission, worker routing, pause and restart with fake Codex runners."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import team_orchestrator as orchestrator, teams
from app_server_bridge import BridgeError
from app_native_bridge import NativeUnavailable


class CompanyChannelOrchestratorTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'CODEX_HOME': str(home)}))
        (home / 'config.toml').write_text(
            '[model_providers.aiden_gw]\nbase_url = "http://127.0.0.1:24336/v1"\n'
            '[model_providers.custom-company]\nbase_url = "https://ark.example/v3"\n',
            encoding='utf-8',
        )
        (home / 'custom-profile.config.toml').write_text(
            'model_provider = "custom-company"\nmodel = "ark-code-latest"\n', encoding='utf-8',
        )
        catalog = Path(teams.__file__).with_name('default_team_catalog.json')
        self.cfg = next(p for p in json.loads(catalog.read_text(encoding='utf-8'))['presets']
                        if p['id'] == 'tiered-dev-company')
        self.roles = {role['id']: role for role in teams.active_roles(self.cfg)}
        self.board = SimpleNamespace(
            lock=threading.RLock(), sessions={}, followups={}, bump_event_seq=Mock(), update_followup=Mock(),
        )
        self.enterContext(patch.object(orchestrator, '_is_codex_cli_available', return_value=True))
        self.enterContext(patch.object(orchestrator.app_server_bridge, 'resolve_aiden_model_availability', return_value={'available': True}))
        self.gateway = self.enterContext(patch.object(
            orchestrator.app_server_bridge, 'resolve_aiden_gemini_route', return_value={'available': True},
        ))
        orchestrator.app_server_bridge.clear_aiden_model_cooldowns()
        orchestrator._company_channel_success_at.clear()
        self.addCleanup(orchestrator.app_server_bridge.clear_aiden_model_cooldowns)
        self.addCleanup(orchestrator._company_channel_success_at.clear)
        self.fallback = self.enterContext(patch.object(orchestrator, '_fallback_aiden_gemini_role'))
        self.quota_fallback = self.enterContext(patch.object(orchestrator, '_quota_fallback_role'))
        self.readonly_fallback = self.enterContext(patch.object(orchestrator, '_build_readonly_codex_failover_role'))
        self.addCleanup(self.fallback.assert_not_called)
        self.addCleanup(self.quota_fallback.assert_not_called)
        self.addCleanup(self.readonly_fallback.assert_not_called)

    def execute(self, role, **kwargs):
        return orchestrator._execute_role_step(self.board, 'root', self.cfg, role, '验证', **kwargs)

    def test_single_aiden_timeout_clean_retry_once_without_cooldown(self):
        from app_server_bridge import BridgeTimeoutError
        role = dict(self.roles['2-1'], fallback_channels=[])
        for fail_twice in (False, True):
            errors = [BridgeTimeoutError('未返回消息'), BridgeTimeoutError('未返回消息') if fail_twice else 'ok']
            with self.subTest(fail_twice=fail_twice), \
                 patch.object(orchestrator, '_execute_role_step_once', side_effect=errors) as run, \
                 patch.object(orchestrator, '_classify_company_fallback_progress', return_value={'state': 'clean_retry'}), \
                 patch.object(orchestrator.app_server_bridge, '_fetch_aiden_model_quota_row', return_value=('', None)), \
                 patch.object(orchestrator.app_server_bridge, 'mark_aiden_model_exhausted',
                              wraps=orchestrator.app_server_bridge.mark_aiden_model_exhausted) as mark, \
                 patch.object(teams, 'append_ledger_entry') as ledger:
                if fail_twice:
                    with self.assertRaises(orchestrator._HarnessUnavailablePause):
                        self.execute(role, resume_attach={'session_id': 'old'}, force_rotate_reason='old')
                else:
                    self.assertEqual(self.execute(role, resume_attach={'session_id': 'old'}, force_rotate_reason='old'), 'ok')
                self.assertEqual(run.call_count, 2)
                self.assertIsNone(run.call_args.kwargs['resume_attach'])
                self.assertIsNone(run.call_args.kwargs['force_rotate_reason'])
                self.assertEqual(sum(c.kwargs.get('meta', {}).get('kind') == 'aiden_timeout_clean_retry'
                                     for c in ledger.call_args_list), 1)
                if fail_twice:
                    self.assertTrue(mark.call_args.kwargs['is_timeout'])
                self.assertFalse(orchestrator.app_server_bridge.get_aiden_model_cooldown_info('gpt-6.1-sol'))

    def test_single_aiden_timeout_never_retries_with_side_effects(self):
        from app_server_bridge import BridgeTimeoutError
        role = dict(self.roles['3-1'], fallback_channels=[])
        for state in ('ambiguous_external_write', 'verified_resume'):
            with self.subTest(state=state), \
                 patch.object(orchestrator, '_execute_role_step_once', side_effect=BridgeTimeoutError('未返回消息')) as run, \
                 patch.object(orchestrator, '_classify_company_fallback_progress', return_value={'state': state}), \
                 patch.object(teams, 'append_ledger_entry') as ledger:
                with self.assertRaises(orchestrator._HarnessUnavailablePause):
                    self.execute(role)
                self.assertEqual(run.call_count, 1)
                self.assertFalse(any(c.kwargs.get('meta', {}).get('kind') == 'aiden_timeout_clean_retry'
                                     for c in ledger.call_args_list))

    def test_local_gate_error_classification_reaches_gate_card(self):
        from tatai import paths
        from tatai.web.handlers import worktree

        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(paths, 'DATA_DIR', data):
            teams._invalidate_cache()
            self.addCleanup(teams._invalidate_cache)
            teams.enable_team_session('gate-root', self.cfg)
            target = dict(host='codex', model='test', effort='low')
            local_error = orchestrator.final_gate._review_error('输入超限', channel_error=False)
            with (patch.object(worktree, 'bound_worktree', return_value=None),
                  patch.object(orchestrator.final_gate, 'resolve_gate_target', return_value=target),
                  patch.object(orchestrator.final_gate, 'evaluate', return_value=local_error),
                  patch.object(orchestrator, '_snapshot_workspace_files', return_value={})):
                audit = orchestrator._audit_closing_reply(
                    self.board, 'gate-root', self.cfg, self.roles['3-1'],
                    {'clean_reply': '已修复并验证', 'reply_meta': {}},
                    teams.normalize_final_gate(self.cfg.get('final_gate')), '',
                    user_goal='修复并验证', turn_user_text='修复并验证', turn_start_seq=0,
                    initial_workspace={}, round_number=1, stop_event=None)
            self.assertEqual(audit['gate_verdict'], 'ERROR')
            self.assertIs(audit['channel_error'], False)
            gate = next(entry for entry in teams.list_ledger_entries('gate-root') if entry['entry_kind'] == 'gate')
            self.assertEqual(gate['text'], '自动复核暂不可用')
            self.assertIs(gate['meta']['channel_error'], False)

    def test_closing_gate_local_error_commits_but_channel_error_pauses(self):
        for classification in (False, True, None):
            audit = {'gate_verdict': 'ERROR', 'summary': '自动复核暂未取得裁决。', 'error': '复核错误'}
            if classification is not None:
                audit['channel_error'] = classification
            reply = {'seq': None, 'clean_reply': '已修复并验证', 'raw_reply': '已修复并验证',
                     'reply_meta': {'permission_mode': 'read_only'}, 'delegations': [], 'changed_files': [], 'verdict_reason': ''}
            with (self.subTest(channel_error=classification),
                  patch.object(teams, 'get_team_session', return_value={'state': {}}),
                  patch.object(teams, 'update_team_state'),
                  patch.object(teams, 'list_ledger_entries', return_value=[]),
                  patch.object(teams, 'list_acceptance_items', return_value=[]),
                  patch.object(teams, 'latest_turn_spec', return_value=''),
                  patch.object(teams, 'append_ledger_entry', return_value=1),
                  patch.object(orchestrator, '_save_inflight_checkpoint'),
                  patch.object(orchestrator, '_snapshot_workspace_files', return_value={}),
                  patch.object(orchestrator, '_execute_role_step', return_value=reply),
                  patch.object(orchestrator, '_maybe_schedule_async_code_review', return_value=None),
                  patch.object(orchestrator, '_audit_closing_reply', return_value=audit) as review,
                  patch.object(orchestrator, '_commit_role_reply') as commit,
                  patch.object(orchestrator, '_record_harness_pause_checkpoint', return_value='paused_checkpoint') as pause):
                result = orchestrator._run_dynamic_flow(self.board, 'root', self.cfg, self.roles['3-1'],
                                                       '修复并验证', user_goal='修复并验证')
            review.assert_called_once()
            if classification is False:
                self.assertEqual(result, 'completed')
                pause.assert_not_called()
                self.assertEqual(commit.call_args.kwargs['gate_meta'], audit)
            else:
                self.assertEqual(result, 'paused_checkpoint')
                commit.assert_not_called()
                self.assertEqual(pause.call_args.args[2].pause_kind, 'company_channel')

    def test_manual_company_role_keeps_max_and_never_gets_personal_app_exemption(self):
        role = self.roles['deepseek']
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                self.assertEqual(orchestrator._normalize_codex_model_effort(
                    self.board, role['model'], role['effort'], role=role if explicit else None),
                    (role['model'], 'max'))
        with patch.object(orchestrator, '_execute_role_attempt') as attempt:
            self.execute(dict(role, harness='app'), harness_override='app')
            executed = attempt.call_args.args[3]
            self.assertEqual((executed['host'], executed['harness'], executed['model'], executed['model_provider'],
                              executed['effort']), ('codex', 'cli', role['model'], 'aiden_gw', 'max'))
            self.assertEqual(attempt.call_args.kwargs['harness_override'], 'cli')
            self.assertTrue(executed['manual_only'])
            self.assertNotIn('fallback_channels', executed)

    def test_role_channels_pass_to_execution_and_operator_forces_cli(self):
        expected_models = {
            '3-1': 'aiden_gw/gemini-4-neon',
            '2-2': 'aiden_gw/gemini-4-neon',
            '2-1': 'aiden_gw/gpt-6.1-sol',
            '1-2': 'aiden_gw/gpt-6.1-sol',
            'qa': 'aiden_gw/gpt-6.1-sol',
            'operator': 'gpt-6.1-terra',
        }
        for role_id, expected_model in expected_models.items():
            with (self.subTest(role=role_id), patch.object(orchestrator, '_execute_role_attempt') as attempt,
                  patch.object(orchestrator, '_company_personal_app_preflight', return_value=(
                      {'model_provider': 'codex_app', 'codex_profile': '', 'wire_model': expected_model}, '', None))):
                self.execute(dict(self.roles[role_id], harness='app'), harness_override='app')
                role = attempt.call_args.args[3]
                self.assertEqual((role['host'], role['harness']), ('codex', 'app' if role_id == 'operator' else 'cli'))
                self.assertEqual(attempt.call_args.kwargs['harness_override'], role['harness'])
                self.assertEqual(role['model_provider'], '' if role_id == 'operator' else 'aiden_gw')
                self.assertEqual(role['model'], expected_model)

    def test_worker_bridge_uses_profile_for_creation_and_followup(self):
        worker_sid = 'test-worker'
        ark_fallback_role = orchestrator._company_role_candidates(self.cfg, self.roles['2-1'])[1]
        cases = [
            ('3-1', dict(self.roles['3-1'], harness='app'), 'aiden_gw', None),
            ('deepseek', dict(self.roles['deepseek'], harness='app'), 'aiden_gw', None),
            ('2-2', dict(self.roles['2-2'], harness='app'), 'aiden_gw', None),
            ('2-1', dict(self.roles['2-1'], harness='app'), 'aiden_gw', None),
            ('operator-cli-fallback', orchestrator._company_role_candidates(self.cfg, self.roles['operator'])[1], 'aiden_gw', None),
            ('2-1-aiu-fallback', dict(ark_fallback_role, harness='app'), 'aiden_gw', None),
        ]
        for label, role, expect_provider, expect_ark in cases:
            with (
                self.subTest(role=label),
                patch.object(orchestrator, 'check_native_harness_ready') as desktop,
                patch.object(orchestrator, 'AppServerBridge') as bridge,
                patch.object(orchestrator.app_server_bridge, 'wait_for_bridge_thread_ready', return_value=True),
                patch.object(orchestrator, 'launch_codex_followup') as followup,
                patch.object(orchestrator, 'board_permissions'),
                patch.object(orchestrator, 'board_approvals'),
                patch.object(orchestrator, 'read_raw_host_transcript', return_value={}),
                patch.object(orchestrator, 'register_followup_intent'),
                patch.object(orchestrator, 'cli_dispatch_prompt', return_value='验证'),
                patch.object(orchestrator.teams, 'bind_worker_session'),
            ):
                bridge.return_value.task_id = worker_sid
                bridge.return_value.start_error = None
                for existing in (None, {'worker_session_id': worker_sid}):
                    sid, _, harness = orchestrator._launch_or_resume_codex_worker(
                        self.board, 'root', role, '', '验证', '验证', [], existing,
                        team_cfg=self.cfg, harness_override='app',
                    )
                    self.assertEqual((sid, harness), (worker_sid, 'cli'))
                desktop.assert_not_called()
                for launch in (bridge, followup):
                    opts = launch.call_args.kwargs
                    if expect_provider:
                        self.assertEqual(opts['model_provider'], expect_provider)
                        if label == 'deepseek':
                            self.assertEqual(opts['model'], 'aiden_gw/ark-deepseek-v4.1-flash-1214')
                            self.assertEqual(opts['effort'], 'max')
                    else:
                        self.assertEqual((opts['codex_profile'], opts['model']), expect_ark)

    def test_aiden_preflight_pauses_without_launching(self):
        for reason in ('cooldown', 'aiden_gw_unavailable', 'model_missing', 'low_quota'):
            with self.subTest(reason=reason), patch.object(orchestrator, '_execute_role_attempt') as attempt:
                self.gateway.return_value = {'available': False, 'reason': reason}
                with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught:
                    self.execute(self.roles['3-1'])
                self.assertEqual(caught.exception.pause_kind, 'company_channel')
                self.assertFalse(caught.exception.can_fallback_cli)
                attempt.assert_not_called()

    def test_execution_failure_never_retries_on_personal_channel(self):
        ark_only = dict(orchestrator._company_role_candidates(self.cfg, self.roles['2-1'])[1])
        ark_only.pop('fallback_channels', None)
        for role, error in (
            (self.roles['3-1'], RuntimeError('HTTP 429 quota expired')),
            (self.roles['2-2'], RuntimeError('HTTP 429 quota expired')),
            (ark_only, RuntimeError('HTTP 429 rate limit')),
            (ark_only, RuntimeError('Codex failed')),
            (ark_only, RuntimeError('misalignment_policy_violation')),
            (ark_only, orchestrator._ReadonlyCodexFailover(ark_only, 'readonly transport unavailable')),
        ):
            with self.subTest(role=role['id'], error=error), patch.object(
                orchestrator, '_execute_role_attempt', side_effect=error,
            ) as attempt:
                orchestrator.app_server_bridge.clear_aiden_model_cooldowns()
                with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught:
                    self.execute(role)
                self.assertFalse(caught.exception.can_fallback_cli)
                attempt.assert_called_once()

    def test_invalid_profile_and_personal_channels_never_reach_worker(self):
        for role in (
            dict(self.roles['2-1'], host='antigravity'),
            dict(self.roles['2-1'], codex_profile='missing'),
            dict(self.roles['2-1'], model_provider='openai'),
            dict(self.roles['3-1'], model='aiden_gw/team-gpt-6.1'),
            dict(self.roles['2-1'], model_provider='', codex_profile='', model='gemini-4-neon'),
        ):
            with self.subTest(role=role), patch.object(orchestrator, '_execute_role_attempt') as attempt:
                with self.assertRaises(orchestrator._HarnessUnavailablePause):
                    self.execute(role)
                attempt.assert_not_called()

    def test_company_pause_exposes_only_redacted_execution_error(self):
        error = RuntimeError(
            '代理连接提前关闭 Bearer fake-short-credential api_key="fake-key" '
            'eyJfakeLongToken123456789012345678901'
        )
        with (
            patch.object(orchestrator, '_execute_role_attempt', side_effect=error),
            self.assertLogs(orchestrator._LOG, level='WARNING') as logs,
            self.assertRaises(orchestrator._HarnessUnavailablePause) as caught,
        ):
            self.execute(self.roles['2-1'])
        for text in (caught.exception.reason, ' '.join(logs.output)):
            self.assertIn('代理连接提前关闭', text)
            self.assertNotIn('fake-short-credential', text)
            self.assertNotIn('fake-key', text)
            self.assertNotIn('eyJfakeLongToken', text)
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertFalse(caught.exception.can_fallback_cli)

    def test_company_pause_checkpoint_waits_for_company_channel(self):
        self.gateway.return_value = {'available': False, 'reason': 'low_quota'}
        with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught:
            self.execute(self.roles['3-1'])
        with (
            patch.object(teams, 'update_team_state') as save,
            patch.object(teams, 'list_ledger_entries', return_value=[]),
            patch.object(teams, 'append_ledger_entry') as ledger,
        ):
            outcome = orchestrator._record_harness_pause_checkpoint(
                self.board, 'root', caught.exception, dynamic_resume_role_id='3-1', allow_cli_fallback=True,
            )
        cp = save.call_args.kwargs['checkpoint']
        self.assertEqual(outcome, 'paused_checkpoint')
        self.assertEqual(cp['kind'], 'company_channel')
        self.assertFalse(cp['can_fallback_cli'])
        self.assertFalse(cp['allow_cli_fallback'])
        self.assertNotIn('桌面', ledger.call_args.args[2])
        self.assertEqual(orchestrator._required_native_hosts_for_checkpoint(self.cfg, cp), [])
        self.assertTrue(orchestrator._is_auto_resumable({'status': outcome, 'checkpoint': cp}, time.time()))
        with (
            patch.object(teams, 'get_team_session', return_value={'config': self.cfg}),
            patch.object(orchestrator, 'check_native_harness_ready') as desktop,
            patch.object(orchestrator, 'start_team_turn') as start,
        ):
            self.assertEqual(orchestrator._poll_native_resume(self.board, {'root': cp}, set()), set())
            start.assert_not_called()
            self.gateway.return_value = {'available': True}
            ready = orchestrator._poll_native_resume(self.board, {'root': cp}, set())
            self.assertTrue(ready)
            orchestrator._poll_native_resume(self.board, {'root': cp}, ready)
            self.assertIsNone(start.call_args.kwargs['harness_override'])
            desktop.assert_not_called()

    def test_company_research_and_worker_bucket_isolation(self):
        role = self.roles['2-2']
        cfg = dict(self.cfg, research_route={'mode': 'custom', 'host': 'antigravity', 'model': 'gemini-4-neon'})
        routed = orchestrator._apply_level_and_mode_routing(role, action_mode='research', team_cfg=cfg)
        routed = orchestrator._apply_aiden_61_dynamic_route(routed, action='research', team_cfg=cfg)
        self.assertEqual(
            (routed['host'], routed['harness'], routed['model_provider'], routed['model']),
            ('codex', 'cli', 'aiden_gw', 'aiden_gw/gemini-4-neon'),
        )
        catalog = Mock()
        self.assertEqual(orchestrator._normalize_codex_model_effort(catalog, '', 'high', role=role), ('', 'high'))
        self.assertEqual(orchestrator._normalize_codex_model_effort(catalog, 'custom/name', 'high', role=role),
                         ('custom/name', 'high'))
        catalog.available_models.assert_not_called()
        variants = [
            role,
            dict(role, model_provider='', codex_profile='custom-profile'),
            dict(role, model_provider='', codex_profile='another'),
        ]
        buckets = {orchestrator._resolve_codex_bucket_binding(
            '2-2', variant, '', {}, is_coordinator=True, is_workflow_actor=False,
        ) for variant in variants}
        self.assertEqual(len(buckets), len(variants))
        self.assertNotIn('2-2', buckets)
        # Primary Aiden and fallback Ark of the same role must map to distinct worker buckets
        cands = orchestrator._company_role_candidates(self.cfg, self.roles['2-1'])
        self.assertEqual(len(cands), 2)
        b_aiden = orchestrator._resolve_codex_bucket_binding(
            '2-1', cands[0], cands[0]['model'], {}, is_coordinator=False, is_workflow_actor=False,
        )
        b_ark = orchestrator._resolve_codex_bucket_binding(
            '2-1', cands[1], cands[1]['model'], {}, is_coordinator=False, is_workflow_actor=False,
        )
        # Models on the same provider reuse the bucket; model binding rotates the worker.
        self.assertEqual(b_aiden, b_ark)
        self.assertNotEqual(cands[0]['model'], cands[1]['model'])
        self.assertFalse(orchestrator._try_attach_inflight_worker(
            self.board, 'root', role, {'worker_sid': 'old', 'host': 'codex', 'harness': 'app', 'app_model': ''}, None,
        )[-1])

    def test_ordinary_team_keeps_private_neon_routing(self):
        cfg = teams.tiered_dev_preset()
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        with (
            patch.object(orchestrator, '_execute_role_attempt') as attempt,
        ):
            orchestrator._execute_role_step(self.board, 'root', cfg, role, '验证')
        self.assertEqual(role['host'], 'antigravity')
        self.assertEqual(attempt.call_args.args[3], role)

    def test_company_channel_413_rotates_once_on_same_channel_without_personal_fallback(self):
        role = dict(self.roles['qa'])
        expected = {'reply': '恢复成功', 'worker_sid': 'fresh-qa'}
        with (
            patch.object(
                orchestrator, '_execute_role_attempt',
                side_effect=[RuntimeError('unexpected status 413 Payload Too Large: Entry too big'), expected],
            ) as attempt,
            patch.object(teams, 'append_ledger_entry') as ledger,
        ):
            result = self.execute(role)
        self.assertEqual(result, expected)
        self.assertEqual(attempt.call_count, 2)
        first_call, second_call = attempt.call_args_list
        self.assertIsNone(first_call.kwargs.get('force_rotate_reason'))
        self.assertEqual(second_call.kwargs.get('force_rotate_reason'), 'payload_overflow_reset')
        self.assertIsNone(second_call.kwargs.get('resume_attach'))
        self.assertEqual(second_call.kwargs.get('harness_override'), 'cli')
        self.assertFalse(second_call.kwargs.get('allow_cli_fallback'))
        retry_role = second_call.args[3]
        self.assertEqual(retry_role['host'], 'codex')
        self.assertEqual(retry_role['harness'], 'cli')
        self.assertEqual(retry_role['codex_profile'], '')
        self.assertEqual(retry_role['model_provider'], 'aiden_gw')
        self.assertEqual(retry_role['model'], 'aiden_gw/gpt-6.1-sol')
        ledger.assert_called_once()
        self.assertEqual(ledger.call_args.kwargs['meta']['kind'], 'payload_overflow_fresh_retry')

    def test_company_channel_persistent_413_pauses_manual_with_overflow_copy(self):
        role = dict(self.roles['qa'])
        err = RuntimeError('unexpected status 413 Payload Too Large: Entry too big')
        with (
            patch.object(orchestrator, '_execute_role_attempt', side_effect=[err, err]) as attempt,
            patch.object(teams, 'append_ledger_entry'),
            self.assertRaises(orchestrator._HarnessUnavailablePause) as caught,
        ):
            self.execute(role)
        self.assertEqual(attempt.call_count, 2)
        pause = caught.exception
        self.assertEqual(pause.pause_kind, 'company_channel')
        self.assertEqual(pause.recovery_mode, 'manual')
        self.assertFalse(pause.can_fallback_cli)
        self.assertEqual(pause.pause_title, '请求体或上下文超限 · 已暂停')
        self.assertEqual(pause.resume_hint, '请精简本步输入或减少单次大图后，点击「重试继续」或发送新指令。')
        self.assertIn('请求体或上下文超过公司网关上限', pause.reason)
        with (
            patch.object(teams, 'update_team_state') as save,
            patch.object(teams, 'list_ledger_entries', return_value=[]),
            patch.object(teams, 'append_ledger_entry') as ledger,
        ):
            outcome = orchestrator._record_harness_pause_checkpoint(
                self.board, 'root', pause, dynamic_resume_role_id='qa',
            )
        cp = save.call_args.kwargs['checkpoint']
        self.assertEqual(outcome, 'paused_checkpoint')
        self.assertEqual(cp['company_recovery_mode'], 'manual')
        self.assertEqual(cp['pause_title'], '请求体或上下文超限 · 已暂停')
        self.assertEqual(cp['resume_hint'], '请精简本步输入或减少单次大图后，点击「重试继续」或发送新指令。')
        self.assertEqual(ledger.call_args.kwargs['meta']['pause_title'], '请求体或上下文超限 · 已暂停')
        self.assertFalse(orchestrator._is_auto_resumable({'status': outcome, 'checkpoint': cp}, time.time()))

        # Already-fresh worker overflow does not blindly rotate a second time
        fresh_err = RuntimeError('unexpected status 413 Payload Too Large: Entry too big')
        setattr(fresh_err, '_fresh_worker_attempt', True)
        with (
            patch.object(orchestrator, '_execute_role_attempt', side_effect=fresh_err) as fresh_attempt,
            self.assertRaises(orchestrator._HarnessUnavailablePause) as fresh_caught,
        ):
            self.execute(role)
        fresh_attempt.assert_called_once()
        self.assertEqual(fresh_caught.exception.recovery_mode, 'manual')
        self.assertEqual(fresh_caught.exception.pause_title, '请求体或上下文超限 · 已暂停')

    def test_company_channel_safety_policy_pause_has_title_and_single_attempt(self):
        role = dict(self.roles['2-1'])
        with (
            patch.object(
                orchestrator, '_execute_role_attempt',
                side_effect=RuntimeError('misalignment_policy_violation'),
            ) as attempt,
            self.assertRaises(orchestrator._HarnessUnavailablePause) as caught,
        ):
            self.execute(role)
        attempt.assert_called_once()
        pause = caught.exception
        self.assertEqual(pause.recovery_mode, 'manual')
        self.assertEqual(pause.pause_title, '安全策略拦截 · 已暂停')
        self.assertEqual(pause.resume_hint, '请核对任务内容后，点击「重试继续」或发送新指令。')
        with (
            patch.object(teams, 'update_team_state') as save,
            patch.object(teams, 'list_ledger_entries', return_value=[]),
            patch.object(teams, 'append_ledger_entry') as ledger,
        ):
            orchestrator._record_harness_pause_checkpoint(self.board, 'root', pause, dynamic_resume_role_id='2-1')
        cp = save.call_args.kwargs['checkpoint']
        self.assertEqual(cp['pause_title'], '安全策略拦截 · 已暂停')
        self.assertEqual(cp['resume_hint'], '请核对任务内容后，点击「重试继续」或发送新指令。')
        self.assertEqual(ledger.call_args.kwargs['meta']['pause_title'], '安全策略拦截 · 已暂停')

    def test_precheck_rotates_existing_worker_on_last_error_followup_or_rollout_413(self):
        role = dict(self.roles['qa'], harness='cli', model_provider='custom-company')
        old_wsid = 'qa-worker-bloated'
        existing_worker = {
            'worker_session_id': old_wsid,
            'native_session_id': old_wsid,
            'provider': 'codex',
            'cursor_seq': 42,
            'app_model': '',
        }
        # First verify _read_codex_rollout_last_error parses real Codex error+turn_aborted rollout tail
        rollout_file = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'rollout.jsonl'
        rollout_file.write_text(
            json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started'}}) + '\n'
            + json.dumps({
                'type': 'event_msg',
                'payload': {
                    'type': 'error',
                    'message': 'unexpected status 413 Payload Too Large: Entry too big',
                    'codexErrorInfo': {'httpConnectionFailed': {'httpStatusCode': 413}},
                },
            }) + '\n'
            + json.dumps({'type': 'event_msg', 'payload': {'type': 'turn_aborted', 'reason': 'interrupted'}}) + '\n',
            encoding='utf-8',
        )
        with patch('tatai.hosts.codex.transcript._find_codex_rollout', return_value=str(rollout_file)):
            parsed = orchestrator._read_codex_rollout_last_error(self.board, old_wsid)
        self.assertTrue(orchestrator.app_server_bridge.is_payload_or_context_overflow_error(parsed), parsed)

        for case in ('session_last_error', 'followup_error', 'rollout_tail'):
            with self.subTest(case=case):
                self.board.sessions.clear()
                self.board.followups.clear()
                if case == 'session_last_error':
                    self.board.sessions[old_wsid] = {
                        'status': 'failed',
                        'last_error': 'Codex 执行失败：unexpected status 413 Payload Too Large: Entry too big',
                    }
                elif case == 'followup_error':
                    self.board.sessions[old_wsid] = {'status': 'failed', 'last_error': ''}
                    self.board.followups[old_wsid] = {'error': 'context_length_exceeded'}
                else:
                    # Simulate post-restart where worker is not yet loaded in board.sessions
                    pass
                captured_cursor = []

                def fake_build_prompt(*args, **kwargs):
                    captured_cursor.append(kwargs.get('cursor_seq'))
                    return 'prompt', 0

                def fake_worker_executor(r, full_prompt, instr):
                    return 'ok reply', 'qa-worker-fresh'

                binding_key = orchestrator._resolve_codex_bucket_binding(
                    'qa', role, '', {}, is_coordinator=False, is_workflow_actor=False,
                )
                with (
                    patch.object(teams, 'get_team_session', return_value={
                        'config': self.cfg,
                        'state': {'status': 'running', 'last_user_prompt': '验证', 'turn_read_only': True},
                        'workers': {binding_key: dict(existing_worker)},
                    }),
                    patch.object(teams, 'build_worker_prompt_with_delta', side_effect=fake_build_prompt),
                    patch.object(teams, 'bind_worker_session'),
                    patch.object(teams, 'update_team_state'),
                    patch.object(teams, 'append_ledger_entry', return_value=1),
                    patch.object(teams, 'advance_worker_cursor'),
                    patch.object(teams, 'latest_turn_spec', return_value=''),
                    patch.object(orchestrator, '_wait_workspace_accessible'),
                    patch.object(orchestrator, '_record_worker_hook_diagnostics'),
                    patch.object(orchestrator, '_retire_replaced_codex_worker'),
                    patch('tatai.web.handlers.worktree.bound_worktree', return_value=None),
                    patch('tatai.hosts.codex.transcript._find_codex_rollout', return_value=str(rollout_file)),
                ):
                    result = orchestrator._execute_role_attempt(
                        self.board,
                        'root',
                        self.cfg,
                        role,
                        '验证',
                        worker_executor=fake_worker_executor,
                        harness_override='cli',
                        allow_cli_fallback=False,
                    )
                self.assertEqual(captured_cursor, [0])
                self.assertTrue(result['reply_meta'].get('session_rotated'))
                self.assertEqual(result['reply_meta'].get('rotation_reason'), 'payload_overflow_reset')

    def test_ordinary_team_413_rotates_once_without_quota_fallback(self):
        cfg = teams.tiered_dev_preset()
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '2-1')
        expected = {'reply': '普通编队恢复成功', 'worker_sid': 'fresh-2-1'}
        with (
            patch.object(
                orchestrator, '_execute_role_attempt',
                side_effect=[RuntimeError('unexpected status 413 Payload Too Large: Entry too big'), expected],
            ) as attempt,
            patch.object(teams, 'append_ledger_entry') as ledger,
        ):
            result = orchestrator._execute_role_step(self.board, 'root', cfg, role, '验证')
        self.assertEqual(result, expected)
        self.assertEqual(attempt.call_count, 2)
        self.assertEqual(attempt.call_args_list[1].kwargs.get('force_rotate_reason'), 'payload_overflow_reset')
        self.assertIsNone(attempt.call_args_list[1].kwargs.get('resume_attach'))
        ledger.assert_called_once()
        self.assertEqual(ledger.call_args.kwargs['meta']['kind'], 'payload_overflow_fresh_retry')

        # Persistent 413 on ordinary team raises clear RuntimeError without quota fallback
        err = RuntimeError('unexpected status 413 Payload Too Large: Entry too big')
        with (
            patch.object(orchestrator, '_execute_role_attempt', side_effect=[err, err]) as attempt2,
            patch.object(teams, 'append_ledger_entry'),
            self.assertRaisesRegex(RuntimeError, '请求体或上下文超限'),
        ):
            orchestrator._execute_role_step(self.board, 'root', cfg, role, '验证')
        self.assertEqual(attempt2.call_count, 2)

    def test_cooldown_skips_directly_to_ark_without_affecting_other_aiden_models(self):
        reset_ts = time.time() + 3600
        orchestrator.app_server_bridge.mark_aiden_model_cooldown(
            'gpt-6.1-sol', reason='24h quota exhausted', until=reset_ts,
        )
        expected_ark = {'reply': 'ark ok', 'worker_sid': 'w-ark'}
        expected_terra = {'reply': 'terra ok', 'worker_sid': 'w-terra'}
        with (
            patch.object(orchestrator.app_server_bridge, 'aiden_model_quota_reset_at') as quota_net,
            patch.object(orchestrator, '_execute_role_attempt', return_value=expected_ark) as attempt_21,
            patch.object(teams, 'append_ledger_entry') as ledger,
        ):
            res_21 = self.execute(self.roles['2-1'])
        self.assertEqual(res_21, expected_ark)
        quota_net.assert_not_called()
        attempt_21.assert_called_once()
        used_role = attempt_21.call_args.args[3]
        self.assertEqual(used_role['codex_profile'], '')
        self.assertEqual(used_role['model_provider'], 'aiden_gw')
        self.assertEqual(used_role['model'], 'aiden_gw/aiu-gpt-6.1-sol')
        ledger.assert_called_once()
        meta = ledger.call_args.kwargs['meta']
        self.assertEqual(meta['kind'], 'company_channel_fallback')
        self.assertEqual(meta['handoff_state'], 'preflight_cooldown')
        self.assertEqual(meta['from_model'], 'gpt-6.1-sol')
        self.assertEqual(meta['to_model'], 'aiu-gpt-6.1-sol')
        self.assertEqual(meta['to_profile'], '')
        self.assertAlmostEqual(meta['reset_at'], reset_ts, delta=1.0)

        # Cooling down gpt-6.1-sol must NOT affect gpt-6.1-terra (@operator)
        with patch.object(orchestrator, '_execute_role_attempt', return_value=expected_terra) as attempt_op:
            res_op = self.execute(self.roles['operator'])
        self.assertEqual(res_op, expected_terra)
        attempt_op.assert_called_once()
        op_role = attempt_op.call_args.args[3]
        self.assertEqual(op_role['model_provider'], 'aiden_gw')
        self.assertEqual(op_role['model'], 'aiden_gw/gpt-6.1-terra')

    def test_midstep_state_a_clean_fallback_to_ark_records_reset_at_ledger(self):
        err = RuntimeError('HTTP 429 quota exceeded')
        setattr(err, '_failed_worker_sid', 'w-aiden-clean')
        setattr(err, '_failed_baseline_count', 0)
        reset_ts = time.time() + 7200
        expected = {'reply': 'ark ok', 'worker_sid': 'w-ark-1'}
        with (
            patch.object(orchestrator.app_server_bridge, 'aiden_model_quota_reset_at', return_value=reset_ts),
            patch.object(orchestrator, 'read_raw_host_transcript', return_value={'messages': [
                {'role': 'user', 'content': '验证'},
                {'role': 'assistant', 'content': ''},
            ]}),
            patch.object(orchestrator, '_execute_role_attempt', side_effect=[err, expected]) as attempt,
            patch.object(teams, 'append_ledger_entry') as ledger,
        ):
            res = self.execute(self.roles['2-1'])
        self.assertEqual(res, expected)
        self.assertEqual(attempt.call_count, 2)
        first_role = attempt.call_args_list[0].args[3]
        second_role = attempt.call_args_list[1].args[3]
        second_instr = attempt.call_args_list[1].args[4]
        self.assertEqual(first_role['model_provider'], 'aiden_gw')
        self.assertEqual(second_role['model_provider'], 'aiden_gw')
        self.assertEqual(second_role['codex_profile'], '')
        self.assertEqual(second_role['model'], 'aiden_gw/aiu-gpt-6.1-sol')
        self.assertIsNone(attempt.call_args_list[1].kwargs.get('resume_attach'))
        self.assertEqual(second_instr, '验证')
        self.assertTrue(orchestrator.app_server_bridge.is_aiden_model_in_cooldown('gpt-6.1-sol'))
        ledger.assert_called_once()
        meta = ledger.call_args.kwargs['meta']
        self.assertEqual(meta['kind'], 'company_channel_fallback')
        self.assertEqual(meta['handoff_state'], 'clean')
        self.assertEqual(meta['from_model'], 'gpt-6.1-sol')
        self.assertEqual(meta['to_model'], 'aiu-gpt-6.1-sol')
        self.assertEqual(meta['to_profile'], '')
        self.assertAlmostEqual(meta['reset_at'], reset_ts, delta=1.0)
        self.assertIn('自动回切', ledger.call_args.args[2])

    def test_midstep_state_b_verified_resume_prepends_handoff_instructions(self):
        err = RuntimeError('HTTP 429 rate limit')
        setattr(err, '_failed_worker_sid', 'w-aiden-edits')
        setattr(err, '_failed_baseline_count', 0)
        reset_ts = time.time() + 5400
        expected = {'reply': 'ark resumed', 'worker_sid': 'w-ark-2'}
        transcript = {
            'messages': [
                {
                    'role': 'assistant',
                    'content': '',
                    'tool_steps': [
                        {'name': 'read_file', 'kind': 'read', 'summary': 'tatai/core/teams.py', 'status': 'completed'},
                        {'name': 'edit_file', 'kind': 'edit', 'summary': 'tatai/core/team_orchestrator.py', 'status': 'completed'},
                    ],
                },
            ],
        }
        with (
            patch.object(orchestrator.app_server_bridge, 'aiden_model_quota_reset_at', return_value=reset_ts),
            patch.object(orchestrator, 'read_raw_host_transcript', return_value=transcript),
            patch.object(orchestrator, '_read_lightweight_git_status', return_value=' M tatai/core/team_orchestrator.py'),
            patch.object(orchestrator, '_execute_role_attempt', side_effect=[err, expected]) as attempt,
            patch.object(teams, 'append_ledger_entry') as ledger,
        ):
            res = self.execute(self.roles['2-1'])
        self.assertEqual(res, expected)
        self.assertEqual(attempt.call_count, 2)
        second_instr = attempt.call_args_list[1].args[4]
        self.assertIn('【公司渠道降级续跑交接】前序通道已执行以下已确认动作，请先核对当前工作区与文件最新状态，切勿重复已落地改动，仅补齐未完成项。', second_instr)
        self.assertIn('edit_file: tatai/core/team_orchestrator.py', second_instr)
        self.assertIn('M tatai/core/team_orchestrator.py', second_instr)
        self.assertIn('验证', second_instr)
        meta = ledger.call_args.kwargs['meta']
        self.assertEqual(meta['handoff_state'], 'verified_resume')

    def test_midstep_state_c_ambiguous_or_external_write_blocks_replay_and_pauses_manual(self):
        cases = (
            ('inflight_unreturned_tool', {'messages': [
                {'type': 'function_call', 'call_id': 'c1', 'name': 'exec_command', 'arguments': '{"command": "pytest"}'},
            ]}),
            ('inflight_tool_step_running', {'messages': [
                {'role': 'assistant', 'tool_steps': [
                    {'name': 'exec_command', 'kind': 'command', 'summary': 'python3 run.py', 'status': 'running'},
                ]},
            ]}),
            ('external_lark_send', {'messages': [
                {'role': 'assistant', 'tool_steps': [
                    {'name': 'exec_command', 'kind': 'command', 'summary': 'lark-cli im +send --chat-id oc_1 --text hi', 'status': 'completed'},
                ]},
            ]}),
            ('external_adb_install', {'messages': [
                {'role': 'assistant', 'tool_steps': [
                    {'name': 'exec_command', 'kind': 'command', 'summary': 'adb install -r app.apk', 'status': 'completed'},
                ]},
            ]}),
            ('external_ssh_write', {'messages': [
                {'role': 'assistant', 'tool_steps': [
                    {'name': 'exec_command', 'kind': 'command', 'summary': 'ssh root@47.113.223.247 "systemctl reload nginx"', 'status': 'completed'},
                ]},
            ]}),
        )
        for label, transcript in cases:
            with self.subTest(case=label):
                orchestrator.app_server_bridge.clear_aiden_model_cooldowns()
                err = RuntimeError('HTTP 429 quota exceeded')
                setattr(err, '_failed_worker_sid', f'w-{label}')
                setattr(err, '_failed_baseline_count', 0)
                with (
                    patch.object(orchestrator.app_server_bridge, 'aiden_model_quota_reset_at', return_value=None),
                    patch.object(orchestrator, 'read_raw_host_transcript', return_value=transcript),
                    patch.object(orchestrator, '_execute_role_attempt', side_effect=err) as attempt,
                    self.assertRaises(orchestrator._HarnessUnavailablePause) as caught,
                ):
                    self.execute(self.roles['2-1'])
                attempt.assert_called_once()
                pause = caught.exception
                self.assertEqual(pause.pause_kind, 'company_channel')
                self.assertEqual(pause.recovery_mode, 'manual')
                self.assertEqual(pause.pause_title, '通道中途受阻 · 待核对后继续')

    def test_3_1_and_2_2_have_no_fallback_and_pause_immediately(self):
        for role_id in ('3-1', '2-2'):
            with self.subTest(role=role_id):
                role = self.roles[role_id]
                self.assertFalse(role.get('fallback_channels'))
                with (
                    patch.object(orchestrator, '_execute_role_attempt', side_effect=RuntimeError('HTTP 429 quota exceeded')) as attempt,
                    self.assertRaises(orchestrator._HarnessUnavailablePause) as caught,
                ):
                    self.execute(role)
                attempt.assert_called_once()
                self.assertEqual(caught.exception.pause_kind, 'company_channel')
                self.assertEqual(caught.exception.recovery_mode, 'aiden')

    def test_ark_failure_pauses_without_looping_back_to_aiden_or_personal(self):
        err_aiden = RuntimeError('HTTP 429 quota exceeded')
        err_ark = RuntimeError('HTTP 429 ark rate limit')
        with (
            patch.object(orchestrator.app_server_bridge, 'aiden_model_quota_reset_at', return_value=time.time() + 3600),
            patch.object(orchestrator, '_execute_role_attempt', side_effect=[err_aiden, err_ark]) as attempt,
            patch.object(teams, 'append_ledger_entry'),
            self.assertRaises(orchestrator._HarnessUnavailablePause) as caught,
        ):
            self.execute(self.roles['2-1'])
        self.assertEqual(attempt.call_count, 2)
        self.assertEqual(attempt.call_args_list[0].args[3]['model_provider'], 'aiden_gw')
        self.assertEqual(attempt.call_args_list[1].args[3]['model_provider'], 'aiden_gw')
        self.assertEqual(caught.exception.pause_kind, 'company_channel')
        self.assertFalse(caught.exception.can_fallback_cli)

    def test_413_on_role_with_fallback_never_switches_to_ark(self):
        err = RuntimeError('unexpected status 413 Payload Too Large: Entry too big')
        with (
            patch.object(orchestrator, '_execute_role_attempt', side_effect=[err, err]) as attempt,
            patch.object(teams, 'append_ledger_entry'),
            self.assertRaises(orchestrator._HarnessUnavailablePause) as caught,
        ):
            self.execute(self.roles['2-1'])
        self.assertEqual(attempt.call_count, 2)
        for call in attempt.call_args_list:
            self.assertEqual(call.args[3]['model_provider'], 'aiden_gw')
            self.assertEqual(call.args[3]['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(caught.exception.recovery_mode, 'manual')
        self.assertEqual(caught.exception.pause_title, '请求体或上下文超限 · 已暂停')

    def test_stage_budget_exhaustion_pauses_and_non_neon_aiden_pause_auto_resumes(self):
        cfg = dict(self.cfg, stage_budget_minutes=1)
        with (
            patch.object(orchestrator, '_execute_role_attempt') as attempt,
            self.assertRaises(orchestrator._HarnessUnavailablePause) as caught,
        ):
            orchestrator._execute_role_step(self.board, 'root', cfg, self.roles['2-1'], '验证', stage_exec_secs=65.0)
        attempt.assert_not_called()
        self.assertEqual(caught.exception.recovery_mode, 'manual')
        self.assertEqual(caught.exception.pause_title, '阶段预算已耗尽 · 已暂停')

        # Non-Neon Aiden role without fallback auto-resumes once cooldown expires
        role_no_fb = dict(self.roles['2-1'])
        role_no_fb.pop('fallback_channels', None)
        cfg_no_fb = dict(self.cfg, roles=[role_no_fb if r['id'] == '2-1' else r for r in self.cfg['roles']])
        now = time.time()
        orchestrator.app_server_bridge.mark_aiden_model_cooldown('gpt-6.1-sol', reason='quota', until=now + 60)
        cp = {
            'kind': 'company_channel',
            'blocked_role_id': '2-1',
            'company_recovery_mode': 'aiden',
            'company_failure_at': now - 5,
            'company_retry_after': now - 1,
        }
        with patch.object(teams, 'get_team_session', return_value={'config': cfg_no_fb}):
            self.assertFalse(orchestrator._company_pause_ready('root', cp, now))
            orchestrator.app_server_bridge.clear_aiden_model_cooldowns()
            self.assertTrue(orchestrator._company_pause_ready('root', cp, now + 61))

    def test_manual_retry_clears_blocked_role_aiden_cooldown_but_auto_resume_does_not(self):
        now = time.time()
        orchestrator.app_server_bridge.mark_aiden_model_cooldown('aiden_gw/gemini-4-neon', reason='stale 24h', until=now + 7200)
        orchestrator.app_server_bridge.mark_aiden_model_cooldown('aiden_gw/gpt-6.1-sol', reason='other', until=now + 7200)
        cp = {
            'checkpoint_id': 'cp-retry-1',
            'kind': 'company_channel',
            'blocked_role_id': '3-1',
            'dynamic_resume_role_id': '3-1',
            'paused_at': now - 60,
            'auto_resume_until': now + 1800,
            'company_recovery_mode': 'aiden',
            'company_failure_at': now - 60,
            'company_retry_after': now - 10,
        }
        session_info = {
            'config': self.cfg,
            'state': {'enabled': True, 'status': 'paused_checkpoint', 'checkpoint': cp},
        }
        fake_thread = Mock()
        self.board.record_followup_request = Mock()
        with (
            patch.object(teams, 'get_team_session', return_value=session_info),
            patch.object(orchestrator, '_cancel_async_code_review'),
            patch.object(orchestrator.threading, 'Thread', return_value=fake_thread),
            patch('tatai.web.handlers.worktree.is_background_turn_trigger', return_value=False),
            patch('tatai.web.handlers.worktree.arm_worktree_auto_merge'),
            patch.object(teams, 'update_team_state'),
            patch.object(teams, 'append_ledger_entry', return_value=1),
            patch.object(orchestrator, '_is_auto_resumable', return_value=True),
        ):
            # 1) Background auto-resume (auto_resume_until is not None) must NOT clear cooldown
            orchestrator.start_team_turn(
                self.board, 'root-auto', resume_checkpoint=True,
                expected_checkpoint_id='cp-retry-1', auto_resume_until=cp['auto_resume_until'],
            )
            self.assertTrue(orchestrator.app_server_bridge.is_aiden_model_in_cooldown('gemini-4-neon'))
            self.assertTrue(orchestrator.app_server_bridge.is_aiden_model_in_cooldown('gpt-6.1-sol'))
            with orchestrator._active_runs_lock:
                orchestrator._active_stop_events.pop('root-auto', None)
                orchestrator._active_runs.pop('root-auto', None)

            # 2) Human manual retry (resume_checkpoint=True, auto_resume_until=None) clears only blocked role's model
            orchestrator.start_team_turn(
                self.board, 'root-manual', resume_checkpoint=True,
                expected_checkpoint_id='cp-retry-1', auto_resume_until=None,
            )
            self.assertFalse(orchestrator.app_server_bridge.is_aiden_model_in_cooldown('gemini-4-neon'))
            self.assertTrue(orchestrator.app_server_bridge.is_aiden_model_in_cooldown('gpt-6.1-sol'))
            with orchestrator._active_runs_lock:
                orchestrator._active_stop_events.pop('root-manual', None)
                orchestrator._active_runs.pop('root-manual', None)

        # Once cleared, preflight succeeds and role executes normally
        expected = {'reply': 'resumed ok', 'worker_sid': 'w-31'}
        with patch.object(orchestrator, '_execute_role_attempt', return_value=expected) as attempt:
            self.assertEqual(self.execute(self.roles['3-1']), expected)
        attempt.assert_called_once()

    def test_cooldown_pause_message_includes_expected_recovery_clock(self):
        # Same-day recovery suffix
        now_same = time.mktime((2026, 12, 24, 13, 0, 0, 0, 0, -1))
        until_same = now_same + 1800  # 13:30 same day
        until_next = time.mktime((2026, 12, 25, 11, 9, 0, 0, 0, -1))  # next day 11:09
        with patch.object(orchestrator.time, 'time', return_value=now_same), \
             patch.object(orchestrator.app_server_bridge.time, 'time', return_value=now_same):
            orchestrator.app_server_bridge.mark_aiden_model_cooldown('aiden_gw/gemini-4-neon', reason='cd', until=until_same)
            self.gateway.return_value = {'available': False, 'reason': 'cooldown'}
            with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught_same:
                self.execute(self.roles['3-1'])
            self.assertIn('Aiden Gemini 正在冷却（预计 13:30 恢复）', caught_same.exception.reason)

            # Next-day recovery suffix
            orchestrator.app_server_bridge.mark_aiden_model_cooldown('aiden_gw/gemini-4-neon', reason='cd', until=until_next)
            with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught_next:
                self.execute(self.roles['3-1'])
            self.assertIn('Aiden Gemini 正在冷却（预计次日 11:09 恢复）', caught_next.exception.reason)

            # Non-Neon Aiden model without fallback also shows suffix
            role_no_fb = dict(self.roles['2-1'])
            role_no_fb.pop('fallback_channels', None)
            orchestrator.app_server_bridge.mark_aiden_model_cooldown('aiden_gw/gpt-6.1-sol', reason='cd', until=until_same)
            with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught_non_neon:
                self.execute(role_no_fb)
            self.assertIn('Aiden 模型正在冷却（预计 13:30 恢复）', caught_non_neon.exception.reason)

    def test_skipped_transient_fallback_records_reset_at_none(self):
        err = TimeoutError("Command 'codex' timed out after 120 seconds")
        expected = {'reply': 'ark ok', 'worker_sid': 'w-ark-timeout'}
        with (
            patch.object(
                orchestrator.app_server_bridge,
                'mark_aiden_model_exhausted',
                return_value=(0.0, 'skipped_transient'),
            ) as mark_mock,
            patch.object(orchestrator, '_execute_role_attempt', side_effect=[err, expected]) as attempt,
            patch.object(teams, 'append_ledger_entry') as ledger,
        ):
            res = self.execute(self.roles['2-1'])
        self.assertEqual(res, expected)
        self.assertEqual(attempt.call_count, 2)
        self.assertTrue(mark_mock.call_args.kwargs.get('is_timeout'))
        ledger.assert_called_once()
        meta = ledger.call_args.kwargs['meta']
        self.assertEqual(meta['kind'], 'company_channel_fallback')
        self.assertIsNone(meta['reset_at'])
        self.assertNotIn('自动回切', ledger.call_args.args[2])

    def test_cli_operator_enables_browser_mcp_and_injects_guidance_on_create_and_resume(self):
        worker_sid = 'op-worker-1'
        for has_mcp, expect_text in (
            (True, 'chrome_devtools'),
            (False, '未发现 chrome-devtools-mcp'),
        ):
            with (
                self.subTest(has_mcp=has_mcp),
                patch.object(
                    orchestrator.app_server_bridge,
                    'resolve_chrome_devtools_mcp',
                    return_value=('/opt/homebrew/bin/node', ['/tmp/chrome-devtools-mcp.js']) if has_mcp else None,
                    create=True,
                ),
                patch.object(orchestrator, 'AppServerBridge') as bridge,
                patch.object(orchestrator.app_server_bridge, 'wait_for_bridge_thread_ready', return_value=True),
                patch.object(orchestrator, 'launch_codex_followup') as followup,
                patch.object(orchestrator, 'board_permissions'),
                patch.object(orchestrator, 'board_approvals'),
                patch.object(orchestrator, 'read_raw_host_transcript', return_value={}),
                patch.object(orchestrator, 'register_followup_intent'),
                patch.object(orchestrator, 'cli_dispatch_prompt', side_effect=lambda _b, _p, _s, prompt, _r: prompt),
                patch.object(orchestrator.teams, 'bind_worker_session'),
            ):
                bridge.return_value.task_id = worker_sid
                bridge.return_value.start_error = None

                # Create new worker thread
                sid, _, harness = orchestrator._launch_or_resume_codex_worker(
                    self.board, 'root', orchestrator._company_role_candidates(self.cfg, self.roles['operator'])[1], '', '打开控制台', '打开控制台', [], None,
                    team_cfg=self.cfg, harness_override='cli',
                )
                self.assertEqual((sid, harness), (worker_sid, 'cli'))
                self.assertTrue(bridge.call_args.kwargs['enable_browser_mcp'])
                create_prompt = bridge.call_args.args[1]
                self.assertIn('<tower-cli-browser-tools>', create_prompt)
                self.assertIn(expect_text, create_prompt)

                # Resume existing worker thread
                sid2, _, harness2 = orchestrator._launch_or_resume_codex_worker(
                    self.board, 'root', orchestrator._company_role_candidates(self.cfg, self.roles['operator'])[1], '', '继续点击', '继续点击', [],
                    {'worker_session_id': worker_sid},
                    team_cfg=self.cfg, harness_override='cli',
                )
                self.assertEqual((sid2, harness2), (worker_sid, 'cli'))
                self.assertTrue(followup.call_args.kwargs['enable_browser_mcp'])
                resume_prompt = followup.call_args.kwargs['prompt']
                self.assertIn('<tower-cli-browser-tools>', resume_prompt)
                self.assertIn(expect_text, resume_prompt)

    def test_non_operator_and_desktop_app_mode_do_not_enable_browser_mcp(self):
        worker_sid = 'worker-no-mcp'
        # Non-operator CLI roles (@2-1, @qa) must NOT enable browser MCP or inject guidance
        for role_id in ('2-1', 'qa'):
            with (
                self.subTest(cli_role=role_id),
                patch.object(
                    orchestrator.app_server_bridge,
                    'resolve_chrome_devtools_mcp',
                    return_value=('/opt/homebrew/bin/node', ['/tmp/chrome-devtools-mcp.js']),
                    create=True,
                ),
                patch.object(orchestrator, 'AppServerBridge') as bridge,
                patch.object(orchestrator.app_server_bridge, 'wait_for_bridge_thread_ready', return_value=True),
                patch.object(orchestrator, 'launch_codex_followup') as followup,
                patch.object(orchestrator, 'board_permissions'),
                patch.object(orchestrator, 'board_approvals'),
                patch.object(orchestrator, 'read_raw_host_transcript', return_value={}),
                patch.object(orchestrator, 'register_followup_intent'),
                patch.object(orchestrator, 'cli_dispatch_prompt', side_effect=lambda _b, _p, _s, prompt, _r: prompt),
                patch.object(orchestrator.teams, 'bind_worker_session'),
            ):
                bridge.return_value.task_id = worker_sid
                bridge.return_value.start_error = None
                for existing in (None, {'worker_session_id': worker_sid}):
                    orchestrator._launch_or_resume_codex_worker(
                        self.board, 'root', self.roles[role_id], '', '检查日志', '检查日志', [], existing,
                        team_cfg=self.cfg, harness_override='cli',
                    )
                self.assertFalse(bridge.call_args.kwargs['enable_browser_mcp'])
                self.assertNotIn('<tower-cli-browser-tools>', bridge.call_args.args[1])
                self.assertFalse(followup.call_args.kwargs['enable_browser_mcp'])
                self.assertNotIn('<tower-cli-browser-tools>', followup.call_args.kwargs['prompt'])

        # Desktop app mode for ordinary (non-company) operator must NOT inject CLI browser MCP guidance
        ordinary_cfg = teams.tiered_dev_preset()
        ordinary_op = next(r for r in teams.active_roles(ordinary_cfg) if r['id'] == 'operator')
        app_sid = '01950000-0000-7000-8000-000000000001'
        self.board.rollout_paths = {}
        with (
            patch.object(orchestrator, 'codex_app_runs_unattended', return_value=True),
            patch.object(orchestrator, 'check_native_harness_ready', return_value=(True, '', {})),
            patch.object(orchestrator, 'start_named_thread', return_value={'id': app_sid, 'path': '/tmp/r.jsonl'}),
            patch.object(orchestrator, 'AppNativeBridge') as native_bridge,
            patch.object(orchestrator, 'AppServerBridge') as cli_bridge,
            patch.object(orchestrator, 'launch_codex_followup') as cli_followup,
            patch.object(orchestrator, 'register_followup_intent'),
            patch.object(orchestrator.teams, 'bind_worker_session'),
        ):
            sid, _, harness = orchestrator._launch_or_resume_codex_worker(
                self.board, 'root', ordinary_op, '', '桌面操作', '桌面操作', [], None,
                team_cfg=ordinary_cfg, harness_override='app',
            )
            self.assertEqual((sid, harness), (app_sid, 'app'))
            cli_bridge.assert_not_called()
            cli_followup.assert_not_called()
            self.assertNotIn('<tower-cli-browser-tools>', native_bridge.call_args.args[1])

    def test_chrome_devtools_write_tools_classified_as_state_c_and_readonly_or_isolated_as_state_b(self):
        role = self.roles['operator']
        state_c_tools = (
            'mcp__chrome_devtools__click',
            'mcp__chrome_devtools__fill',
            'mcp__chrome_devtools__evaluate_script',
        )
        for tool_name in state_c_tools:
            transcript = {'messages': [
                {'role': 'assistant', 'tool_steps': [
                    {'name': tool_name, 'kind': 'mcp', 'summary': 'ok', 'status': 'completed'},
                ]},
            ]}
            with self.subTest(state_c=tool_name), patch.object(
                orchestrator, 'read_raw_host_transcript', return_value=transcript,
            ):
                res = orchestrator._classify_company_fallback_progress(self.board, 'w-op', 0, role, '')
                self.assertEqual(res['state'], 'ambiguous_external_write')

        state_b_tools = (
            'mcp__chrome_devtools__take_snapshot',
            'mcp__chrome_devtools__list_pages',
            'mcp__chrome_isolated__click',
        )
        for tool_name in state_b_tools:
            transcript = {'messages': [
                {'role': 'assistant', 'tool_steps': [
                    {'name': tool_name, 'kind': 'mcp', 'summary': 'ok', 'status': 'completed'},
                ]},
            ]}
            with self.subTest(state_b=tool_name), patch.object(
                orchestrator, 'read_raw_host_transcript', return_value=transcript,
            ):
                res = orchestrator._classify_company_fallback_progress(self.board, 'w-op', 0, role, '')
                self.assertEqual(res['state'], 'verified_resume')


    def _compliance_error(self):
        error = RuntimeError('HTTP 409 Conflict 隐私合规 l4_lark_doc '
                             'https://demo.feishu.cn/wiki/FakeSensitiveToken12345 '
                             'https://code.byted.org/demo/private-repo')
        orchestrator._attach_failed_worker_context(error, 'dirty-worker', 4, '')
        return error

    def _compliance_diagnosis(self, verdict='removable'):
        return dict(ok=True, verdict=verdict, trigger_summary='群聊误混入敏感材料',
                    excluded_refs=['https://demo.feishu.cn/wiki/FakeSensitiveToken12345',
                                   'https://code.byted.org/demo/private-repo', 'private-file.txt'],
                    excluded_labels=['群聊材料'], clean_resume_summary='已完成非敏感分析',
                    handoff_prefix='已剔除群聊材料，干净进展：已完成非敏感分析',
                    user_question='这份材料是刚需，是否跳过或替换？')

    def test_compliance_removable_retries_same_model_once_before_any_fallback(self):
        for role_id in ('3-1', '1-2'):
            with (self.subTest(role=role_id),
                  patch.object(orchestrator, '_execute_role_attempt',
                               side_effect=[self._compliance_error(), {'reply': '恢复成功'}]) as attempt,
                  patch.object(orchestrator, '_classify_company_fallback_progress', return_value={
                      'state': 'verified_resume', 'handoff_prefix': '已编辑 private-file.txt，不要重复修改'}),
                  patch.object(orchestrator.compliance_sanitizer, 'diagnose_and_sanitize_compliance_block',
                               return_value=self._compliance_diagnosis('sanitized')) as diagnose,
                  patch.object(orchestrator.app_server_bridge, 'mark_aiden_model_exhausted') as cooldown,
                  patch.object(teams, 'append_ledger_entry') as ledger):
                self.board.sessions['dirty-worker'] = {}
                instruction = ('继续 https://demo.feishu.cn/wiki/FakeSensitiveToken12345 '
                               'https://code.byted.org/demo/private-repo private-file.txt')
                result = orchestrator._execute_role_step(self.board, 'root', self.cfg,
                                                        self.roles[role_id], instruction)
            self.assertEqual(result['reply'], '恢复成功')
            self.assertEqual(attempt.call_count, 2)
            first, second = attempt.call_args_list
            self.assertEqual(first.args[3]['model'], second.args[3]['model'])
            self.assertEqual(second.kwargs['force_rotate_reason'], 'compliance_policy_reset')
            self.assertIsNone(second.kwargs['resume_attach'])
            self.assertIn('已剔除群聊材料', second.args[4])
            self.assertIn('不要重复修改', second.args[4])
            self.assertNotIn('private-file.txt', second.args[4])
            self.assertNotIn('FakeSensitiveToken12345', second.args[4])
            diagnose.assert_called_once()
            self.assertIn('FakeSensitiveToken12345', diagnose.call_args.kwargs['raw_error'])
            cooldown.assert_not_called()
            self.assertEqual(ledger.call_args.kwargs['meta']['kind'], 'compliance_sanitize_retry')
            self.assertNotIn('FakeSensitiveToken12345', self.board.sessions['dirty-worker']['last_error'])
            self.assertIn('409', self.board.sessions['dirty-worker']['last_error'])

    def test_compliance_required_pauses_and_checkpoint_never_polls(self):
        diagnosis = self._compliance_diagnosis('required')
        diagnosis['trigger_summary'] = '任务刚需 https://demo.feishu.cn/wiki/FakeSensitiveToken12345'
        diagnosis['user_question'] += ' https://code.byted.org/demo/private-repo'
        with (patch.object(orchestrator, '_execute_role_attempt', side_effect=self._compliance_error()) as attempt,
              patch.object(orchestrator.compliance_sanitizer, 'diagnose_and_sanitize_compliance_block',
                           return_value=diagnosis) as diagnose,
              patch.object(teams, 'append_ledger_entry') as ledger,
              patch.object(orchestrator.app_server_bridge, 'mark_aiden_model_exhausted') as cooldown,
              self.assertRaises(orchestrator._HarnessUnavailablePause) as caught):
            self.execute(self.roles['3-1'])
        pause = caught.exception
        attempt.assert_called_once()
        diagnose.assert_called_once()
        cooldown.assert_not_called()
        self.assertEqual(pause.recovery_mode, 'manual')
        self.assertEqual(pause.pause_title, '隐私合规拦截 · 需确认处理意见')
        self.assertIn('@deepseek', pause.resume_hint)
        self.assertIn('是否跳过或替换', pause.resume_hint)
        self.assertNotIn('FakeSensitiveToken12345', pause.reason)
        self.assertNotIn('code.byted.org', pause.resume_hint)
        self.assertEqual(ledger.call_args.kwargs['meta']['kind'], 'compliance_required_pause')
        with (patch.object(teams, 'update_team_state') as save,
              patch.object(teams, 'list_ledger_entries', return_value=[]),
              patch.object(teams, 'append_ledger_entry')):
            outcome = orchestrator._record_harness_pause_checkpoint(self.board, 'root', pause)
        cp = save.call_args.kwargs['checkpoint']
        self.assertEqual(cp['company_recovery_mode'], 'manual')
        self.assertTrue(cp['force_fresh'])
        self.assertEqual(cp['force_rotate_reason'], 'compliance_policy_reset')
        self.assertEqual(cp['company_retry_after'], cp['company_failure_at'])
        self.assertFalse(orchestrator._is_auto_resumable({'status': outcome, 'checkpoint': cp}, time.time()))
        with patch.object(teams, 'get_team_session', return_value={'config': self.cfg}), \
                patch.object(orchestrator, '_company_channel_target') as probe:
            self.assertFalse(orchestrator._company_pause_ready('root', cp, time.time(), board=self.board))
        probe.assert_not_called()

    def test_compliance_repeat_409_is_single_shot_manual_circuit_breaker(self):
        with (patch.object(orchestrator, '_execute_role_attempt', side_effect=self._compliance_error()) as attempt,
              patch.object(orchestrator.compliance_sanitizer, 'diagnose_and_sanitize_compliance_block',
                           return_value=self._compliance_diagnosis('sanitized')) as diagnose,
              patch.object(teams, 'append_ledger_entry') as ledger,
              patch.object(orchestrator.compliance_sanitizer, 'collect_tainted_turn_evidence', return_value={
                  'messages': [{'tool': 'exec_command', 'input': 'private/path'}]}),
              patch.object(orchestrator.app_server_bridge, 'mark_aiden_model_exhausted') as cooldown,
              self.assertRaises(orchestrator._HarnessUnavailablePause) as caught):
            self.execute(self.roles['1-2'])
        self.assertEqual(attempt.call_count, 2)
        diagnose.assert_called_once()
        cooldown.assert_not_called()
        self.assertEqual(caught.exception.recovery_mode, 'manual')
        self.assertIn('需确认', caught.exception.pause_title)
        self.assertNotIn('FakeSensitiveToken12345', str(caught.exception))
        self.assertIn('L4 飞书文档', caught.exception.reason)
        self.assertIn('调用工具 exec_command', caught.exception.reason)
        self.assertIn('仍被拦截', caught.exception.reason)
        self.assertEqual(caught.exception.force_rotate_reason, 'compliance_policy_reset')
        self.assertIn('调用工具 exec_command', ledger.call_args.args[2])

    def test_compliance_uncertain_and_deepseek_unavailable_fail_safe(self):
        for result in (self._compliance_diagnosis('uncertain'),
                       {'ok': False, 'verdict': 'uncertain', 'error': 'DeepSeek 暂不可用'}):
            with (self.subTest(result=result),
                  patch.object(orchestrator, '_execute_role_attempt', side_effect=self._compliance_error()) as attempt,
                  patch.object(orchestrator.compliance_sanitizer, 'diagnose_and_sanitize_compliance_block',
                               return_value=result) as diagnose,
                  patch.object(orchestrator.app_server_bridge, 'mark_aiden_model_exhausted') as cooldown,
                  self.assertRaises(orchestrator._HarnessUnavailablePause) as caught):
                self.execute(self.roles['1-2'])
            attempt.assert_called_once()
            diagnose.assert_called_once()
            cooldown.assert_not_called()
            self.assertEqual(caught.exception.recovery_mode, 'manual')
            self.assertIn('已暂停', caught.exception.pause_title)

    def test_compliance_first_party_workflow_and_ambiguous_write_do_not_retry(self):
        for case in ('deepseek', 'ark', 'workflow', 'ambiguous'):
            role = self.roles['3-1']
            kwargs = {}
            progress = {'state': 'clean'}
            if case == 'deepseek':
                role = self.roles['deepseek']
            elif case == 'ark':
                self.cfg = dict(self.cfg, channel_policy=dict(self.cfg['channel_policy'],
                    allowed_providers=['aiden_gw', 'custom-company'], allowed_profiles=['custom-profile']))
                role = dict(self.roles['1-2'], model='ark-deepseek-v4.1-flash-1214', model_provider='custom-company',
                            codex_profile='custom-profile')
                role.pop('fallback_channels', None)
            elif case == 'workflow':
                role = self.roles[teams.coordinator_role_id(self.cfg)]
                kwargs['root_req_id'] = 'workflow_test'
            else:
                progress['state'] = 'ambiguous_external_write'
            with (self.subTest(case=case),
                  patch.object(orchestrator, '_execute_role_attempt', side_effect=self._compliance_error()) as attempt,
                  patch.object(orchestrator, '_classify_company_fallback_progress', return_value=progress),
                  patch.object(orchestrator.compliance_sanitizer, 'diagnose_and_sanitize_compliance_block') as diagnose,
                  patch.object(orchestrator.app_server_bridge, 'mark_aiden_model_exhausted') as cooldown,
                  self.assertRaises(orchestrator._HarnessUnavailablePause) as caught):
                self.execute(role, **kwargs)
            attempt.assert_called_once()
            diagnose.assert_not_called()
            cooldown.assert_not_called()
            self.assertEqual(caught.exception.recovery_mode, 'manual')
            self.assertIn('需确认', caught.exception.pause_title)

    def test_compliance_fallback_classifier_never_treats_409_as_channel_failure(self):
        error = self._compliance_error()
        self.assertFalse(orchestrator._is_company_fallback_eligible_error(
            error, str(error) + ' timeout quota exceeded', {'model_provider': 'aiden_gw'}))
        self.assertTrue(orchestrator._is_non_recoverable_aiden_policy_reason(error))
        self.assertFalse(orchestrator._is_non_recoverable_aiden_policy_reason('本地业务 409 Conflict'))

    def _run_compliance_fake_attempt(self, existing_worker, executor, tainted=False, **options):
        role = dict(self.roles['qa'], harness='cli')
        binding = orchestrator._resolve_codex_bucket_binding('qa', role, '', {},
                                                           is_coordinator=False, is_workflow_actor=False)
        with (patch.object(teams, 'get_team_session', return_value={
                  'config': self.cfg,
                  'state': {'status': 'running', 'last_user_prompt': '验证', 'turn_read_only': True,
                            'compliance_tainted_workers': [existing_worker['worker_session_id']] if tainted else []},
                  'workers': {binding: existing_worker} if existing_worker else {}}),
              patch.object(teams, 'build_worker_prompt_with_delta', return_value=(
                  '共享摘要 https://demo.feishu.cn/wiki/FakeSensitiveToken12345 private-file.txt', 0)) as prompt,
              patch.object(teams, 'bind_worker_session'), patch.object(teams, 'update_team_state'),
              patch.object(teams, 'append_ledger_entry'), patch.object(teams, 'advance_worker_cursor'),
              patch.object(teams, 'latest_turn_spec', return_value=''),
              patch.object(orchestrator, '_wait_workspace_accessible'),
              patch.object(orchestrator, '_record_worker_hook_diagnostics'),
              patch.object(orchestrator, '_retire_replaced_codex_worker'),
              patch('tatai.web.handlers.worktree.bound_worktree', return_value=None)):
            result = orchestrator._execute_role_attempt(self.board, 'root', self.cfg, role, '继续',
                worker_executor=executor, harness_override='cli', allow_cli_fallback=False, **options)
        return result, prompt

    def test_compliance_manual_continue_rotates_dirty_thread_including_root_binding(self):
        for wsid in ('dirty-worker', 'root'):
            for source in ('last_error', 'followup', 'forced', 'rollout', 'completed_rollout', 'persisted'):
                with self.subTest(wsid=wsid, source=source):
                    self.board.sessions.clear()
                    self.board.followups.clear()
                    self.board.sessions[wsid] = {'status': 'completed' if source == 'completed_rollout' else 'failed'}
                    if source == 'last_error':
                        self.board.sessions[wsid]['last_error'] = str(self._compliance_error())
                    elif source == 'followup':
                        self.board.followups[wsid] = {'error': str(self._compliance_error())}
                    worker = dict(worker_session_id=wsid, native_session_id=wsid, provider='codex',
                                  cursor_seq=42, app_model=self.roles['qa']['model'])
                    captured = []

                    def executor(role, full_prompt, instruction):
                        captured.append(full_prompt)
                        return '恢复成功', 'fresh-worker'

                    with patch.object(orchestrator, '_read_codex_rollout_last_error', return_value=(
                            str(self._compliance_error()) if source in ('rollout', 'completed_rollout') else '')):
                        result, prompt = self._run_compliance_fake_attempt(worker, executor, tainted=source == 'persisted',
                            **({'force_rotate_reason': 'compliance_policy_reset',
                                'compliance_excluded_refs': ['private-file.txt']} if source == 'forced' else {}))
                    self.assertEqual(result['reply_meta']['rotation_reason'], 'compliance_policy_reset')
                    self.assertTrue(result['reply_meta']['session_rotated'])
                    self.assertEqual(prompt.call_args.kwargs['cursor_seq'], 0)
                    self.assertFalse(prompt.call_args.kwargs['is_root_worker'])
                    self.assertNotIn('FakeSensitiveToken12345', captured[0])
                    if source == 'forced':
                        self.assertNotIn('private-file.txt', captured[0])

    def test_compliance_tainted_workers_are_durable_bounded_and_deduplicated(self):
        state = {'compliance_tainted_workers': [f'w{i}' for i in range(40)] + ['dirty-worker']}
        def save(_sid, **values):
            state.update(values)
        with (patch.object(teams, 'get_team_session', return_value={'state': state}),
              patch.object(teams, 'update_team_state', side_effect=save),
              patch.object(teams, 'append_ledger_entry'),
              patch.object(orchestrator, '_execute_role_attempt', side_effect=self._compliance_error()),
              patch.object(orchestrator, '_classify_company_fallback_progress', return_value={'state': 'clean'}),
              patch.object(orchestrator.compliance_sanitizer, 'diagnose_and_sanitize_compliance_block',
                           return_value=self._compliance_diagnosis('sanitized')),
              self.assertRaises(orchestrator._HarnessUnavailablePause)):
            self.execute(self.roles['1-2'])
        self.assertEqual(len(state['compliance_tainted_workers']), 32)
        self.assertEqual(state['compliance_tainted_workers'][-1], 'dirty-worker')
        self.assertEqual(state['compliance_tainted_workers'].count('dirty-worker'), 1)

    def test_compliance_checkpoint_preserves_rotation_for_entry_subrole_and_stage(self):
        pause = orchestrator._company_pause(self.cfg, self.roles['1-2'],
            '409 隐私合规；L4 代码库；调用工具 exec_command', recovery_mode='manual',
            force_rotate_reason='compliance_policy_reset')
        for options in ({'dynamic_resume_role_id': '1-2'},
                        {'dynamic_resume_role_id': '1-2', 'dynamic_coordinator_role_id': '3-1'},
                        {'next_stage_index': 1, 'pending_stage_plan': [{'role_id': '1-2'}]}):
            with (patch.object(teams, 'update_team_state') as save,
                  patch.object(teams, 'list_ledger_entries', return_value=[]),
                  patch.object(teams, 'append_ledger_entry')):
                orchestrator._record_harness_pause_checkpoint(self.board, 'root', pause, **options)
            cp = json.loads(json.dumps(save.call_args.kwargs['checkpoint']))
            self.assertTrue(cp['force_fresh'])
            self.assertEqual(cp['force_rotate_reason'], 'compliance_policy_reset')
            self.assertIn('L4 代码库', cp['reason'])

    def test_compliance_state_survives_database_reopen(self):
        from tatai import paths
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(paths, 'DATA_DIR', data):
            teams._invalidate_cache()
            teams.enable_team_session('durable-root', self.cfg)
            teams.update_team_state('durable-root', compliance_tainted_workers=['dirty-worker'])
            teams._invalidate_cache()
            recovered = teams.get_team_session('durable-root')['state']
        self.assertEqual(recovered['compliance_tainted_workers'], ['dirty-worker'])
        teams._invalidate_cache()

    def test_compliance_fallback_retry_ledger_is_transparent(self):
        diagnosis = dict(self._compliance_diagnosis('sanitized'), fallback_used=True)
        with (patch.object(orchestrator, '_execute_role_attempt',
                           side_effect=[self._compliance_error(), {'reply': '完成'}]),
              patch.object(orchestrator, '_classify_company_fallback_progress', return_value={'state': 'clean'}),
              patch.object(orchestrator.compliance_sanitizer, 'diagnose_and_sanitize_compliance_block', return_value=diagnosis),
              patch.object(teams, 'append_ledger_entry') as ledger):
            self.execute(self.roles['1-2'])
        self.assertTrue(ledger.call_args.kwargs['meta']['fallback_used'])
        self.assertIn('程序确定性脱敏兜底', ledger.call_args.args[2])
        self.assertIn('L4 飞书文档', ledger.call_args.args[2])

    def test_restart_dynamic_entry_and_coordinator_pass_rotation_to_execution(self):
        for rid in ('1-2', '3-1'):
            role = self.roles[rid]
            pause = orchestrator._company_pause(self.cfg, role, '测试暂停', recovery_mode='manual')
            with (patch.object(teams, 'get_team_session', return_value={'state': {'turn_read_only': True}}),
                  patch.object(teams, 'update_team_state'),
                  patch.object(teams, 'list_ledger_entries', return_value=[]),
                  patch.object(teams, 'latest_turn_spec', return_value=''),
                  patch.object(orchestrator, '_execute_role_step', side_effect=pause) as execute,
                  patch.object(orchestrator, '_record_harness_pause_checkpoint', return_value='paused_checkpoint')):
                result = orchestrator._run_dynamic_flow(self.board, 'root', self.cfg, role, '继续',
                    resume_frame={'force_fresh': True, 'force_rotate_reason': 'compliance_policy_reset'})
            self.assertEqual(result, 'paused_checkpoint')
            self.assertTrue(execute.call_args.kwargs['force_fresh'])
            self.assertEqual(execute.call_args.kwargs['force_rotate_reason'], 'compliance_policy_reset')
            self.assertIsNone(execute.call_args.kwargs['resume_attach'])

    def test_restart_subrole_frame_retains_rotation_through_dispatch(self):
        role = self.roles['1-2']
        pause = orchestrator._company_pause(self.cfg, role, '测试暂停', recovery_mode='manual')
        with (patch.object(teams, 'get_team_session', return_value={'state': {'turn_read_only': True}}),
              patch.object(teams, 'update_team_state'),
              patch.object(teams, 'append_ledger_entry', return_value=1),
              patch.object(teams, 'list_ledger_entries', return_value=[]),
              patch.object(teams, 'latest_turn_spec', return_value=''),
              patch.object(orchestrator, '_execute_role_step', side_effect=pause) as execute,
              patch.object(orchestrator, '_record_harness_pause_checkpoint', return_value='paused_checkpoint')):
            result = orchestrator._run_dynamic_flow(self.board, 'root', self.cfg, self.roles['3-1'], '继续',
                resume_frame={'blocked_role': role, 'blocked_brief': '只读核验', 'force_fresh': True,
                              'force_rotate_reason': 'compliance_policy_reset', 'handoff_logged': True})
        self.assertEqual(result, 'paused_checkpoint')
        self.assertTrue(execute.call_args.kwargs['force_fresh'])
        self.assertEqual(execute.call_args.args[3]['_orch_force_rotate_reason'], 'compliance_policy_reset')

    def test_restart_stage_passes_rotation_to_execution(self):
        role = self.roles['1-2']
        pause = orchestrator._company_pause(self.cfg, role, '测试暂停', recovery_mode='manual')
        with (patch.object(teams, 'get_team_session', return_value={'state': {}}),
              patch.object(teams, 'update_team_state'),
              patch.object(teams, 'list_ledger_entries', return_value=[]),
              patch.object(teams, 'latest_turn_spec', return_value=''),
              patch.object(orchestrator, '_execute_role_step', side_effect=pause) as execute,
              patch.object(orchestrator, '_record_harness_pause_checkpoint', return_value='paused_checkpoint')):
            result = orchestrator._run_pipeline_flow(self.board, 'root', self.cfg, '继续',
                stage_plan=[{'role_id': '1-2'}], force_fresh=True, force_rotate_reason='compliance_policy_reset')
        self.assertEqual(result, 'paused_checkpoint')
        self.assertTrue(execute.call_args.kwargs['force_fresh'])
        self.assertEqual(execute.call_args.args[3]['_orch_force_rotate_reason'], 'compliance_policy_reset')

    def test_restored_subrole_flag_passes_through_step_adapter(self):
        role = dict(self.roles['1-2'], _orch_force_rotate_reason='compliance_policy_reset')
        with patch.object(orchestrator, '_execute_role_attempt', return_value={'reply': '完成'}) as execute:
            self.execute(role)
        self.assertTrue(execute.call_args.kwargs['force_fresh'])
        self.assertEqual(execute.call_args.kwargs['force_rotate_reason'], 'compliance_policy_reset')
        self.assertIsNone(execute.call_args.kwargs['resume_attach'])

    def test_pause_and_ledger_use_compact_gateway_reason_not_catalog(self):
        models = '、'.join(['ark-deepseek-v4.1-flash-1214', 'dycoder'] * 13)
        raw = ('unexpected status 409 Conflict: 当前模型因隐私合规要求不可用，'
               f'请手动切换到以下一方模型（方舟部署）后继续执行：{models}。'
               '原因：涉及受限资产 (matched labels: l4_codebase; '
               'matched entities: l4_codebase=growth_client/PrivateRepo). '
               'To protect data security, switched to an internal model., url: http://127.0.0.1:24336/v1')
        error = BridgeError(raw)
        orchestrator._attach_failed_worker_context(error, 'dirty-worker', 0, '')
        self.board.sessions['dirty-worker'] = {}
        with (patch.object(orchestrator, '_execute_role_attempt', side_effect=error),
              patch.object(orchestrator, '_classify_company_fallback_progress', return_value={'state': 'clean'}),
              patch.object(orchestrator.compliance_sanitizer, 'diagnose_and_sanitize_compliance_block',
                           return_value={'ok': False}),
              patch.object(orchestrator.compliance_sanitizer, 'collect_tainted_turn_evidence',
                           return_value={'messages': [{'tool': 'exec_command'}]}),
              patch.object(teams, 'append_ledger_entry') as ledger,
              self.assertRaises(orchestrator._HarnessUnavailablePause) as caught):
            self.execute(self.roles['1-2'])
        for text in (caught.exception.reason, ledger.call_args.args[2]):
            self.assertIn('L4 代码库', text)
            self.assertIn('调用工具 exec_command', text)
            self.assertIn('原因：涉及受限资产', text)
            for raw_ref in ('growth_client/PrivateRepo', 'dycoder', 'ark-deepseek', '127.0.0.1'):
                self.assertNotIn(raw_ref, text)
        self.assertIn('ark-deepseek', self.board.sessions['dirty-worker']['last_error'])
        self.assertLessEqual(len(self.board.sessions['dirty-worker']['last_error']), 300)

    def test_compliance_rollout_and_empty_reply_are_redacted_before_display(self):
        raw = str(self._compliance_error())
        rollout = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'rollout.jsonl'
        for error in (raw, {'message': raw, 'http_status': 409}):
            rollout.write_text(json.dumps({'type': 'event_msg', 'payload': {
                'type': 'task_complete', 'error': error}}) + '\n', encoding='utf-8')
            self.board.sessions['dirty-worker'] = {'status': 'failed'}
            self.board.followups.clear()
            with patch('tatai.hosts.codex.transcript._find_codex_rollout', return_value=str(rollout)):
                safe = orchestrator._read_codex_rollout_last_error(self.board, 'dirty-worker')
                self.assertNotIn('FakeSensitiveToken12345', safe)
                self.assertIn('409', safe)
                safe = orchestrator._resolve_worker_empty_reply_error(self.board, 'dirty-worker', 'codex')
            self.assertEqual(self.board.sessions['dirty-worker']['last_error'], safe)
        self.board.sessions['fresh-worker'] = {'last_error': raw}
        self.board.followups['fresh-worker'] = {'error': raw}
        with self.assertRaises(RuntimeError) as caught:
            self._run_compliance_fake_attempt(None, lambda *args: ('', 'fresh-worker'))
        self.assertNotIn('FakeSensitiveToken12345', str(caught.exception))
        self.assertNotIn('code.byted.org', str(caught.exception))
        self.assertEqual(caught.exception._raw_compliance_error, raw)
        self.assertNotIn('FakeSensitiveToken12345', self.board.sessions['fresh-worker']['last_error'])
        self.assertNotIn('FakeSensitiveToken12345', self.board.followups['fresh-worker']['error'])


class CodexCompanyRestartTests(unittest.TestCase):
    def test_restart_reloads_and_dispatches_the_persisted_codex_channel(self):
        from tests import test_cli_restart_auto_resume

        fixture = test_cli_restart_auto_resume.CliRestartResumeTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        sid = fixture.add_session('codex')
        options = {'model_provider': 'custom-company', 'codex_profile': 'custom-profile'}
        fixture.checkpoint(sid, model='', **options)
        before = fixture.saved()[sid]
        self.assertEqual({key: before[key] for key in options}, options)
        self.assertEqual(fixture.reboot(), 1)
        from tatai.hosts.codex import turns
        with patch.object(turns, 'AppServerBridge') as bridge:
            self.assertEqual(fixture.dispatch_due(), 1)
        bridge.return_value.start.assert_called_once()
        self.assertEqual({key: bridge.call_args.kwargs[key] for key in options}, options)
        self.assertEqual(bridge.call_args.kwargs['model'], '')
        replayed = fixture.saved()[sid]
        self.assertEqual({key: replayed[key] for key in options}, options)


class OperatorPersonalAppOrchestratorTests(CompanyChannelOrchestratorTests):
    # Reuse fake provider configuration, but do not re-run inherited tests.
    def research_role(self):
        item = (self.roles['operator'], '查网页', None, None, None, None, None, {'action_mode': 'research'})
        return orchestrator._route_dynamic_delegation(item, '3-1', '3-1', team_cfg=self.cfg)

    def test_turn_state_read_failure_only_blocks_personal_app_without_changing_permissions(self):
        for role_id in ('2-1', 'operator'):
            role = dict(self.roles[role_id], permission_mode='write')
            with (self.subTest(role_id=role_id),
                  patch.object(teams, 'get_team_session', side_effect=OSError('temporary state read failure')) as state,
                  patch.object(orchestrator, '_company_personal_app_preflight') as app,
                  patch.object(orchestrator, '_record_company_channel_fallback') as ledger,
                  patch.object(orchestrator, '_execute_role_step_once', return_value='ok') as run):
                self.assertEqual(self.execute(role), 'ok')
                executed = run.call_args.args[3]
                self.assertEqual(executed['permission_mode'], 'write')
                self.assertEqual(executed['harness'], 'cli')
                self.assertEqual(executed['model_provider'], 'aiden_gw')
                app.assert_not_called()
                if role_id == 'operator':
                    state.assert_called_once_with('root')
                    ledger.assert_called_once()
                else:
                    state.assert_not_called()
                    ledger.assert_not_called()

    def test_dynamic_research_personal_app_and_offline_cli(self):
        role = self.research_role()
        self.assertEqual((role['permission_mode'], role['archive_mode'], role['session_policy'], role['phase_label']),
                         ('standard', 'read_only', 'reuse_within_turn', '只读调研'))
        for permission in ('write', 'standard', 'read_only'):
            routed = orchestrator._apply_level_and_mode_routing(
                dict(self.roles['operator'], permission_mode=permission), action_mode='research', team_cfg=self.cfg)
            self.assertEqual(routed['permission_mode'], 'read_only' if permission == 'read_only' else 'standard')
        for error in ('', 'App offline', '额度耗尽', 'App 未配置免审批完全访问'):
            with (self.subTest(error=error), patch.object(teams, 'get_team_session', return_value={'state': {}}),
                  patch.object(orchestrator, '_company_personal_app_preflight', return_value=(
                      {'model_provider': 'codex_app', 'codex_profile': '', 'wire_model': role['model']}, error, None)),
                  patch.object(orchestrator, '_record_company_channel_fallback'),
                  patch.object(orchestrator, '_execute_role_step_once', return_value='ok') as run):
                self.assertEqual(self.execute(role), 'ok')
                executed = run.call_args.args[3]
                self.assertEqual(executed['harness'], 'cli' if error else 'app')
                self.assertEqual(executed['permission_mode'], 'standard')
                if error:
                    self.assertEqual(executed['model_provider'], 'aiden_gw')

    def test_research_cli_worker_retains_browser_mcp(self):
        role = self.research_role()
        with (patch.object(teams, 'get_team_session', return_value={'state': {}}),
              patch.object(orchestrator, '_company_personal_app_preflight', return_value=(
                  {'model_provider': 'codex_app', 'wire_model': role['model']}, 'App offline', None)),
              patch.object(orchestrator, '_record_company_channel_fallback'),
              patch.object(orchestrator, '_execute_role_step_once', return_value='ok') as run):
            self.execute(role)
        fallback = run.call_args.args[3]
        with (patch.object(orchestrator, 'check_native_harness_ready') as desktop,
              patch.object(orchestrator, 'AppServerBridge') as cli,
              patch.object(orchestrator.app_server_bridge, 'wait_for_bridge_thread_ready', return_value=True),
              patch.object(orchestrator.app_server_bridge, 'resolve_chrome_devtools_mcp', return_value={'ready': True}) as browser,
              patch.object(orchestrator, 'board_permissions'), patch.object(orchestrator, 'board_approvals'),
              patch.object(orchestrator, 'read_raw_host_transcript', return_value={}),
              patch.object(orchestrator, 'register_followup_intent'),
              patch.object(teams, 'bind_worker_session')):
            cli.return_value.task_id = '01234567-0123-4123-8123-012345678901'
            cli.return_value.start_error = None
            orchestrator._launch_or_resume_codex_worker(self.board, 'root', fallback, '',
                '只查不改', '查网页', [], None, team_cfg=self.cfg, harness_override='cli')
            desktop.assert_not_called()
            browser.assert_called_once()
            self.assertTrue(cli.call_args.kwargs['enable_browser_mcp'])

    def test_blocked_app_goes_directly_to_company_cli_including_workflow(self):
        for changes, turn_read_only, disabled, override in (
            ({'action_mode': 'review'}, False, False, None),
            ({'action_mode': 'plan'}, False, False, None),
            ({'permission_mode': 'read_only'}, False, False, None),
            ({'coordinator_delegate_only': True}, False, False, None),
            ({'review_gate': True}, False, False, None),
            ({'workflow_read_only': True}, False, False, None),
            ({}, True, False, None), ({}, False, True, None), ({}, False, False, 'cli'),
        ):
            for workflow, cooling in ((False, False), (True, True)):
                cfg = dict(self.cfg, channel_policy=dict(self.cfg['channel_policy'],
                    allow_operator_personal_app=not disabled))
                if workflow:
                    cfg['coordinator_role_id'] = 'operator'
                    cfg['entry_role_id'] = 'operator'
                role = dict(self.roles['operator'], **changes)
                with (self.subTest(changes=changes, turn=turn_read_only, disabled=disabled, workflow=workflow),
                      patch.object(teams, 'coordinator_role_id', return_value='operator' if workflow else '3-1'),
                      patch.object(teams, 'get_team_session', return_value={'state': {'turn_read_only': turn_read_only}}),
                      patch.object(orchestrator, '_company_personal_app_preflight') as app,
                      patch.object(orchestrator, '_record_company_channel_fallback') as ledger,
                      patch.object(orchestrator.app_server_bridge, 'resolve_aiden_model_availability',
                                   side_effect=lambda model, **kw: {'available': not (cooling and 'terra' in model),
                                        'reason': 'cooldown' if cooling and 'terra' in model else ''}),
                      patch.object(orchestrator, '_execute_role_step_once', return_value='ok') as run):
                    self.assertEqual(orchestrator._execute_role_step(self.board, 'root', cfg, role, '查网页',
                        harness_override=override, root_req_id='workflow_test' if workflow else 'test'), 'ok')
                    app.assert_not_called()
                    executed = run.call_args.args[3]
                    self.assertEqual(executed['harness'], 'cli')
                    self.assertEqual(executed['model'], 'aiden_gw/aiu-gpt-6.1-sol' if cooling else 'aiden_gw/gpt-6.1-terra')
                    if turn_read_only:
                        self.assertEqual(executed['permission_mode'], 'read_only')
                    ledger.assert_called_once()

    def test_blocked_app_without_valid_fallback_has_clear_pause(self):
        for fallbacks in ([], [{'model': 'openai/gpt-6.1', 'model_provider': 'openai'}],
                          self.roles['operator']['fallback_channels']):
            role = dict(self.roles['operator'], action_mode='review', fallback_channels=fallbacks)
            with (self.subTest(fallbacks=fallbacks), patch.object(teams, 'get_team_session', return_value={'state': {}}),
                  patch.object(orchestrator, '_company_personal_app_preflight') as app,
                  patch.object(orchestrator, '_company_channel_target', return_value=({}, 'CLI missing')) as target,
                  patch.object(orchestrator, '_execute_role_step_once') as run):
                with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught:
                    self.execute(role)
                app.assert_not_called()
                run.assert_not_called()
                self.assertIn('公司 CLI 备用通道', str(caught.exception))
                self.assertNotIn('请指定允许的公司档案或服务商', str(caught.exception))
                for call in target.call_args_list:
                    self.assertFalse(teams.is_operator_personal_app_channel(self.cfg, call.args[1]))

    def test_app_preflight_order_and_recovery(self):
        role = self.roles['operator']
        with (patch.object(orchestrator, 'host_quota_exhausted', return_value=False),
              patch.object(orchestrator, 'codex_app_runs_unattended', return_value=True) as unattended,
              patch.object(orchestrator, 'check_native_harness_ready', return_value=(True, 'ready', {})) as ready):
            channel, error, reset = orchestrator._company_personal_app_preflight(self.board, role)
            self.assertEqual((channel['model_provider'], error, reset), ('codex_app', '', None))
            with patch.object(orchestrator, 'host_quota_exhausted', return_value=True):
                self.assertIn('额度', orchestrator._company_personal_app_preflight(self.board, role)[1])
            unattended.return_value = False
            self.assertIn('免审批', orchestrator._company_personal_app_preflight(self.board, role)[1])
            unattended.return_value = True
            ready.return_value = (False, 'offline', {})
            self.assertIn('离线', orchestrator._company_personal_app_preflight(self.board, role)[1])
            with patch.object(teams, 'get_team_session', return_value={'config': self.cfg}):
                ready.return_value = (True, 'ready', {})
                self.assertTrue(orchestrator._company_pause_ready('root', {'blocked_role_id': 'operator'}, time.time(), board=self.board))
                self.assertFalse(orchestrator._company_pause_ready('root', {'blocked_role_id': 'operator', 'company_recovery_mode': 'manual'}, time.time(), board=self.board))

    def test_app_direct_and_company_fallback_preflight(self):
        app_channel = {'model_provider': 'codex_app', 'codex_profile': '', 'wire_model': 'gpt-6.1-terra'}
        for reason in ('', 'Codex App 离线', 'Codex App 未配置免审批完全访问', '个人 Codex 额度已耗尽'):
            for aiden_cooling in (False, True):
                with (self.subTest(reason=reason, cooling=aiden_cooling),
                      patch.object(orchestrator, '_company_personal_app_preflight', return_value=(app_channel, reason, None)),
                      patch.object(orchestrator.app_server_bridge, 'is_aiden_model_in_cooldown', side_effect=lambda m: aiden_cooling and 'terra' in m),
                      patch.object(orchestrator, '_record_company_channel_fallback') as ledger,
                      patch.object(orchestrator, '_execute_role_step_once', return_value='ok') as run):
                    self.assertEqual(self.execute(self.roles['operator'], resume_attach={'worker_sid': 'app-old'}), 'ok')
                    role, options = run.call_args.args[3], run.call_args.kwargs
                    self.assertEqual(role['harness'], 'app' if not reason else 'cli')
                    self.assertFalse(options['allow_cli_fallback'])
                    if not reason:
                        self.assertEqual(role['model_provider'], '')
                        ledger.assert_not_called()
                    else:
                        self.assertIsNone(options['resume_attach'])
                        self.assertEqual(role['model'], 'aiden_gw/aiu-gpt-6.1-sol' if aiden_cooling else 'aiden_gw/gpt-6.1-terra')
                        ledger.assert_called_once()
        with (patch.object(orchestrator, '_company_personal_app_preflight') as preflight,
              patch.object(orchestrator, '_execute_role_step_once', return_value='ok') as run):
            self.execute(self.roles['operator'], harness_override='cli')
            preflight.assert_not_called()
            self.assertEqual(run.call_args.args[3]['model_provider'], 'aiden_gw')

    def test_runtime_fallback_progress_and_quota(self):
        channel = {'model_provider': 'codex_app', 'codex_profile': '', 'wire_model': 'gpt-6.1-terra'}
        clean = dict(state='clean', actions=[], handoff_prefix='', ambiguous_detail='')
        for error in (BridgeError('app disconnected'),
                      NativeUnavailable('本机伴随连接尚未就绪，消息未发送，等待自动重连'),
                      RuntimeError('无法核对 Codex App 原会话状态，消息未发送；等待原会话连接'),
                      RuntimeError('等待 Codex App 伴随连接，消息未发送'),
                      RuntimeError('当前角色长时间无响应（已超时）'),
                      RuntimeError('当前角色执行超时'),
                      orchestrator._HarnessUnavailablePause(
                role=self.roles['operator'], host='codex', reason='App offline'), RuntimeError('usage limit reached')):
            with (self.subTest(error=error), patch.object(orchestrator, '_company_personal_app_preflight', return_value=(channel, '', None)),
                  patch.object(orchestrator, '_classify_company_fallback_progress', return_value=clean),
                  patch.object(orchestrator, 'mark_host_quota_exhausted', return_value=time.time()+3600) as quota,
                  patch.object(orchestrator, '_record_company_channel_fallback'),
                  patch.object(orchestrator, '_execute_role_step_once', side_effect=[error, 'ok']) as run):
                self.assertEqual(self.execute(self.roles['operator']), 'ok')
                self.assertEqual([c.args[3]['harness'] for c in run.call_args_list], ['app', 'cli'])
                self.assertEqual(run.call_args.args[3]['model_provider'], 'aiden_gw')
                if 'usage' in str(error):
                    quota.assert_called_once()
        verified = dict(clean, state='verified_resume', handoff_prefix='已核验只读动作')
        with (patch.object(orchestrator, '_company_personal_app_preflight', return_value=(channel, '', None)),
              patch.object(orchestrator, '_classify_company_fallback_progress', side_effect=[verified, clean]),
              patch.object(orchestrator, '_record_company_channel_fallback'),
              patch.object(orchestrator, '_execute_role_step_once', side_effect=[BridgeError('offline'), RuntimeError('HTTP 503 bad gateway'), 'ok']) as run):
            self.assertEqual(self.execute(self.roles['operator']), 'ok')
            self.assertEqual(run.call_args.args[3]['model'], 'aiden_gw/aiu-gpt-6.1-sol')
            self.assertIn('已核验只读动作', run.call_args.args[4])
        with (patch.object(orchestrator, '_company_personal_app_preflight', return_value=(channel, '', None)),
              patch.object(orchestrator, '_classify_company_fallback_progress', return_value=dict(clean, state='ambiguous_external_write')),
              patch.object(orchestrator, '_execute_role_step_once', side_effect=BridgeError('offline')) as run):
            with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught:
                self.execute(self.roles['operator'])
            self.assertEqual(caught.exception.recovery_mode, 'manual')
            run.assert_called_once()

    def test_all_preflight_channels_fail_then_app_restores(self):
        channel = {'model_provider': 'codex_app', 'codex_profile': '', 'wire_model': 'gpt-6.1-terra'}
        with (patch.object(orchestrator, '_company_personal_app_preflight', return_value=(channel, 'offline', None)) as app,
              patch.object(orchestrator, '_company_channel_target', return_value=({}, 'CLI missing')),
              patch.object(orchestrator, '_execute_role_step_once') as run,
              patch.object(teams, 'get_team_session', return_value={'config': self.cfg})):
            with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught:
                self.execute(self.roles['operator'])
            self.assertEqual(caught.exception.pause_kind, 'company_channel')
            self.assertFalse(caught.exception.can_fallback_cli)
            run.assert_not_called()
            cp = {'blocked_role_id': 'operator', 'company_recovery_mode': 'preflight'}
            self.assertFalse(orchestrator._company_pause_ready('root', cp, time.time(), board=self.board))
            app.return_value = channel, '', None
            self.assertTrue(orchestrator._company_pause_ready('root', cp, time.time(), board=self.board))

    def test_worker_cannot_launch_personal_cli_even_with_override(self):
        for override in ('cli', 'app'):
            with (self.subTest(override=override), patch.object(orchestrator, 'codex_app_runs_unattended', return_value=False),
                  patch.object(orchestrator, 'AppServerBridge') as cli):
                with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught:
                    orchestrator._launch_or_resume_codex_worker(self.board, 'root', self.roles['operator'], '', '任务', '任务', [], None,
                                                               team_cfg=self.cfg, harness_override=override)
                self.assertFalse(caught.exception.can_fallback_cli)
                cli.assert_not_called()
        app_binding = orchestrator._resolve_codex_bucket_binding('operator', self.roles['operator'], 'gpt-6.1-terra', {}, is_coordinator=False, is_workflow_actor=False)
        aiden = orchestrator._company_role_candidates(self.cfg, self.roles['operator'])[1]
        cli_binding = orchestrator._resolve_codex_bucket_binding('operator', aiden, aiden['model'], {}, is_coordinator=False, is_workflow_actor=False)
        self.assertNotEqual(app_binding, cli_binding)

    def test_app_worker_no_cli_browser_mcp(self):
        with (patch.object(orchestrator, 'codex_app_runs_unattended', return_value=True),
              patch.object(orchestrator, 'check_native_harness_ready', return_value=(True, 'ready', {})),
              patch.object(orchestrator, '_normalize_codex_model_effort', return_value=('gpt-6.1-terra', 'medium')),
              patch.object(orchestrator, 'start_named_thread', return_value={'id': '01234567-0123-4123-8123-012345678901', 'path': ''}),
              patch.object(orchestrator, 'AppNativeBridge') as app,
              patch.object(orchestrator, 'AppServerBridge') as cli,
              patch.object(orchestrator.app_server_bridge, 'resolve_chrome_devtools_mcp') as browser,
              patch.object(teams, 'bind_worker_session'), patch.object(orchestrator, 'register_followup_intent')):
            self.board.rollout_paths = {}
            result = orchestrator._launch_or_resume_codex_worker(self.board, 'root', self.roles['operator'], '', '任务', '任务', [], None,
                                                               team_cfg=self.cfg, harness_override='app')
            self.assertEqual(result[2], 'app')
            app.assert_called_once()
            cli.assert_not_called()
            browser.assert_not_called()
            self.assertNotIn('<tower-cli-browser-tools>', app.call_args.args[1])

    def test_private_app_offline_and_quota_use_aiden_cli(self):
        cfg = next(p for p in teams.load_default_team_catalog()['presets'] if p['id'] == 'tiered-dev')
        role = next(r for r in cfg['roles'] if r['id'] == 'operator')
        for exhausted in (False, True):
            with (self.subTest(quota=exhausted), patch.object(orchestrator, 'host_quota_exhausted', return_value=exhausted),
                  patch.object(orchestrator.app_server_bridge, 'resolve_aiden_model_availability', return_value={'available': True}),
                  patch.object(orchestrator, '_classify_company_fallback_progress', return_value={'state': 'clean'}),
                  patch.object(orchestrator, '_record_personal_app_cli_fallback'),
                  patch.object(orchestrator, '_execute_role_step_once', side_effect=(['ok'] if exhausted else [
                      orchestrator._HarnessUnavailablePause(role=role, host='codex', reason='offline'), 'ok'])) as run):
                self.assertEqual(orchestrator._execute_role_step(self.board, 'root', cfg, role, '任务'), 'ok')
                self.assertEqual(run.call_args.args[3]['model_provider'], 'aiden_gw')
                self.assertEqual(run.call_args.kwargs['harness_override'], 'cli')
                self.assertEqual(orchestrator._required_native_hosts_for_checkpoint(cfg, {'dynamic_resume_role_id': 'operator'}), [])
        with (patch.object(orchestrator.app_server_bridge, 'resolve_aiden_model_availability', return_value={'available': True}),
              patch.object(orchestrator, '_classify_company_fallback_progress', return_value={'state': 'clean'}),
              patch.object(orchestrator, 'mark_host_quota_exhausted') as mark,
              patch.object(orchestrator, '_record_personal_app_cli_fallback'),
              patch.object(orchestrator, '_execute_role_step_once', side_effect=[RuntimeError('usage limit reached'), 'ok']) as run):
            self.assertEqual(orchestrator._execute_role_step(self.board, 'root', cfg, role, '任务'), 'ok')
            mark.assert_called_once()
            self.assertEqual(run.call_args.args[3]['harness'], 'cli')


    def test_app_transcript_unknown_and_computer_writes_pause(self):
        role = self.roles['operator']
        for transcript in ({}, {'messages': [{'type': 'tool_call', 'name': 'mcp__cua_repl__js',
                                             'arguments': {'code': 'await tab.click()'}, 'output': 'ok'}]}):
            with self.subTest(transcript=transcript), patch.object(orchestrator, 'read_raw_host_transcript', return_value=transcript):
                self.assertEqual(orchestrator._classify_company_fallback_progress(self.board, 'app-worker', 0, role, '')['state'],
                                 'ambiguous_external_write')
        with patch.object(orchestrator, 'read_raw_host_transcript', side_effect=OSError('missing')):
            self.assertEqual(orchestrator._classify_company_fallback_progress(self.board, 'app-worker', 0, role, '')['state'],
                             'ambiguous_external_write')
        orchestrator._quota_exhausted_until['codex'] = time.time() + 3600
        self.addCleanup(orchestrator._quota_exhausted_until.pop, 'codex', None)
        with patch.object(orchestrator.app_server_bridge, 'clear_aiden_model_cooldown', return_value=False):
            self.assertTrue(orchestrator._clear_company_checkpoint_aiden_cooldown(self.cfg, {'blocked_role_id': 'operator'}))
            self.assertFalse(orchestrator.host_quota_exhausted('codex'))

    def test_manual_private_and_last_cli_state_c_never_auto_resume(self):
        cfg = next(p for p in teams.load_default_team_catalog()['presets'] if p['id'] == 'tiered-dev')
        role = next(r for r in cfg['roles'] if r['id'] == 'operator')
        pause = orchestrator._HarnessUnavailablePause(role=role, host='codex', reason='外部写待核验',
                                                      can_fallback_cli=False, recovery_mode='manual')
        with (patch.object(teams, 'update_team_state') as save, patch.object(teams, 'list_ledger_entries', return_value=[]),
              patch.object(teams, 'append_ledger_entry'), patch.object(orchestrator, 'start_team_turn') as start):
            orchestrator._record_harness_pause_checkpoint(self.board, 'root', pause)
            cp = save.call_args.kwargs['checkpoint']
            self.assertEqual(cp['recovery_mode'], 'manual')
            self.assertFalse(orchestrator._is_auto_resumable({'status': 'paused_checkpoint', 'checkpoint': cp}, time.time()))
            self.assertEqual(orchestrator._poll_native_resume(self.board, {'root': cp}, set()), set())
            start.assert_not_called()
        ark = dict(orchestrator._company_role_candidates(self.cfg, self.roles['operator'])[2], fallback_channels=[])
        with (patch.object(orchestrator, '_classify_company_fallback_progress', return_value={'state': 'ambiguous_external_write'}),
              patch.object(orchestrator, '_execute_role_step_once', side_effect=RuntimeError('HTTP 503 bad gateway'))):
            with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught:
                self.execute(ark)
            self.assertEqual(caught.exception.recovery_mode, 'manual')
        with (patch.object(teams, 'get_team_session', return_value={'config': self.cfg}),
              patch.object(orchestrator, '_company_personal_app_preflight', return_value=({}, '', None))):
            self.assertFalse(orchestrator._company_pause_ready('root', {'blocked_role_id': 'operator',
                'company_recovery_mode': caught.exception.recovery_mode}, time.time(), board=self.board))


    def test_unknown_app_delivery_does_not_replay_even_with_empty_transcript(self):
        app_channel = {'model_provider': 'codex_app', 'codex_profile': '', 'wire_model': 'gpt-6.1-terra'}
        private = next(p for p in teams.load_default_team_catalog()['presets'] if p['id'] == 'tiered-dev')
        for cfg in (self.cfg, private):
            role = next(r for r in cfg['roles'] if r['id'] == 'operator')
            for message in ('伴随进程响应超时；消息是否送达尚无法确认，请先在 Codex App 检查',
                            '伴随进程连接失败或回执无效；请在 Codex App 检查消息是否送达',
                            'HTTP 503 gateway timeout；消息是否送达请在 Codex App 检查，避免重复发送',
                            'Codex App 已接收请求，但尚未看到对应回合；请在 App 中检查，避免重复发送',
                            '原会话记录已截断，无法安全核对本轮状态；未重新发送'):
                with (self.subTest(cfg=cfg['id'], error=message),
                      patch.object(orchestrator, '_company_personal_app_preflight', return_value=(app_channel, '', None)),
                      patch.object(orchestrator, 'read_raw_host_transcript', return_value={'messages': []}),
                      patch.object(orchestrator, '_execute_role_step_once', side_effect=RuntimeError(message)) as run):
                    with self.assertRaises(orchestrator._HarnessUnavailablePause) as caught:
                        orchestrator._execute_role_step(self.board, 'root', cfg, role, '任务')
                    self.assertEqual(caught.exception.recovery_mode, 'manual')
                    run.assert_called_once()



# TestCase inheritance is only for the fake setup helpers, not duplicate regressions.
for _name in list(CompanyChannelOrchestratorTests.__dict__):
    if _name.startswith('test_') and _name not in OperatorPersonalAppOrchestratorTests.__dict__:
        setattr(OperatorPersonalAppOrchestratorTests, _name, None)


class AidenCompanyPreflightTests(CompanyChannelOrchestratorTests):
    def test_personal_app_cli_candidate_skips_disabled_targets_before_discovery(self):
        primary = dict(self.roles['operator'], model='gpt-6.1-terra', model_provider='', codex_profile='')
        legal = dict(model='aiden_gw/aiu-gpt-6.1-sol', model_provider='aiden_gw', codex_profile='')
        for fields in ({'model': 'aiden_gw/agentplan/gpt-6.1-sol'},
                       {'model': 'ark-connector/gpt-6.1-sol'},
                       {'model': 'gpt-6.1-sol', 'model_provider': 'arkcli-agent-plan'},
                       {'model': 'gpt-6.1-sol', 'codex_profile': 'ark-connector'}):
            disabled = dict(model='gpt-6.1-sol', model_provider='', codex_profile='')
            disabled.update(fields)
            role = dict(primary, fallback_channels=[disabled, legal])
            with (self.subTest(fields=fields),
                  patch.object(orchestrator, '_is_codex_cli_available', return_value=True),
                  patch.object(orchestrator.app_server_bridge, 'resolve_codex_launch_channel') as discover,
                  patch.object(orchestrator.app_server_bridge, 'resolve_aiden_model_availability',
                               return_value={'available': True}) as probe):
                selected = orchestrator._personal_codex_cli_candidate(role)
                self.assertEqual(selected['model'], legal['model'])
                self.assertEqual(selected['model_provider'], 'aiden_gw')
                self.assertEqual(selected['harness'], 'cli')
                self.assertEqual(selected['id'], primary['id'])
                probe.assert_called_once_with(legal['model'])
                discover.assert_not_called()

    def test_non_neon_preflight_failures_switch_to_aiu_without_personal_channel(self):
        for reason in ('cooldown', 'low_quota', 'model_missing', 'aiden_gw_unavailable',
                       'no_aiden_gw', 'agentplan_disabled'):
            with self.subTest(reason=reason):
                def availability(model, **kwargs):
                    return {'available': model == 'aiden_gw/aiu-gpt-6.1-sol', 'reason': reason}
                with patch.object(orchestrator.app_server_bridge, 'resolve_aiden_model_availability',
                                  side_effect=availability) as probe, \
                     patch.object(orchestrator, '_execute_role_step_once', return_value='ok') as run, \
                     patch.object(orchestrator, '_record_company_channel_fallback') as record:
                    self.assertEqual(self.execute(self.roles['2-1']), 'ok')
                    self.assertEqual(run.call_args.args[3]['model'], 'aiden_gw/aiu-gpt-6.1-sol')
                    self.assertEqual(run.call_args.args[3]['model_provider'], 'aiden_gw')
                    self.assertEqual(probe.call_args.kwargs, {'ensure_running': True})
                    record.assert_called_once()

    def test_agentplan_is_rejected_before_discovery(self):
        role = dict(self.roles['2-1'], model='aiden_gw/agentplan/gpt-6.1-sol')
        with patch.object(orchestrator.app_server_bridge, 'resolve_codex_launch_channel') as discover:
            _, error = orchestrator._company_channel_target(self.cfg, role)
        self.assertIn('Agent Plan', error)
        discover.assert_not_called()

for _name in list(vars(CompanyChannelOrchestratorTests)):
    if _name.startswith('test_'):
        setattr(AidenCompanyPreflightTests, _name, None)
