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


class CompanyChannelOrchestratorTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'CODEX_HOME': str(home)}))
        (home / 'config.toml').write_text(
            '[model_providers.aiden_gw]\nbase_url = "http://127.0.0.1:24336/v1"\n'
            '[model_providers.volcengine-coding-plan]\nbase_url = "https://ark.example/v3"\n',
            encoding='utf-8',
        )
        (home / 'ark-coding-plan.config.toml').write_text(
            'model_provider = "volcengine-coding-plan"\nmodel = "ark-code-latest"\n', encoding='utf-8',
        )
        catalog = Path(teams.__file__).with_name('default_team_catalog.json')
        self.cfg = next(p for p in json.loads(catalog.read_text(encoding='utf-8'))['presets']
                        if p['id'] == 'tiered-dev-company')
        self.roles = {role['id']: role for role in teams.active_roles(self.cfg)}
        self.board = SimpleNamespace(
            lock=threading.RLock(), sessions={}, followups={}, bump_event_seq=Mock(), update_followup=Mock(),
        )
        self.enterContext(patch.object(orchestrator, '_is_codex_cli_available', return_value=True))
        self.gateway = self.enterContext(patch.object(
            orchestrator.app_server_bridge, 'resolve_aiden_gemini_route', return_value={'available': True},
        ))
        self.fallback = self.enterContext(patch.object(orchestrator, '_fallback_aiden_gemini_role'))
        self.quota_fallback = self.enterContext(patch.object(orchestrator, '_quota_fallback_role'))
        self.readonly_fallback = self.enterContext(patch.object(orchestrator, '_build_readonly_codex_failover_role'))
        self.addCleanup(self.fallback.assert_not_called)
        self.addCleanup(self.quota_fallback.assert_not_called)
        self.addCleanup(self.readonly_fallback.assert_not_called)

    def execute(self, role, **kwargs):
        return orchestrator._execute_role_step(self.board, 'root', self.cfg, role, '验证', **kwargs)

    def test_role_channels_pass_to_execution_and_operator_forces_cli(self):
        for role_id in ('3-1', '2-2', '2-1', 'operator'):
            with self.subTest(role=role_id), patch.object(orchestrator, '_execute_role_attempt') as attempt:
                self.execute(dict(self.roles[role_id], harness='app'), harness_override='app')
                role = attempt.call_args.args[3]
                self.assertEqual((role['host'], role['harness']), ('codex', 'cli'))
                self.assertEqual(attempt.call_args.kwargs['harness_override'], 'cli')
                if role_id == '3-1':
                    self.assertEqual(role['model_provider'], 'aiden_gw')
                else:
                    self.assertEqual((role['codex_profile'], role['model']), ('ark-coding-plan', ''))

    def test_worker_bridge_uses_profile_for_creation_and_followup(self):
        worker_sid = 'test-worker'
        for role_id in ('3-1', '2-2', '2-1', 'operator'):
            role = dict(self.roles[role_id], harness='app')
            with (
                self.subTest(role=role_id),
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
                    if role_id == '3-1':
                        self.assertEqual(opts['model_provider'], 'aiden_gw')
                    else:
                        self.assertEqual((opts['codex_profile'], opts['model']), ('ark-coding-plan', ''))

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
        ark = self.roles['2-1']
        for role, error in (
            (self.roles['3-1'], RuntimeError('HTTP 429 quota expired')),
            (ark, RuntimeError('HTTP 429 rate limit')),
            (ark, RuntimeError('Codex failed')),
            (ark, RuntimeError('misalignment_policy_violation')),
            (ark, orchestrator._ReadonlyCodexFailover(ark, 'readonly transport unavailable')),
        ):
            with self.subTest(role=role['id'], error=error), patch.object(
                orchestrator, '_execute_role_attempt', side_effect=error,
            ) as attempt:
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
            dict(self.roles['2-1'], codex_profile='', model='gemini-4-neon'),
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
            self.assertEqual(start.call_args.kwargs['harness_override'], 'cli')
            desktop.assert_not_called()

    def test_company_research_and_worker_bucket_isolation(self):
        role = self.roles['2-2']
        cfg = dict(self.cfg, research_route={'mode': 'custom', 'host': 'antigravity', 'model': 'gemini-4-neon'})
        routed = orchestrator._apply_level_and_mode_routing(role, action_mode='research', team_cfg=cfg)
        routed = orchestrator._apply_aiden_61_dynamic_route(routed, action='research', team_cfg=cfg)
        self.assertEqual((routed['host'], routed['harness'], routed['codex_profile']), ('codex', 'cli', 'ark-coding-plan'))
        catalog = Mock()
        self.assertEqual(orchestrator._normalize_codex_model_effort(catalog, '', 'high', role=role), ('', 'high'))
        self.assertEqual(orchestrator._normalize_codex_model_effort(catalog, 'custom/name', 'high', role=role),
                         ('custom/name', 'high'))
        catalog.available_models.assert_not_called()
        variants = [role, dict(role, codex_profile='another'), dict(role, codex_profile='', model_provider='aiden_gw')]
        buckets = {orchestrator._resolve_codex_bucket_binding(
            '2-2', variant, '', {}, is_coordinator=True, is_workflow_actor=False,
        ) for variant in variants}
        self.assertEqual(len(buckets), len(variants))
        self.assertNotIn('2-2', buckets)
        self.assertFalse(orchestrator._try_attach_inflight_worker(
            self.board, 'root', role, {'worker_sid': 'old', 'host': 'codex', 'harness': 'app', 'app_model': ''}, None,
        )[-1])

    def test_ordinary_team_keeps_legacy_routing(self):
        cfg = teams.tiered_dev_preset()
        role = next(r for r in teams.active_roles(cfg) if r['id'] == '3-1')
        with (
            patch.object(orchestrator, '_apply_aiden_gemini_override', return_value=role) as legacy_route,
            patch.object(orchestrator, '_execute_role_attempt') as attempt,
        ):
            orchestrator._execute_role_step(self.board, 'root', cfg, role, '验证')
        legacy_route.assert_called_once()
        self.assertEqual(attempt.call_args.args[3], role)


class CodexCompanyRestartTests(unittest.TestCase):
    def test_restart_reloads_and_dispatches_the_persisted_codex_channel(self):
        from tests import test_cli_restart_auto_resume

        fixture = test_cli_restart_auto_resume.CliRestartResumeTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        sid = fixture.add_session('codex')
        options = {'model_provider': 'volcengine-coding-plan', 'codex_profile': 'ark-coding-plan'}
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
