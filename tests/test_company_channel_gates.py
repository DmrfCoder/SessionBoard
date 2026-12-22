"""Exercise company-channel review entry points without contacting any model service."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import async_code_review, final_gate, proposal_review, teams


class CompanyChannelGateTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'CODEX_HOME': str(home)}))
        (home / 'config.toml').write_text(
            '[model_providers.volcengine-coding-plan]\nbase_url = "https://ark.example.com/v1"\n'
            '[model_providers.aiden_gw]\nbase_url = "http://127.0.0.1:24336/v1"\n',
            encoding='utf-8',
        )
        self.profile = home / 'ark-coding-plan.config.toml'
        self.profile.write_text('model_provider = "volcengine-coding-plan"\nmodel = "ark-code-latest"\n', encoding='utf-8')
        self.enterContext(patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/mock/codex'))
        self.enterContext(patch.object(final_gate.app_server_bridge, 'is_aiden_model_in_cooldown', return_value=False))
        self.company = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')
        self.ark = next(r for r in self.company['roles'] if r['id'] == '2-2')
        self.aiden = next(r for r in self.company['roles'] if r['id'] == '3-1')

    def test_command_profile_default_and_explicit_provider(self):
        target = final_gate.resolve_gate_target(self.company, '')
        with tempfile.TemporaryDirectory() as temp, patch.object(final_gate, '_supported_codex_features', return_value=None):
            command, _, _ = final_gate._gate_command(target, '', Path(temp), '审核')
            self.assertEqual(command[:4], ['/mock/codex', '-p', 'ark-coding-plan', 'exec'])
            self.assertNotIn('--ignore-user-config', command)
            self.assertNotIn('-m', command)
            explicit = dict(host='codex', model='agentplan/ark-code-latest', effort='low',
                            model_provider='volcengine-coding-plan')
            command, _, _ = final_gate._gate_command(explicit, '', Path(temp), '审核')
            self.assertIn('model_provider="volcengine-coding-plan"', command)
            self.assertEqual(command[command.index('-m') + 1], 'agentplan/ark-code-latest')
            self.assertNotIn('--ignore-user-config', command)
            with self.assertRaisesRegex(RuntimeError, '档案不存在'):
                final_gate._gate_command(dict(explicit, codex_profile='missing'), '', Path(temp), '审核')
            with self.assertRaisesRegex(RuntimeError, '服务商不存在'):
                final_gate._gate_command(dict(explicit, model_provider='missing'), '', Path(temp), '审核')

    def test_gate_selects_configured_company_channel_and_stops_on_timeout_or_quota(self):
        cfg = dict(self.company, final_gate=dict(host='codex', model='aiden_gw/gemini-4-neon'))
        target = final_gate.resolve_gate_target(cfg, '')
        self.assertEqual((target['host'], target['harness'], target['model']),
                         ('codex', 'cli', 'aiden_gw/gemini-4-neon'))
        with tempfile.TemporaryDirectory() as temp, patch.object(final_gate, '_supported_codex_features', return_value=None), \
                patch.object(final_gate.app_server_bridge, '_read_aiden_gw_config', return_value='gateway'), \
                patch.object(final_gate.app_server_bridge, '_ensure_aiden_gateway_running', return_value=True) as gateway:
            command, _, _ = final_gate._gate_command(target, '', Path(temp), '审核')
            self.assertIn('model_provider="aiden_gw"', command)
            self.assertEqual(command[command.index('-m') + 1], 'gemini-4-neon')
            self.assertNotIn('--ignore-user-config', command)
            gateway.assert_called_once_with('gateway')
        self.assertIsNone(final_gate._resolve_timeout_fallback(target, coordinator_host='antigravity'))
        for error in (subprocess.TimeoutExpired('codex', 10), RuntimeError('quota exceeded')):
            with self.subTest(error=error), patch.object(
                final_gate, 'run_readonly_structured_call', side_effect=error,
            ) as execute, patch.object(final_gate.app_server_bridge, 'resolve_aiden_61_route') as abundant:
                result = final_gate.evaluate(
                    target, '', user_goal='核对', items=[], receipts=[], workspace_status=[], draft='', timeout=10,
                )
                self.assertEqual(result['verdict'], 'ERROR')
                execute.assert_called_once()
                self.assertEqual(execute.call_args.kwargs['team_cfg']['channel_policy'], cfg['channel_policy'])
                abundant.assert_not_called()
        self.profile.unlink()
        unavailable = final_gate.resolve_gate_target(cfg, '', session_aiden_degraded=True)
        self.assertIn('company_channel_unavailable', unavailable)
        self.assertEqual(unavailable['model'], '')
        result = final_gate.evaluate(unavailable, '', user_goal='核对', items=[], receipts=[], workspace_status=[], draft='')
        self.assertEqual(result['verdict'], 'ERROR')

    def test_structured_call_revalidates_policy_and_profile_default_before_start(self):
        target = final_gate.resolve_gate_target(self.company, '')
        self.profile.write_text(
            'model_provider = "volcengine-coding-plan"\nmodel = "aiden_gw/team-gpt-6.1"\n', encoding='utf-8',
        )
        with patch.object(final_gate, '_run_process') as execute:
            for candidate in (target, {'host': 'antigravity'}, {'host': 'claude'}, {'host': 'codex', 'model': 'gpt-6.2-sol'}):
                with self.subTest(candidate=candidate), self.assertRaises(RuntimeError):
                    final_gate.run_readonly_structured_call(candidate, '', '审核', output_schema={}, team_cfg=self.company)
            self.profile.write_text('model_provider = "volcengine-coding-plan"\n', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, '无法确认'):
                final_gate.run_readonly_structured_call(target, '', '审核', output_schema={}, team_cfg=self.company)
            execute.assert_not_called()

    def test_async_review_uses_only_company_candidates_and_known_family_pairs(self):
        roles = [self.aiden, self.ark, dict(self.ark, host='claude'), dict(self.ark, codex_profile='', model='gpt-6.2-sol')]
        for model in ('', 'ark-code-latest', 'doubao-seed'):
            cfg = dict(self.company, roles=[dict(role, model=model) if role is self.ark else role for role in roles])
            target = async_code_review.select_reviewer_target(
                team_cfg=cfg, writer_models=[('gemini-4-neon', 'codex')],
            )
            with self.subTest(model=model):
                self.assertEqual(target['codex_profile'], 'ark-coding-plan')
                self.assertEqual(target['reviewer_family'], 'doubao' if model == 'doubao-seed' else 'other')
                self.assertEqual(target['heterogeneous'], model == 'doubao-seed')
                self.assertEqual([alt['model'] for alt in target['fallback_targets']], ['aiden_gw/gemini-4-neon'])
        target = async_code_review.select_reviewer_target(
            team_cfg=dict(self.company, roles=[self.aiden]), writer_models=[('', 'codex')],
        )
        self.assertFalse(target['heterogeneous'])

    def test_scheduled_review_forwards_company_policy_and_profile(self):
        finished = threading.Event()

        def update_state(*args, async_review_state):
            if async_review_state['status'] == 'clean':
                finished.set()

        with patch.object(teams, 'update_team_state', side_effect=update_state), patch.object(
            final_gate, 'run_readonly_structured_call', return_value={'verdict': 'CLEAN', 'findings': []},
        ) as call:
            job = async_code_review.schedule_async_code_review(
                Mock(), 'company-test', team_cfg=self.company, cwd='', snapshot={}, user_goal='核对',
                writer_models=[('gemini-4-neon', 'codex')], trigger_reason='test',
            )
            self.assertTrue(job)
            self.assertTrue(finished.wait(3))
            call.assert_called_once()
            self.assertIs(call.call_args.kwargs['team_cfg'], self.company)
            self.assertEqual(call.call_args.args[0]['codex_profile'], 'ark-coding-plan')

    def test_proposal_skips_personal_candidates_and_keeps_embedded_policy(self):
        personal = {'host': 'codex', 'model': 'gpt-6.2-sol'}
        blocked = dict(personal, fallback_targets=[{'host': 'claude'}, {'host': 'antigravity'}])
        with patch.object(final_gate, 'run_readonly_structured_call', return_value={'verdict': 'PASS'}) as execute:
            result = proposal_review.evaluate_proposal(blocked, '', turn_user_text='审核', team_cfg=self.company)
            self.assertEqual((result['status'], result['verdict']), ('error', 'PASS'))
            execute.assert_not_called()
            target = proposal_review.resolve_proposal_review_target(self.company, '')
            result = proposal_review.evaluate_proposal(target, '', turn_user_text='审核')
            self.assertEqual(result['status'], 'passed')
            execute.assert_called_once()
            self.assertEqual(execute.call_args.kwargs['team_cfg']['channel_policy'], self.company['channel_policy'])
            self.assertEqual(execute.call_args.args[0]['codex_profile'], 'ark-coding-plan')


if __name__ == '__main__':
    unittest.main()
