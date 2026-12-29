"""Tests for Aiden 6.1 routing, wire-model command building, and runtime failover in final_gate."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import app_server_bridge
from tatai.core import final_gate, teams


def _passing_verdict():
    return dict(verdict='PASS', summary='各项通过', hard_issues=[], advisory_notes=[])


def _codex_light_cfg(model=''):
    cfg = teams.daily_dev_preset()
    cfg['final_gate'] = {'enabled': True, 'host': 'codex', 'model': model, 'effort': 'medium'}
    return cfg


class FinalGateAiden61FallbackTests(unittest.TestCase):
    def setUp(self):
        app_server_bridge.clear_aiden_model_cooldowns()
        self.addCleanup(app_server_bridge.clear_aiden_model_cooldowns)

    def test_process_error_preserves_redacted_key_stderr_line(self):
        exc = final_gate.GateProcessError(
            '审查命令退出码 1',
            stderr_tail='starting\nHTTP 429 daily quota exhausted token=private-value\ncleanup complete',
            stdout_tail='unrelated stdout',
        )
        self.assertTrue(str(exc).startswith('审查命令退出码 1'))
        self.assertIn('daily quota exhausted', str(exc))
        self.assertNotIn('private-value', str(exc))
        target = {'host': 'codex', 'model': 'aiden_gw/gpt-6.1-sol', 'model_provider': 'aiden_gw'}
        with patch.object(app_server_bridge, 'mark_aiden_model_exhausted') as mark:
            self.assertTrue(final_gate._mark_aiden_company_exhausted(target, exc))
        reason = mark.call_args.kwargs['reason']
        self.assertIn('daily quota exhausted', reason)
        self.assertNotIn('private-value', reason)

    def test_process_error_falls_back_to_stdout_and_bounds_summary(self):
        exc = final_gate.GateProcessError('审查命令退出码 2', stderr_tail='  ',
                                          stdout_tail='authentication failed Authorization: Bearer private-value')
        self.assertIn('authentication failed', str(exc))
        self.assertNotIn('private-value', str(exc))
        long_exc = final_gate.GateProcessError('审查命令退出码 1', stderr_tail='error: ' + 'x ' * 2000)
        self.assertLess(len(str(long_exc)), 280)
        self.assertEqual(str(final_gate.GateProcessError('审查命令退出码 1')), '审查命令退出码 1')

    def test_real_process_failure_retains_stderr_summary(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(final_gate.GateProcessError) as caught:
            final_gate._run_process(
                [sys.executable, '-B', '-c', 'import sys;sys.stderr.write("HTTP 401 authentication failed\\n");sys.exit(1)'],
                cwd=tmp, env=None, prompt='', timeout=5, stop_event=None,
            )
        self.assertTrue(str(caught.exception).startswith('审查命令退出码 1'))
        self.assertIn('HTTP 401 authentication failed', str(caught.exception))

    def test_communicate_process_failure_retains_stderr_summary(self):
        proc = Mock(returncode=1)
        proc.communicate.return_value = ('', 'network error: connection refused')
        with self.assertRaises(final_gate.GateProcessError) as caught:
            final_gate._communicate_process(
                proc, ['mock-codex'], '', timeout=5, started=final_gate.time.monotonic(), stop_event=None,
            )
        self.assertIn('network error: connection refused', str(caught.exception))
        self.assertTrue(str(caught.exception).startswith('审查命令退出码 1'))

    def test_company_evaluate_passes_key_stderr_before_diagnostic_prefix(self):
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')
        target = {'host': 'codex', 'model': 'aiden_gw/gpt-6.1-sol', 'model_provider': 'aiden_gw'}
        exc = final_gate.GateProcessError(
            '审查命令退出码 1', stderr_tail='routine output ' * 50 + '\nHTTP 429 daily quota exhausted',
        )
        with patch.object(final_gate, 'run_readonly_structured_call', side_effect=exc), \
             patch.object(app_server_bridge, 'mark_aiden_model_exhausted') as mark:
            result = final_gate.evaluate(target, '', team_cfg=cfg, user_goal='核对', items=[], receipts=[],
                                         workspace_status=[], draft='')
        self.assertEqual(result['verdict'], 'ERROR')
        self.assertIn('daily quota exhausted', mark.call_args.kwargs['reason'])
        self.assertTrue(mark.call_args.kwargs['reason'].startswith('审查命令退出码 1'))

    def test_resolve_gate_target_routing(self):
        cfg = _codex_light_cfg()
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:8787/v1'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids',
                          return_value=frozenset({'gpt-6.1-sol', 'team-gpt-6.1'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0):
            full_target = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='full')
            self.assertEqual((full_target['gate_tier'], full_target['effort']), ('light', 'low'))
            self.assertEqual(full_target['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(full_target['model_provider'], 'aiden_gw')
            enabled_full = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='full', allow_aiden_full=True)
            self.assertEqual(enabled_full['gate_tier'], 'light')
            self.assertEqual(enabled_full['model'], 'aiden_gw/gpt-6.1-sol')

            # light tier with healthy Aiden routes to primary aiden_gw/gpt-6.1-sol
            light_primary = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
            self.assertEqual(light_primary['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(light_primary['model_provider'], 'aiden_gw')
            self.assertEqual(light_primary['aiden_route_tier'], 'aiden_primary')
            self.assertNotIn('aiden_fallback_from', light_primary)

            # primary in cooldown -> routes to aiden_gw/team-gpt-6.1
            app_server_bridge.mark_aiden_model_cooldown('aiden_gw/gpt-6.1-sol', reason='429')
            light_cooldown = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
            self.assertEqual(light_cooldown['model'], 'aiden_gw/team-gpt-6.1')
            self.assertEqual(light_cooldown['model_provider'], 'aiden_gw')
            self.assertEqual(light_cooldown['aiden_route_tier'], 'aiden_fallback')
            self.assertEqual(light_cooldown['aiden_fallback_from'], 'aiden_gw/gpt-6.1-sol')

            # primary low quota (when not in cooldown) -> routes to aiden_gw/team-gpt-6.1
            app_server_bridge.clear_aiden_model_cooldowns()
            with patch.object(
                app_server_bridge, '_aiden_model_quota_available_percent',
                side_effect=lambda _url, wire: 1.0 if wire == 'gpt-6.1-sol' else 50.0,
            ):
                light_low_quota = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
            self.assertEqual(light_low_quota['model'], 'aiden_gw/team-gpt-6.1')
            self.assertEqual(light_low_quota['model_provider'], 'aiden_gw')
            self.assertEqual(light_low_quota['aiden_route_tier'], 'aiden_fallback')

            # explicit user final_gate.model respects user's model
            custom_cfg = _codex_light_cfg(model='gpt-5.4')
            custom_target = final_gate.resolve_gate_target(custom_cfg, '/unused', gate_mode='light')
            self.assertEqual(custom_target['model'], 'gpt-5.4')
            self.assertNotIn('model_provider', custom_target)

        # no Aiden Gateway -> gpt-6.2-sol with no extra keys
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None):
            no_aiden = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
        self.assertEqual(no_aiden['model'], 'gpt-6.2-sol')
        self.assertNotIn('model_provider', no_aiden)
        self.assertNotIn('aiden_route_tier', no_aiden)
        self.assertNotIn('aiden_fallback_from', no_aiden)

    def test_gate_command_strips_aiden_prefix_and_sets_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            with patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
                 patch.object(final_gate, '_supported_codex_features', return_value=frozenset()), \
                 patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:8787/v1'), \
                 patch.object(app_server_bridge, '_ensure_aiden_gateway_running', return_value=True):
                aiden_target = {
                    'host': 'codex', 'harness': 'cli', 'model': 'aiden_gw/gpt-6.1-sol',
                    'effort': 'low', 'gate_tier': 'light', 'model_provider': 'aiden_gw',
                }
                cmd_aiden, _, _ = final_gate._gate_command(aiden_target, tmp, temp, '审核')
                self.assertEqual(cmd_aiden[cmd_aiden.index('-m') + 1], 'gpt-6.1-sol')
                self.assertIn('model_provider="aiden_gw"', cmd_aiden)
                self.assertNotIn('--ignore-user-config', cmd_aiden)

                official_target = {
                    'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol',
                    'effort': 'low', 'gate_tier': 'light',
                }
                cmd_official, _, _ = final_gate._gate_command(official_target, tmp, temp, '审核')
                self.assertEqual(cmd_official[cmd_official.index('-m') + 1], 'gpt-6.2-sol')
                self.assertIn('--ignore-user-config', cmd_official)
                self.assertNotIn('model_provider="aiden_gw"', cmd_official)

    def test_evaluate_failover_primary_429_to_aiu_gpt_61(self):
        cfg = _codex_light_cfg()
        args = dict(user_goal='轻量验证', items=[], receipts=[], workspace_status=[], draft='已完成')
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:8787/v1'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids',
                          return_value=frozenset({'gpt-6.1-sol', 'aiu-gpt-6.1-sol', 'team-gpt-6.1'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0), \
             patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(app_server_bridge, '_ensure_aiden_gateway_running', return_value=True), \
             patch.object(final_gate, '_supported_codex_features', return_value=frozenset()):
            target = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
            seen_models = []

            def fake_run(cmd, *, cwd, env, prompt, timeout, stop_event):
                wire_model = cmd[cmd.index('-m') + 1]
                seen_models.append((wire_model, 'model_provider="aiden_gw"' in cmd))
                if len(seen_models) == 1:
                    raise final_gate.GateProcessError('审查命令退出码 1', stderr_tail='HTTP 429 queued')
                out_path = Path(cmd[cmd.index('-o') + 1])
                out_path.write_text(json.dumps(_passing_verdict()), encoding='utf-8')
                return ''

            diagnostics = {}
            with patch.object(final_gate, '_run_process', side_effect=fake_run):
                result = final_gate.evaluate(target, '', diagnostics=diagnostics, **args)

        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(seen_models, [('gpt-6.1-sol', True), ('aiu-gpt-6.1-sol', True)])
        self.assertTrue(diagnostics['fallback_used'])
        self.assertEqual(diagnostics['model'], 'aiden_gw/aiu-gpt-6.1-sol')
        self.assertEqual(diagnostics['model_provider'], 'aiden_gw')
        self.assertEqual(diagnostics['aiden_route_tier'], 'aiden_fallback')
        self.assertEqual(diagnostics['aiden_fallback_from'], 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(diagnostics['attempt_count'], 2)
        self.assertTrue(app_server_bridge.is_aiden_model_in_cooldown('aiden_gw/gpt-6.1-sol'))

    def test_evaluate_failover_both_aiden_fail_degrades_to_official_62(self):
        cfg = _codex_light_cfg()
        args = dict(user_goal='轻量验证', items=[], receipts=[], workspace_status=[], draft='已完成')
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:8787/v1'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids',
                          return_value=frozenset({'gpt-6.1-sol', 'team-gpt-6.1'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0), \
             patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(app_server_bridge, '_ensure_aiden_gateway_running', return_value=True), \
             patch.object(final_gate, '_supported_codex_features', return_value=frozenset()):
            target = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
            seen = []

            def fake_run(cmd, *, cwd, env, prompt, timeout, stop_event):
                wire_model = cmd[cmd.index('-m') + 1]
                seen.append((wire_model, 'model_provider="aiden_gw"' in cmd, '--ignore-user-config' in cmd))
                if len(seen) == 1:
                    raise final_gate.GateProcessError('审查命令退出码 1', stderr_tail='request queued on gateway')
                if len(seen) == 2:
                    raise final_gate.GateProcessError('审查命令退出码 1', stderr_tail='503 Service Unavailable')
                out_path = Path(cmd[cmd.index('-o') + 1])
                out_path.write_text(json.dumps(_passing_verdict()), encoding='utf-8')
                return ''

            diagnostics = {}
            with patch.object(final_gate, '_run_process', side_effect=fake_run):
                result = final_gate.evaluate(target, '', diagnostics=diagnostics, **args)

        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(seen, [
            ('gpt-6.1-sol', True, False),
            ('team-gpt-6.1', True, False),
            ('gpt-6.2-sol', False, True),
        ])
        self.assertTrue(diagnostics['fallback_used'])
        self.assertEqual(diagnostics['model'], 'gpt-6.2-sol')
        self.assertIsNone(diagnostics['model_provider'])
        self.assertEqual(diagnostics['aiden_route_tier'], 'official')
        self.assertEqual(diagnostics['aiden_fallback_from'], 'aiden_gw/team-gpt-6.1')
        self.assertEqual(diagnostics['attempt_count'], 3)

    def test_evaluate_timeout_on_aiden_primary_degrades_to_team_gpt_61(self):
        cfg = _codex_light_cfg()
        args = dict(user_goal='轻量验证', items=[], receipts=[], workspace_status=[], draft='已完成')
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:8787/v1'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids',
                          return_value=frozenset({'gpt-6.1-sol', 'team-gpt-6.1'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0), \
             patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(app_server_bridge, '_ensure_aiden_gateway_running', return_value=True), \
             patch.object(final_gate, '_supported_codex_features', return_value=frozenset()):
            target = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')
            seen_models = []

            def fake_run(cmd, *, cwd, env, prompt, timeout, stop_event):
                wire_model = cmd[cmd.index('-m') + 1]
                seen_models.append(wire_model)
                if len(seen_models) == 1:
                    raise final_gate.GateTimeoutError('codex', 90, stderr_tail='slow gateway')
                out_path = Path(cmd[cmd.index('-o') + 1])
                out_path.write_text(json.dumps(_passing_verdict()), encoding='utf-8')
                return ''

            diagnostics = {}
            with patch.object(final_gate, '_run_process', side_effect=fake_run):
                result = final_gate.evaluate(target, '', diagnostics=diagnostics, **args)

        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(seen_models, ['gpt-6.1-sol', 'team-gpt-6.1'])
        self.assertTrue(diagnostics['timed_out'])
        self.assertTrue(diagnostics['fallback_used'])
        self.assertEqual(diagnostics['model'], 'aiden_gw/team-gpt-6.1')
        self.assertEqual(diagnostics['aiden_fallback_from'], 'aiden_gw/gpt-6.1-sol')
        self.assertTrue(app_server_bridge.is_aiden_model_in_cooldown('aiden_gw/gpt-6.1-sol'))

    def test_evaluate_non_gateway_error_does_not_spin(self):
        cfg = _codex_light_cfg()
        args = dict(user_goal='轻量验证', items=[], receipts=[], workspace_status=[], draft='已完成')
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:8787/v1'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids',
                          return_value=frozenset({'gpt-6.1-sol', 'team-gpt-6.1'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0), \
             patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(app_server_bridge, '_ensure_aiden_gateway_running', return_value=True), \
             patch.object(final_gate, '_supported_codex_features', return_value=frozenset()):
            target = final_gate.resolve_gate_target(cfg, '/unused', gate_mode='light')

            def fake_run(cmd, *, cwd, env, prompt, timeout, stop_event):
                out_path = Path(cmd[cmd.index('-o') + 1])
                # Exercise JSONDecodeError rather than the no-object ValueError path.
                out_path.write_text('{not valid json}', encoding='utf-8')
                return ''

            diagnostics = {}
            with patch.object(final_gate, '_run_process', side_effect=fake_run) as run_mock:
                result = final_gate.evaluate(target, '', diagnostics=diagnostics, **args)

        self.assertEqual(result['verdict'], 'ERROR')
        self.assertEqual(result['error'], '无法启动审查命令或读取结构化裁决')
        self.assertEqual(result['advisory_notes'], [])
        run_mock.assert_called_once()
        self.assertEqual(diagnostics['attempt_count'], 1)
        self.assertFalse(diagnostics['fallback_used'])
        self.assertFalse(app_server_bridge.is_aiden_model_in_cooldown('aiden_gw/gpt-6.1-sol'))

    def test_resolve_timeout_fallback_degrades_aiden_target_to_official(self):
        aiden_full = {
            'host': 'codex', 'harness': 'cli', 'model': 'aiden_gw/gpt-6.1-sol',
            'effort': 'medium', 'gate_tier': 'full', 'model_provider': 'aiden_gw',
        }
        fallback = final_gate._resolve_timeout_fallback(aiden_full, coordinator_host='antigravity')
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback['model'], 'gpt-6.2-sol')
        self.assertNotIn('model_provider', fallback)


if __name__ == '__main__':
    unittest.main()
