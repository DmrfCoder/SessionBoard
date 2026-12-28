"""Exercise company-channel review and distillation entry points without contacting any model service."""
import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import async_code_review, final_gate, goal_ledger, proposal_review, teams


class CompanyChannelGateTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'CODEX_HOME': str(home)}))
        (home / 'config.toml').write_text(
            '[model_providers.custom-company]\nbase_url = "https://ark.example.com/v1"\n'
            '[model_providers.aiden_gw]\nbase_url = "http://127.0.0.1:24336/v1"\n',
            encoding='utf-8',
        )
        self.profile = home / 'custom-profile.config.toml'
        self.profile.write_text('model_provider = "custom-company"\nmodel = "ark-code-latest"\n', encoding='utf-8')
        self.enterContext(patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/mock/codex'))
        self.enterContext(patch.object(final_gate.app_server_bridge, 'is_aiden_model_in_cooldown', return_value=False))
        self.company = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')
        self.custom_company = dict(self.company, channel_policy=dict(self.company['channel_policy'],
            allowed_providers=['aiden_gw', 'custom-company'], allowed_profiles=['custom-profile']))
        self.custom_company['roles'] = [dict(r, fallback_channels=[dict(model='company-code',
            model_provider='custom-company', codex_profile='custom-profile', effort='medium')])
            if r['id'] in {'2-1','1-2','qa','operator'} else r for r in self.company['roles']]
        self.aiden_neon = next(r for r in self.company['roles'] if r['id'] == '3-1')
        self.aiden_gpt = next(r for r in self.company['roles'] if r['id'] == '2-1')
        self.ark_role = {
            **self.aiden_gpt,
            'id': 'ark-only',
            'mention': 'ark-only',
            'model': '',
            'model_provider': '',
            'codex_profile': 'custom-profile',
            'fallback_channels': [],
        }

    def test_prompt_budget_error_never_exhausts_or_falls_back(self):
        target = final_gate.resolve_gate_target(self.company, '')
        self.assertTrue(target.get('fallback_targets'))
        with patch.object(final_gate, 'PROMPT_LIMIT', 10), patch.object(
            final_gate, 'run_readonly_structured_call',
        ) as run, patch.object(final_gate.app_server_bridge, 'mark_aiden_model_exhausted') as mark:
            diagnostics = {}
            result = final_gate.evaluate(target, '', user_goal='核对', items=[], receipts=[],
                                         workspace_status=[], draft='完成', diagnostics=diagnostics)
            self.assertEqual(result['verdict'], 'ERROR')
            self.assertIs(result['channel_error'], False)
            self.assertEqual(diagnostics['attempt_count'], 1)
            self.assertFalse(diagnostics['fallback_used'])
            run.assert_not_called()
            mark.assert_not_called()

    def test_remote_failures_remain_channel_errors(self):
        target = final_gate.resolve_gate_target(self.company, '')
        for error in (RuntimeError('渠道故障'), subprocess.TimeoutExpired('codex', 10),
                      json.JSONDecodeError('bad', 'x', 0), ValueError('门禁输出不符合裁决结构')):
            with self.subTest(error=type(error).__name__), patch.object(
                final_gate, 'run_readonly_structured_call', side_effect=error,
            ), patch.object(final_gate.app_server_bridge, 'mark_aiden_model_exhausted'):
                result = final_gate.evaluate(target, '', user_goal='核对', items=[], receipts=[],
                                             workspace_status=[], draft='完成')
                self.assertEqual(result['verdict'], 'ERROR')
                self.assertIs(result.get('channel_error', True), True)
        result = final_gate.evaluate(dict(target, company_channel_unavailable='未配置', fallback_targets=[]), '',
                                     user_goal='核对', items=[], receipts=[], workspace_status=[], draft='')
        self.assertIs(result.get('channel_error', True), True)

    def test_manual_only_role_is_excluded_from_all_company_background_candidates(self):
        manual = next(r for r in self.company['roles'] if r['id'] == 'deepseek')
        for cfg in (dict(self.company, roles=[manual]), self.company):
            with self.subTest(roles=len(cfg['roles'])):
                candidates = final_gate._iter_company_role_candidates(cfg, effort='medium')
                self.assertNotIn(manual['model'], [r['model'] for r in candidates])
        only_manual = dict(self.company, roles=[manual])
        self.assertEqual(final_gate._iter_company_role_candidates(only_manual, effort='medium'), [])
        self.assertIsNone(async_code_review.select_reviewer_target('', team_cfg=only_manual))
        target = final_gate.resolve_gate_target(only_manual, '')
        self.assertTrue(target['company_channel_unavailable'])
        self.assertNotEqual(target['model'], manual['model'])
        for resolve in (proposal_review.resolve_proposal_review_target, goal_ledger.resolve_distill_target):
            target = resolve(only_manual, '')
            self.assertNotEqual((target or {}).get('model'), manual['model'])

    def test_command_profile_default_and_explicit_provider(self):
        # When Aiden is degraded/in cooldown, gate resolves directly to the Ark profile fallback.
        ark_target = final_gate.resolve_gate_target(self.custom_company, '', session_aiden_degraded=True)
        self.assertEqual(ark_target['codex_profile'], 'custom-profile')
        self.assertEqual(ark_target['model'], 'company-code')
        with tempfile.TemporaryDirectory() as temp, patch.object(final_gate, '_supported_codex_features', return_value=None):
            command, _, _ = final_gate._gate_command(ark_target, '', Path(temp), '审核')
            self.assertEqual(command[:4], ['/mock/codex', '-p', 'custom-profile', 'exec'])
            self.assertNotIn('--ignore-user-config', command)
            self.assertEqual(command[command.index('-m') + 1], 'company-code')

            profile_default = dict(ark_target, model='')
            command, _, _ = final_gate._gate_command(profile_default, '', Path(temp), '审核')
            self.assertEqual(command[:4], ['/mock/codex', '-p', 'custom-profile', 'exec'])
            self.assertNotIn('-m', command)

            explicit = dict(host='codex', model='company-code-latest', effort='low',
                            model_provider='custom-company')
            command, _, _ = final_gate._gate_command(explicit, '', Path(temp), '审核')
            self.assertIn('model_provider="custom-company"', command)
            self.assertEqual(command[command.index('-m') + 1], 'company-code-latest')
            self.assertNotIn('--ignore-user-config', command)

            with self.assertRaisesRegex(RuntimeError, '档案不存在'):
                final_gate._gate_command(dict(explicit, codex_profile='missing'), '', Path(temp), '审核')
            with self.assertRaisesRegex(RuntimeError, '服务商不存在'):
                final_gate._gate_command(dict(explicit, model_provider='missing'), '', Path(temp), '审核')

    def test_gate_prefers_aiden_and_falls_back_to_company_ark_without_personal_channel(self):
        target = final_gate.resolve_gate_target(self.company, '')
        self.assertEqual((target['host'], target['harness'], target['model'], target['model_provider']),
                         ('codex', 'cli', 'aiden_gw/gemini-4-neon', 'aiden_gw'))
        fallbacks = target.get('fallback_targets') or []
        self.assertTrue(any(alt.get('model') == 'aiden_gw/aiu-gpt-6.1-sol' for alt in fallbacks))
        # Aiden candidates come before Ark fallbacks.
        providers = [final_gate._is_aiden_channel_target(item) for item in [target, *fallbacks]]
        self.assertEqual(providers, sorted(providers, reverse=True))

        with tempfile.TemporaryDirectory() as temp, patch.object(final_gate, '_supported_codex_features', return_value=None), \
                patch.object(final_gate.app_server_bridge, '_read_aiden_gw_config', return_value='gateway'), \
                patch.object(final_gate.app_server_bridge, '_ensure_aiden_gateway_running', return_value=True) as gateway:
            command, _, _ = final_gate._gate_command(target, '', Path(temp), '审核')
            self.assertIn('model_provider="aiden_gw"', command)
            self.assertEqual(command[command.index('-m') + 1], 'gemini-4-neon')
            self.assertNotIn('--ignore-user-config', command)
            gateway.assert_called_once_with('gateway')

        self.assertIsNone(final_gate._resolve_timeout_fallback(target, coordinator_host='antigravity'))

        # Cooldown skips Aiden and selects Ark directly.
        with patch.object(final_gate.app_server_bridge, 'is_aiden_model_in_cooldown', side_effect=lambda m: m != 'aiden_gw/aiu-gpt-6.1-sol'):
            cooled = final_gate.resolve_gate_target(self.company, '')
            self.assertEqual(cooled['codex_profile'], '')
            self.assertEqual(cooled['model'], 'aiden_gw/aiu-gpt-6.1-sol')

        # Runtime failure (timeout or quota) on Aiden marks exhausted and falls back to company Ark.
        pass_verdict = {'verdict': 'PASS', 'summary': 'ok', 'hard_issues': [], 'advisory_notes': []}
        for error in (subprocess.TimeoutExpired('codex', 10), RuntimeError('quota exceeded')):
            attempted = []

            def fake_call(cand, *args, **kwargs):
                attempted.append((cand.get('model'), cand.get('codex_profile')))
                if cand.get('model') != 'aiden_gw/aiu-gpt-6.1-sol':
                    raise error
                return pass_verdict

            with self.subTest(error=error), patch.object(
                final_gate, 'run_readonly_structured_call', side_effect=fake_call,
            ), patch.object(
                final_gate.app_server_bridge, 'mark_aiden_model_exhausted', return_value=(9999999999.0, 'quota_reset'),
            ) as mark_exhausted, patch.object(
                final_gate.app_server_bridge, 'resolve_aiden_61_route',
            ) as abundant:
                result = final_gate.evaluate(
                    target, '', user_goal='核对', items=[], receipts=[], workspace_status=[], draft='', timeout=10,
                )
                self.assertEqual(result['verdict'], 'PASS')
                self.assertEqual(attempted[-1], ('aiden_gw/aiu-gpt-6.1-sol', ''))
                self.assertGreaterEqual(mark_exhausted.call_count, 1)
                self.assertEqual(mark_exhausted.call_args.kwargs['is_timeout'], isinstance(error, subprocess.TimeoutExpired))
                abundant.assert_not_called()

        # When every company candidate fails, returns ERROR and never touches personal route.
        with patch.object(
            final_gate, 'run_readonly_structured_call', side_effect=RuntimeError('quota exceeded'),
        ), patch.object(
            final_gate.app_server_bridge, 'mark_aiden_model_exhausted', return_value=(9999999999.0, 'ttl'),
        ), patch.object(
            final_gate.app_server_bridge, 'resolve_aiden_61_route',
        ) as abundant:
            result = final_gate.evaluate(
                target, '', user_goal='核对', items=[], receipts=[], workspace_status=[], draft='', timeout=10,
            )
            self.assertEqual(result['verdict'], 'ERROR')
            abundant.assert_not_called()

        # When neither Aiden nor Ark is available, returns unavailable error.
        self.profile.unlink()
        unavailable = final_gate.resolve_gate_target(self.company, '', session_aiden_degraded=True)
        self.assertIn('company_channel_unavailable', unavailable)
        self.assertEqual(unavailable['model'], '')
        result = final_gate.evaluate(unavailable, '', user_goal='核对', items=[], receipts=[], workspace_status=[], draft='')
        self.assertEqual(result['verdict'], 'ERROR')

    def test_structured_call_revalidates_policy_and_profile_default_before_start(self):
        target = final_gate.resolve_gate_target(self.custom_company, '', session_aiden_degraded=True)
        self.profile.write_text(
            'model_provider = "custom-company"\nmodel = "aiden_gw/team-gpt-6.1"\n', encoding='utf-8',
        )
        profile_default_target = dict(target, model='')
        with patch.object(final_gate, '_run_process') as execute:
            for candidate in (
                profile_default_target,
                {'host': 'antigravity'},
                {'host': 'claude'},
                {'host': 'codex', 'model': 'company-code'},
                {'host': 'codex', 'model': 'aiden_gw/team-gpt-6.1', 'model_provider': 'aiden_gw'},
            ):
                with self.subTest(candidate=candidate), self.assertRaises(RuntimeError):
                    final_gate.run_readonly_structured_call(candidate, '', '审核', output_schema={}, team_cfg=self.custom_company)
            self.profile.write_text('model_provider = "custom-company"\n', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, '无法确认'):
                final_gate.run_readonly_structured_call(
                    profile_default_target, '', '审核', output_schema={}, team_cfg=self.custom_company,
                )
            execute.assert_not_called()

    def test_async_review_prefers_heterogeneous_aiden_and_falls_back_to_company_ark(self):
        # GPT writer -> heterogeneous Aiden Neon first, followed by Aiden GPT and company Ark.
        target = async_code_review.select_reviewer_target(
            team_cfg=self.company, writer_models=[('aiden_gw/gpt-6.1-sol', 'codex')],
        )
        self.assertEqual(target['model'], 'aiden_gw/gemini-4-neon')
        self.assertEqual(target['reviewer_family'], 'gemini')
        self.assertTrue(target['heterogeneous'])
        self.assertTrue(any(alt.get('model') == 'aiden_gw/aiu-gpt-6.1-sol' for alt in target['fallback_targets']))

        # Gemini writer -> heterogeneous Aiden GPT first, then heterogeneous Ark, then same-family Aiden Neon.
        target_for_gemini = async_code_review.select_reviewer_target(
            team_cfg=self.company, writer_models=[('aiden_gw/gemini-4-neon', 'codex')],
        )
        self.assertEqual(target_for_gemini['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertTrue(target_for_gemini['heterogeneous'])
        fallback_bindings = [
            (alt['model'], alt['codex_profile'], alt['heterogeneous'])
            for alt in target_for_gemini['fallback_targets']
        ]
        self.assertIn(('aiden_gw/aiu-gpt-6.1-sol', '', True), fallback_bindings)
        ark_idx = fallback_bindings.index(('aiden_gw/aiu-gpt-6.1-sol', '', True))
        neon_idx = fallback_bindings.index(('aiden_gw/gemini-4-neon', '', False))
        self.assertLess(ark_idx, neon_idx)

        # Invalid/personal roles are filtered out; unknown writer model yields heterogeneous=False.
        roles = [
            self.aiden_neon,
            self.ark_role,
            dict(self.ark_role, host='claude'),
            dict(self.ark_role, codex_profile='', model='gpt-6.2-sol'),
        ]
        cfg = dict(self.custom_company, roles=[dict(role, model='doubao-seed') if role is self.ark_role else role for role in roles])
        mixed = async_code_review.select_reviewer_target(team_cfg=cfg, writer_models=[('gemini-4-neon', 'codex')])
        self.assertEqual(mixed['codex_profile'], 'custom-profile')
        self.assertEqual(mixed['reviewer_family'], 'doubao')
        self.assertTrue(mixed['heterogeneous'])
        self.assertEqual([alt['model'] for alt in mixed['fallback_targets']], ['aiden_gw/gemini-4-neon'])

        unknown_writer = async_code_review.select_reviewer_target(
            team_cfg=dict(self.company, roles=[self.aiden_neon]), writer_models=[('', 'codex')],
        )
        self.assertFalse(unknown_writer['heterogeneous'])

    def test_scheduled_review_falls_back_from_failed_aiden_to_company_ark(self):
        finished = threading.Event()
        final_states = []
        attempted = []

        def update_state(*args, async_review_state):
            final_states.append(async_review_state)
            if async_review_state['status'] in ('clean', 'error'):
                finished.set()

        def fake_call(cand, *args, **kwargs):
            attempted.append((cand.get('model'), cand.get('codex_profile'), kwargs.get('team_cfg')))
            if cand.get('model') != 'aiden_gw/aiu-gpt-6.1-sol':
                raise RuntimeError('quota exceeded')
            return {'verdict': 'CLEAN', 'findings': []}

        with patch.object(teams, 'update_team_state', side_effect=update_state), patch.object(
            final_gate, 'run_readonly_structured_call', side_effect=fake_call,
        ), patch.object(
            final_gate.app_server_bridge, 'mark_aiden_model_exhausted', return_value=(9999999999.0, 'quota_reset'),
        ) as mark_exhausted:
            job = async_code_review.schedule_async_code_review(
                Mock(), 'company-test', team_cfg=self.company, cwd='', snapshot={}, user_goal='核对',
                writer_models=[('aiden_gw/gpt-6.1-sol', 'codex')], trigger_reason='test',
            )
            self.assertTrue(job)
            self.assertTrue(finished.wait(3))
            self.assertEqual(final_states[-1]['status'], 'clean')
            self.assertEqual(attempted[0][0], 'aiden_gw/gemini-4-neon')
            self.assertEqual(attempted[-1][:2], ('aiden_gw/aiu-gpt-6.1-sol', ''))
            self.assertIs(attempted[-1][2], self.company)
            self.assertGreaterEqual(mark_exhausted.call_count, 1)
            self.assertFalse(mark_exhausted.call_args.kwargs['is_timeout'])

    def test_proposal_prefers_aiden_falls_back_to_company_ark_and_blocks_personal(self):
        personal = {'host': 'codex', 'model': 'gpt-6.2-sol'}
        blocked = dict(
            personal,
            fallback_targets=[
                {'host': 'claude'},
                {'host': 'antigravity'},
                {'host': 'codex', 'model': 'aiden_gw/team-gpt-6.1', 'model_provider': 'aiden_gw'},
            ],
        )
        with patch.object(final_gate, 'run_readonly_structured_call', return_value={'verdict': 'PASS'}) as execute:
            result = proposal_review.evaluate_proposal(blocked, '', turn_user_text='审核', team_cfg=self.company)
            self.assertEqual((result['status'], result['verdict']), ('error', 'PASS'))
            execute.assert_not_called()

        # Coordinator 3-1 is Aiden Neon -> proposal reviewer picks heterogeneous Aiden GPT first, Ark fallback next.
        target = proposal_review.resolve_proposal_review_target(self.company, '')
        self.assertEqual(target['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(target['effort'], 'low')
        attempted = []

        def fake_call(cand, *args, **kwargs):
            attempted.append((cand.get('model'), cand.get('codex_profile'), kwargs.get('team_cfg')))
            if cand.get('model') != 'aiden_gw/aiu-gpt-6.1-sol':
                raise RuntimeError('rate limit 429')
            return {'verdict': 'PASS', 'summary': 'ok', 'issues': []}

        with patch.object(final_gate, 'run_readonly_structured_call', side_effect=fake_call), patch.object(
            final_gate.app_server_bridge, 'mark_aiden_model_exhausted', return_value=(9999999999.0, 'quota_reset'),
        ) as mark_exhausted:
            result = proposal_review.evaluate_proposal(target, '', turn_user_text='审核')
            self.assertEqual(result['status'], 'passed')
            self.assertEqual(attempted[0][0], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(attempted[-1][:2], ('aiden_gw/aiu-gpt-6.1-sol', ''))
            self.assertEqual(attempted[-1][2]['channel_policy'], self.company['channel_policy'])
            self.assertGreaterEqual(mark_exhausted.call_count, 1)
            self.assertFalse(mark_exhausted.call_args.kwargs['is_timeout'])

    def test_goal_ledger_default_distill_prefers_aiden_falls_back_to_company_ark_and_blocks_personal(self):
        payload = {
            'session_id': 's1', 'epoch': 1, 'distilled_seq': 0,
            'pending_messages': [{'seq': 1, 'text': '重构通道', 'assistant_context': ''}],
            'north_stars': [], 'constraints': [], 'subtasks': [],
        }
        distilled = {'north_stars': [{'item_key': 'g1', 'text': '重构通道'}], 'constraints': [], 'subtasks': []}
        attempted = []

        def fake_call(cand, *args, **kwargs):
            attempted.append((cand.get('model'), cand.get('codex_profile')))
            if cand.get('model') != 'aiden_gw/aiu-gpt-6.1-sol':
                raise RuntimeError('quota exceeded')
            return distilled

        with patch.object(final_gate, 'run_readonly_structured_call', side_effect=fake_call), patch.object(
            final_gate.app_server_bridge, 'mark_aiden_model_exhausted', return_value=(9999999999.0, 'quota_reset'),
        ) as mark_exhausted:
            result = goal_ledger._default_distill(payload, self.company, '')
            self.assertEqual(result, distilled)
            self.assertEqual(attempted[0][0], 'aiden_gw/gemini-4-neon')
            self.assertEqual(attempted[-1], ('aiden_gw/aiu-gpt-6.1-sol', ''))
            self.assertGreaterEqual(mark_exhausted.call_count, 1)
            self.assertFalse(mark_exhausted.call_args.kwargs['is_timeout'])

        # Injected personal/Claude/Antigravity/shared-subscription targets are strictly rejected.
        bad_target = {
            'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol', 'effort': 'low',
            'fallback_targets': [
                {'host': 'claude', 'model': 'opus'},
                {'host': 'antigravity', 'model': 'gemini-4-neon-medium'},
                {'host': 'codex', 'model': 'aiden_gw/team-gpt-6.1', 'model_provider': 'aiden_gw'},
            ],
        }
        with patch.object(goal_ledger, 'resolve_distill_target', return_value=bad_target), patch.object(
            final_gate, 'run_readonly_structured_call', return_value=distilled,
        ) as execute:
            with self.assertRaises(RuntimeError):
                goal_ledger._default_distill(payload, self.company, '')
            execute.assert_not_called()


    def test_scheduled_review_falls_back_from_failed_aiden_to_company_ark_timeout(self):
        finished = threading.Event()
        final_states = []
        attempted = []

        def update_state(*args, async_review_state):
            final_states.append(async_review_state)
            if async_review_state['status'] in ('clean', 'error'):
                finished.set()

        def fake_call(cand, *args, **kwargs):
            attempted.append((cand.get('model'), cand.get('codex_profile'), kwargs.get('team_cfg')))
            if cand.get('model') != 'aiden_gw/aiu-gpt-6.1-sol':
                raise subprocess.TimeoutExpired('codex', 120)
            return {'verdict': 'CLEAN', 'findings': []}

        with patch.object(teams, 'update_team_state', side_effect=update_state), patch.object(
            final_gate, 'run_readonly_structured_call', side_effect=fake_call,
        ), patch.object(
            final_gate.app_server_bridge, 'mark_aiden_model_exhausted', return_value=(9999999999.0, 'quota_reset'),
        ) as mark_exhausted:
            job = async_code_review.schedule_async_code_review(
                Mock(), 'company-test', team_cfg=self.company, cwd='', snapshot={}, user_goal='核对',
                writer_models=[('aiden_gw/gpt-6.1-sol', 'codex')], trigger_reason='test',
            )
            self.assertTrue(job)
            self.assertTrue(finished.wait(3))
            self.assertEqual(final_states[-1]['status'], 'clean')
            self.assertEqual(attempted[0][0], 'aiden_gw/gemini-4-neon')
            self.assertEqual(attempted[-1][:2], ('aiden_gw/aiu-gpt-6.1-sol', ''))
            self.assertIs(attempted[-1][2], self.company)
            self.assertGreaterEqual(mark_exhausted.call_count, 1)
            self.assertTrue(mark_exhausted.call_args.kwargs['is_timeout'])

    def test_proposal_prefers_aiden_falls_back_to_company_ark_and_blocks_personal_timeout(self):
        personal = {'host': 'codex', 'model': 'gpt-6.2-sol'}
        blocked = dict(
            personal,
            fallback_targets=[
                {'host': 'claude'},
                {'host': 'antigravity'},
                {'host': 'codex', 'model': 'aiden_gw/team-gpt-6.1', 'model_provider': 'aiden_gw'},
            ],
        )
        with patch.object(final_gate, 'run_readonly_structured_call', return_value={'verdict': 'PASS'}) as execute:
            result = proposal_review.evaluate_proposal(blocked, '', turn_user_text='审核', team_cfg=self.company)
            self.assertEqual((result['status'], result['verdict']), ('error', 'PASS'))
            execute.assert_not_called()

        # Coordinator 3-1 is Aiden Neon -> proposal reviewer picks heterogeneous Aiden GPT first, Ark fallback next.
        target = proposal_review.resolve_proposal_review_target(self.company, '')
        self.assertEqual(target['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(target['effort'], 'low')
        attempted = []

        def fake_call(cand, *args, **kwargs):
            attempted.append((cand.get('model'), cand.get('codex_profile'), kwargs.get('team_cfg')))
            if cand.get('model') != 'aiden_gw/aiu-gpt-6.1-sol':
                raise subprocess.TimeoutExpired('codex', 120)
            return {'verdict': 'PASS', 'summary': 'ok', 'issues': []}

        with patch.object(final_gate, 'run_readonly_structured_call', side_effect=fake_call), patch.object(
            final_gate.app_server_bridge, 'mark_aiden_model_exhausted', return_value=(9999999999.0, 'quota_reset'),
        ) as mark_exhausted:
            result = proposal_review.evaluate_proposal(target, '', turn_user_text='审核')
            self.assertEqual(result['status'], 'passed')
            self.assertEqual(attempted[0][0], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(attempted[-1][:2], ('aiden_gw/aiu-gpt-6.1-sol', ''))
            self.assertEqual(attempted[-1][2]['channel_policy'], self.company['channel_policy'])
            self.assertGreaterEqual(mark_exhausted.call_count, 1)
            self.assertTrue(mark_exhausted.call_args.kwargs['is_timeout'])

    def test_goal_ledger_default_distill_prefers_aiden_falls_back_to_company_ark_and_blocks_personal_timeout(self):
        payload = {
            'session_id': 's1', 'epoch': 1, 'distilled_seq': 0,
            'pending_messages': [{'seq': 1, 'text': '重构通道', 'assistant_context': ''}],
            'north_stars': [], 'constraints': [], 'subtasks': [],
        }
        distilled = {'north_stars': [{'item_key': 'g1', 'text': '重构通道'}], 'constraints': [], 'subtasks': []}
        attempted = []

        def fake_call(cand, *args, **kwargs):
            attempted.append((cand.get('model'), cand.get('codex_profile')))
            if cand.get('model') != 'aiden_gw/aiu-gpt-6.1-sol':
                raise subprocess.TimeoutExpired('codex', 120)
            return distilled

        with patch.object(final_gate, 'run_readonly_structured_call', side_effect=fake_call), patch.object(
            final_gate.app_server_bridge, 'mark_aiden_model_exhausted', return_value=(9999999999.0, 'quota_reset'),
        ) as mark_exhausted:
            result = goal_ledger._default_distill(payload, self.company, '')
            self.assertEqual(result, distilled)
            self.assertEqual(attempted[0][0], 'aiden_gw/gemini-4-neon')
            self.assertEqual(attempted[-1], ('aiden_gw/aiu-gpt-6.1-sol', ''))
            self.assertGreaterEqual(mark_exhausted.call_count, 1)
            self.assertTrue(mark_exhausted.call_args.kwargs['is_timeout'])

        # Injected personal/Claude/Antigravity/shared-subscription targets are strictly rejected.
        bad_target = {
            'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol', 'effort': 'low',
            'fallback_targets': [
                {'host': 'claude', 'model': 'opus'},
                {'host': 'antigravity', 'model': 'gemini-4-neon-medium'},
                {'host': 'codex', 'model': 'aiden_gw/team-gpt-6.1', 'model_provider': 'aiden_gw'},
            ],
        }
        with patch.object(goal_ledger, 'resolve_distill_target', return_value=bad_target), patch.object(
            final_gate, 'run_readonly_structured_call', return_value=distilled,
        ) as execute:
            with self.assertRaises(RuntimeError):
                goal_ledger._default_distill(payload, self.company, '')
            execute.assert_not_called()


    def test_timeout_forwarding_helpers_accept_legacy_mark_signature(self):
        calls = []

        def legacy_mark(model, *, reason=''):
            calls.append((model, reason))
            return (0.0, 'skipped_transient')

        target = {'host': 'codex', 'model': 'aiden_gw/gemini-4-neon', 'model_provider': 'aiden_gw'}
        with patch.object(final_gate.app_server_bridge, 'mark_aiden_model_exhausted', side_effect=legacy_mark):
            final_gate._mark_aiden_company_exhausted(target, 'timeout', force=True, is_timeout=True)
            proposal_review._cooldown_failed_aiden_candidate(target, 'timeout', force=True, is_timeout=True)
        self.assertEqual(calls, [(target['model'], 'timeout'), (target['model'], 'timeout')])


if __name__ == '__main__':
    unittest.main()


class CompanyOperatorExemptionGateTests(CompanyChannelGateTests):
    def test_operator_exemption_never_leaks_into_background_channels(self):
        operator = next(r for r in self.company['roles'] if r['id'] == 'operator')
        operator = dict(operator, action_mode='research')
        cfg = dict(self.company, roles=[operator])
        self.assertTrue(teams.is_company_operator_app_exempt(cfg, operator))
        for target in (
            final_gate.resolve_gate_target(cfg, ''),
            async_code_review.resolve_async_review_target(cfg, ''),
            proposal_review.resolve_proposal_review_target(cfg, '', coordinator_model='gpt-6.1-terra', coordinator_host='codex'),
            goal_ledger.resolve_distill_target(cfg, ''),
        ):
            with self.subTest(target=target):
                self.assertIsNotNone(target)
                for candidate in (target, *target.get('fallback_targets', [])):
                    if candidate.get('company_channel_unavailable'):
                        self.assertEqual(candidate.get('model') or '', '')
                    else:
                        self.assertTrue(teams.is_allowed_company_target(cfg, host=candidate.get('host'),
                            model=candidate.get('model') or '', model_provider=candidate.get('model_provider') or '',
                            codex_profile=candidate.get('codex_profile') or '')[0])
                        self.assertNotEqual(candidate.get('harness'), 'app')
                        self.assertNotEqual((candidate.get('model'), candidate.get('model_provider') or '', candidate.get('codex_profile') or ''),
                                            ('gpt-6.1-terra', '', ''))


for _name in list(CompanyChannelGateTests.__dict__):
    if _name.startswith('test_') and _name not in CompanyOperatorExemptionGateTests.__dict__:
        setattr(CompanyOperatorExemptionGateTests, _name, None)


class AgentPlanCompanyGateTests(CompanyChannelGateTests):
    def test_non_company_gate_and_structured_calls_reject_agentplan_before_side_effects(self):
        for fields in ({'model': 'agentplan/gpt-6.1-sol'},
                       {'model': 'aiden_gw/agentplan/gpt-6.1-sol'},
                       {'model': 'ark-connector/gpt-6.1-sol'},
                       {'model_provider': 'arkcli-agent-plan'},
                       {'model_provider': 'ark-connector'},
                       {'codex_profile': 'ark-connector'},
                       {'codex_profile': 'agent-plan-profile'}):
            for host in ('codex', 'claude', 'antigravity'):
                target = dict(host=host, model='gpt-6.1-sol', effort='low')
                target.update(fields)
                with (self.subTest(fields=fields, host=host),
                      patch.object(final_gate.app_server_bridge, 'resolve_codex_cli') as cli,
                      patch.object(final_gate, '_codex_gate_channel') as channel,
                      patch.object(final_gate.tempfile, 'TemporaryDirectory') as temp,
                      patch.object(final_gate, '_evaluate_via_antigravity_app') as app):
                    with self.assertRaisesRegex(RuntimeError, teams._AGENTPLAN_DISABLED_REASON):
                        final_gate._gate_command(target, '', Path('/unused'), '审核')
                    for cfg in (None, {}):
                        with self.assertRaisesRegex(RuntimeError, teams._AGENTPLAN_DISABLED_REASON):
                            final_gate.run_readonly_structured_call(target, '', '审核',
                                output_schema=final_gate.OUTPUT_SCHEMA, team_cfg=cfg)
                    cli.assert_not_called()
                    channel.assert_not_called()
                    temp.assert_not_called()
                    app.assert_not_called()

    def test_agentplan_candidate_never_reaches_background_call(self):
        for fields in ({'model': 'aiden_gw/agentplan/gpt-6.1-sol', 'model_provider': 'aiden_gw'},
                       {'model': 'gpt-6.1-sol', 'model_provider': 'arkcli-agent-plan'},
                       {'model': 'gpt-6.1-sol', 'codex_profile': 'agent-plan-profile'}):
            role = dict(self.aiden_gpt, fallback_channels=[], **fields)
            cfg = dict(self.company, roles=[role])
            with self.subTest(fields=fields), patch.object(final_gate, '_codex_gate_channel') as channel:
                self.assertEqual(final_gate._iter_company_role_candidates(cfg, effort='medium'), [])
                self.assertIsNone(async_code_review.select_reviewer_target('', team_cfg=cfg))
                self.assertTrue(final_gate.resolve_gate_target(cfg, '')['company_channel_unavailable'])
                channel.assert_not_called()

    def test_aiu_review_is_heterogeneous_with_gemini_writer(self):
        with patch.object(final_gate.app_server_bridge, 'is_aiden_model_in_cooldown',
                          side_effect=lambda model: model != 'aiden_gw/aiu-gpt-6.1-sol'):
            target = async_code_review.select_reviewer_target('', team_cfg=self.company,
                writer_models=[('aiden_gw/gemini-4-neon', 'codex')])
        self.assertEqual(target['model'], 'aiden_gw/aiu-gpt-6.1-sol')
        self.assertEqual(target['reviewer_family'], 'codex')
        self.assertTrue(target['heterogeneous'])

for _name in list(vars(CompanyChannelGateTests)):
    if _name.startswith('test_'):
        setattr(AgentPlanCompanyGateTests, _name, None)
