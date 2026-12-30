"""Comprehensive unit tests for tatai.core.team_policy."""
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_server_bridge
from tatai.core import async_code_review, final_gate, review_guard, team_policy, teams


def _codex_role(role_id='1-2', model='gpt-6.2-sol', **extra):
    return {
        'id': role_id,
        'mention': f'@{role_id}',
        'host': 'codex',
        'harness': 'cli',
        'model': model,
        'effort': 'medium',
        'permission_mode': 'write',
        'enabled': True,
        **extra,
    }


def _gemini_role(role_id='2-2', model='gemini-4-neon-high', **extra):
    return {
        'id': role_id,
        'mention': f'@{role_id}',
        'host': 'antigravity',
        'harness': 'app',
        'model': model,
        'effort': 'high',
        'permission_mode': 'read_only',
        'review_gate': role_id == '2-2',
        'enabled': True,
        **extra,
    }


def _code_step(role_id='2-1', changed_files=None, **extra):
    return {
        'role_id': role_id,
        'mention': f'@{role_id}',
        'action_mode': 'code',
        'permission_mode': 'write',
        'review_gate': False,
        'changed_files': list(changed_files or ['tatai/core/engine.py']),
        'slice_label': None,
        'scope_paths': list(changed_files or ['tatai/core/engine.py']),
        'verdict': None,
        'verdict_reason': '',
        'clean_reply': 'implemented change',
        'worker_error': False,
        'has_failure_signal': False,
        'blocked_or_waiting': False,
        **extra,
    }


def _review_step(role_id='2-2', verdict='PASS', verdict_reason='', scope_paths=None, **extra):
    return {
        'role_id': role_id,
        'mention': f'@{role_id}',
        'action_mode': 'review',
        'permission_mode': 'read_only',
        'review_gate': True,
        'changed_files': [],
        'slice_label': None,
        'scope_paths': list(scope_paths or ['tatai/core/engine.py']),
        'verdict': verdict,
        'verdict_reason': verdict_reason,
        'clean_reply': verdict_reason or f'VERDICT: {verdict}',
        'worker_error': False,
        'has_failure_signal': False,
        'blocked_or_waiting': False,
        **extra,
    }


class PathAndRiskClassificationTests(unittest.TestCase):
    def test_normalize_changed_path_preserves_dot_dirs_and_cleans_suffixes(self):
        self.assertEqual(team_policy.normalize_changed_path('./docs/guide.mdx'), 'docs/guide.mdx')
        self.assertEqual(team_policy.normalize_changed_path('./.github/workflows/ci.md'), '.github/workflows/ci.md')
        self.assertEqual(team_policy.normalize_changed_path('././src\\auth.py (已删除/还原)'), 'src/auth.py')
        self.assertEqual(team_policy.normalize_changed_path(None), '')
        self.assertEqual(team_policy.normalize_changed_path('   '), '')

    def test_low_risk_asset_classification_strict_vs_expanded(self):
        shared_low = (
            'README.md',
            './docs/guide.mdx',
            'web/styles/theme.scss',
            'web/panel.less',
            'web/i18n/zh-CN.json',
            'src/locales/en.yaml',
            'tests/test_ui.py',
            '__tests__/widget.ts',
            'pkg/foo_test.go',
            'crates/bar_test.rs',
            'src/ButtonTest.java',
            'src/PanelTest.kt',
            'ios/AppTests.swift',
            'docs/notes.txt (已删除/还原)',
        )
        for path in shared_low:
            with self.subTest(path=path):
                self.assertTrue(team_policy.is_low_risk_asset_path(path, allow_svg_and_readme=False))
                self.assertTrue(team_policy.is_low_risk_asset_path(path, allow_svg_and_readme=True))

        # svg & extensionless README/CHANGELOG are accepted only when allow_svg_and_readme=True
        for asset_only in ('assets/logo.svg', 'README', 'CHANGELOG', 'docs/README'):
            with self.subTest(asset_only=asset_only):
                self.assertFalse(team_policy.is_low_risk_asset_path(asset_only, allow_svg_and_readme=False))
                self.assertTrue(team_policy.is_low_risk_asset_path(asset_only, allow_svg_and_readme=True))

        never_low = (
            '',
            'tests',
            'tests/',
            'internal/agenttask',
            '.github/workflows/ci.md',
            './.github/workflows/README.md',
            'styles/auth.css',
            'locales/secrets.json',
            'README.py',
            'CHANGELOG.sh',
            'tatai/core/auth.py',
            'tatai/core/auth_test_helper.py',
            'tatai/core/final_gate.py',
            'package-lock.json',
        )
        for path in never_low:
            with self.subTest(never_low=path):
                self.assertFalse(team_policy.is_low_risk_asset_path(path, allow_svg_and_readme=False))
                self.assertFalse(team_policy.is_low_risk_asset_path(path, allow_svg_and_readme=True))

    def test_delegation_from_final_gate_and_review_guard(self):
        self.assertIs(final_gate._HIGH_RISK_PATH, team_policy.HIGH_RISK_PATH_RE)
        self.assertIs(final_gate._HIGH_RISK_DIRECTORY, team_policy.HIGH_RISK_DIRECTORY_RE)
        self.assertIs(final_gate._SENSITIVE_PATH_RE, team_policy.SENSITIVE_PATH_RE)
        self.assertFalse(review_guard._default_is_low_risk_path('.github/workflows/ci.md'))
        self.assertTrue(review_guard._default_is_low_risk_path('assets/logo.svg'))
        self.assertTrue(review_guard._default_is_low_risk_path('README'))
        self.assertFalse(final_gate._is_low_risk_asset_path('assets/logo.svg'))
        self.assertTrue(final_gate.is_high_risk_path('src/PaymentService.ts'))
        self.assertFalse(final_gate.is_high_risk_path('src/payload.py'))
        self.assertTrue(final_gate.has_sensitive_changes(['app/services/AuthService.kt']))
        self.assertFalse(final_gate.has_sensitive_changes(['docs/author.md']))
        self.assertTrue(team_policy.is_pure_doc_changes(['README.md', 'docs/guide.mdx (已删除/还原)']))
        self.assertFalse(team_policy.is_pure_doc_changes(['README.md', 'src/main.py']))


class UnifiedRouteResolverTests(unittest.TestCase):
    def test_classify_quota_pool(self):
        self.assertEqual(team_policy.classify_quota_pool('aiden_gw/gpt-6.1-sol', 'codex'), 'aiden_abundant')
        self.assertEqual(team_policy.classify_quota_pool('aiden_gw/team-gpt-6.1'), 'aiden_abundant')
        self.assertEqual(team_policy.classify_quota_pool('aiden_gw/gemini-4-neon-high', 'codex'), 'aiden_abundant')
        self.assertEqual(team_policy.classify_quota_pool('gemini-4-neon-medium', 'antigravity'), 'gemini_scarce')
        self.assertEqual(team_policy.classify_quota_pool('gpt-6.2-sol', 'codex'), 'codex_official')
        self.assertEqual(team_policy.classify_quota_pool('opus', 'claude'), 'claude_other')

    def test_resolve_abundant_route_tiers_and_unavailable(self):
        r_primary = team_policy.resolve_abundant_route(
            route_resolver=lambda official_model='gpt-6.2-sol': {
                'model': 'aiden_gw/gpt-6.1-sol',
                'provider': 'aiden_gw',
                'tier': 'aiden_primary',
                'fallback_from': None,
                'reason': 'aiden_primary_available',
            }
        )
        self.assertTrue(r_primary['use_abundant'])
        self.assertEqual(r_primary['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(r_primary['provider'], 'aiden_gw')
        self.assertEqual(r_primary['tier'], 'aiden_primary')
        self.assertIsNone(r_primary['unavailable_reason'])

        r_offline = team_policy.resolve_abundant_route(
            route_resolver=lambda official_model='gpt-6.2-sol': {
                'model': official_model,
                'provider': None,
                'tier': 'official',
                'fallback_from': None,
                'reason': 'aiden_gw_unavailable',
                'aiden_unavailable_reason': 'aiden_gw_unavailable',
            }
        )
        self.assertFalse(r_offline['use_abundant'])
        self.assertEqual(r_offline['model'], 'gpt-6.2-sol')
        self.assertEqual(r_offline['unavailable_reason'], 'aiden_gw_unavailable')

        r_no_cli = team_policy.resolve_abundant_route(codex_cli_available=False)
        self.assertFalse(r_no_cli['use_abundant'])
        self.assertEqual(r_no_cli['reason'], 'codex_cli_unavailable')

    def test_resolve_step_route_research_legacy_vs_custom_vs_role_mode(self):
        primary_resolver = lambda official_model='gpt-6.2-sol': {
            'model': 'aiden_gw/gpt-6.1-sol',
            'provider': 'aiden_gw',
            'tier': 'aiden_primary',
            'fallback_from': None,
            'reason': 'aiden_primary_available',
        }
        legacy_role = _gemini_role(
            '1-2',
            model='gemini-4-neon-medium',
            effort='medium',
            research_route_applied=dict(team_policy.LEGACY_TIERED_RESEARCH_ROUTE),
        )
        routed_legacy = team_policy.resolve_step_route(
            legacy_role, action_mode='research', route_resolver=primary_resolver,
        )
        self.assertEqual(routed_legacy['host'], 'codex')
        self.assertEqual(routed_legacy['harness'], 'cli')
        self.assertEqual(routed_legacy['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(routed_legacy['worker_binding_role_id'], '1-2#research')
        self.assertTrue(routed_legacy['research_aiden_offloaded'])
        self.assertEqual(routed_legacy['aiden_route_tier'], 'aiden_primary')

        custom_role = _gemini_role(
            '1-2',
            model='gemini-4-neon-high',
            effort='high',
            research_route_applied={
                'mode': 'custom', 'host': 'antigravity', 'harness': 'app',
                'model': 'gemini-4-neon-high', 'effort': 'high',
            },
        )
        routed_custom = team_policy.resolve_step_route(
            custom_role, action_mode='research', route_resolver=primary_resolver,
        )
        self.assertEqual(routed_custom['host'], 'antigravity')
        self.assertEqual(routed_custom['model'], 'gemini-4-neon-high')
        self.assertFalse(routed_custom.get('research_aiden_offloaded'))

        role_mode = _codex_role('1-2', model='gpt-6.2-sol')
        routed_role_mode = team_policy.resolve_step_route(
            role_mode, action_mode='research', route_resolver=primary_resolver,
        )
        self.assertEqual(routed_role_mode['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertTrue(routed_role_mode['research_aiden_offloaded'])

    def test_resolve_step_route_light_review_offloads_while_prod_review_stays_heterogeneous(self):
        primary_resolver = lambda official_model='gpt-6.2-sol': {
            'model': 'aiden_gw/gpt-6.1-sol',
            'provider': 'aiden_gw',
            'tier': 'aiden_primary',
            'fallback_from': None,
            'reason': 'aiden_primary_available',
        }
        agy_reviewer = _gemini_role('2-2', model='gemini-4-neon-high')
        offloaded = team_policy.resolve_step_route(
            agy_reviewer,
            action_mode='review',
            review_tier='light',
            all_low_risk_assets=True,
            review_round=1,
            warm_eligible=False,
            explicit_effort=None,
            route_resolver=primary_resolver,
        )
        self.assertEqual(offloaded['host'], 'codex')
        self.assertEqual(offloaded['harness'], 'cli')
        self.assertEqual(offloaded['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(offloaded['effort'], 'medium')
        self.assertEqual(offloaded['permission_mode'], 'read_only')
        self.assertEqual(offloaded['archive_mode'], 'read_only')
        self.assertEqual(offloaded['session_policy'], 'fresh')
        self.assertTrue(offloaded['review_aiden_offloaded'])

        # Production reviews NEVER offload to GPT
        for kwargs in (
            {'review_tier': 'standard', 'all_low_risk_assets': True, 'review_round': 1},
            {'review_tier': 'deep', 'all_low_risk_assets': False, 'review_round': 1},
            {'review_tier': 'light', 'all_low_risk_assets': False, 'review_round': 1},
            {'review_tier': 'light', 'all_low_risk_assets': True, 'review_round': 2},
            {'review_tier': 'light', 'all_low_risk_assets': True, 'warm_eligible': True},
            {'review_tier': 'light', 'all_low_risk_assets': True, 'explicit_effort': 'high'},
        ):
            with self.subTest(kwargs=kwargs):
                stayed = team_policy.resolve_step_route(
                    agy_reviewer, action_mode='review', route_resolver=primary_resolver, **kwargs
                )
                self.assertEqual(stayed['host'], 'antigravity')
                self.assertEqual(stayed['model'], 'gemini-4-neon-high')
                self.assertFalse(stayed.get('review_aiden_offloaded'))

    def test_resolve_step_route_code_ops_qa_and_rework_escalation(self):
        fallback_resolver = lambda official_model='gpt-6.2-sol': {
            'model': 'aiden_gw/team-gpt-6.1',
            'provider': 'aiden_gw',
            'tier': 'aiden_fallback',
            'fallback_from': 'aiden_gw/gpt-6.1-sol',
            'reason': 'primary_cooldown',
        }
        routed_ops = team_policy.resolve_step_route(
            _codex_role('1-2'), action_mode='ops', route_resolver=fallback_resolver,
        )
        self.assertEqual(routed_ops['model'], 'aiden_gw/team-gpt-6.1')
        self.assertEqual(routed_ops['aiden_route_tier'], 'aiden_fallback')
        self.assertEqual(routed_ops['aiden_fallback_from'], 'aiden_gw/gpt-6.1-sol')

        routed_qa = team_policy.resolve_step_route(
            _codex_role('qa', model=''), action_mode=None, route_resolver=fallback_resolver,
        )
        self.assertEqual(routed_qa['model'], 'aiden_gw/team-gpt-6.1')

        routed_rework = team_policy.resolve_step_route(
            _codex_role('1-2'), action_mode='code', is_rework=True, route_resolver=fallback_resolver,
        )
        self.assertEqual(routed_rework['model'], 'gpt-6.2-sol')
        self.assertTrue(routed_rework['aiden_61_rework_escalated'])

        # 2-1 stays on official gpt-6.2-sol
        routed_2_1 = team_policy.resolve_step_route(
            _codex_role('2-1'), action_mode='code', route_resolver=fallback_resolver,
        )
        self.assertEqual(routed_2_1['model'], 'gpt-6.2-sol')

    def test_resolve_gate_abundant_override(self):
        resolver = lambda official_model='gpt-6.2-sol': {
            'model': 'aiden_gw/gpt-6.1-sol',
            'provider': 'aiden_gw',
            'tier': 'aiden_primary',
            'fallback_from': None,
            'reason': 'aiden_primary_available',
        }
        m_light, extra_light = team_policy.resolve_gate_abundant_override(
            host='codex', tier='light', explicit_model='', default_model='gpt-6.2-sol', route_resolver=resolver,
        )
        self.assertEqual(m_light, 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(extra_light['model_provider'], 'aiden_gw')

        m_full, extra_full = team_policy.resolve_gate_abundant_override(
            host='codex', tier='full', explicit_model='', default_model='gpt-6.2-sol',
            allow_aiden_full=False, route_resolver=resolver,
        )
        self.assertEqual(m_full, 'gpt-6.2-sol')
        self.assertEqual(extra_full, {})

        m_full_allowed, extra_full_allowed = team_policy.resolve_gate_abundant_override(
            host='codex', tier='full', explicit_model='', default_model='gpt-6.2-sol',
            allow_aiden_full=True, route_resolver=resolver,
        )
        self.assertEqual(m_full_allowed, 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(extra_full_allowed['model_provider'], 'aiden_gw')


class DecideAutoChainNextTests(unittest.TestCase):
    def setUp(self):
        self.roles = {
            '3-1': _codex_role('3-1', permission_mode='read_only', can_delegate=True),
            '2-2': _gemini_role('2-2', model='gemini-4-neon-high'),
            '2-1': _codex_role('2-1', model='gpt-6.2-sol'),
            '1-2': _codex_role('1-2', model='gpt-6.2-sol'),
        }
        self.team_cfg = {'entry_role': '3-1', 'coordinator_role': '3-1', 'auto_chain': True}

    def test_failed_verification_wave_never_auto_reviews(self):
        for failure in ({'worker_error': 'failed'}, {'verification_passed': False},
                        {'has_failure_signal': True}):
            with self.subTest(failure=failure):
                self.assertIsNone(team_policy.decide_auto_chain_next(
                    wave_steps=[_code_step('2-1', ['src/engine.py'], **failure)],
                    team_cfg={**self.team_cfg, 'sync_auto_review': True},
                    current_role=self.roles['3-1'], write_role_ids={'2-1'}, roles=self.roles,
                    explicit_code_review_requested=True))

    def test_defer_intermediate_review_preserves_quality_boundaries(self):
        cases = [(['src/engine.py', 'tests/test_engine.py'], False, None),
                 (['src/engine.py'], True, 'auto_review'),
                 (['src/auth.py'], False, 'auto_review'),
                 (['src/migration.py'], False, 'auto_review'),
                 ([f'src/part{i}.py' for i in range(4)], False, None),
                 ([f'src/part{i}.py' for i in range(5)], False, 'auto_review')]
        for changed, explicit, expected in cases:
            with self.subTest(changed=changed, explicit=explicit):
                result = team_policy.decide_auto_chain_next(
                    wave_steps=[_code_step('2-1', changed)],
                    team_cfg={**self.team_cfg, 'sync_auto_review': True},
                    current_role=self.roles['3-1'], write_role_ids={'2-1'}, roles=self.roles,
                    explicit_code_review_requested=explicit, defer_intermediate_sync_review=True)
                self.assertEqual(result['action'] if result else None, expected)

    def test_code_wave_default_option_b_skips_sync_auto_review(self):
        decision = team_policy.decide_auto_chain_next(
            wave_steps=[_code_step('2-1', ['tests/test_engine.py', 'tatai/core/engine.py'])],
            team_cfg=self.team_cfg,
            current_role=self.roles['3-1'],
            write_role_ids={'2-1'},
            roles=self.roles,
        )
        self.assertIsNone(decision)

    def test_code_wave_auto_chains_when_explicit_code_review_requested_or_cfg_enabled(self):
        for extra_kw, cfg_override in (
            ({'explicit_code_review_requested': True}, {}),
            ({'explicit_code_review_requested': False}, {'sync_auto_review': True}),
        ):
            with self.subTest(extra_kw=extra_kw, cfg_override=cfg_override):
                decision = team_policy.decide_auto_chain_next(
                    wave_steps=[_code_step('2-1', ['tests/test_engine.py', 'tatai/core/engine.py'])],
                    team_cfg={**self.team_cfg, **cfg_override},
                    current_role=self.roles['3-1'],
                    write_role_ids={'2-1'},
                    roles=self.roles,
                    **extra_kw,
                )
                self.assertIsNotNone(decision)
                self.assertEqual(decision['action'], 'auto_review')
                self.assertEqual(decision['target_role_id'], '2-2')
                self.assertEqual(decision['mode'], 'review')
                # Production files prioritized before test files
                self.assertEqual(decision['scope_paths'], ['tatai/core/engine.py', 'tests/test_engine.py'])
                self.assertEqual(decision['auto_chained_from'], 'code_wave')
                self.assertEqual(decision['reason'], 'deterministic_post_code_review')

    def test_code_wave_pure_low_risk_assets_wakes_coordinator(self):
        decision = team_policy.decide_auto_chain_next(
            wave_steps=[_code_step('1-2', ['docs/guide.md', 'assets/logo.svg', 'README'])],
            team_cfg=self.team_cfg,
            current_role=self.roles['3-1'],
            write_role_ids={'1-2'},
            roles=self.roles,
            explicit_code_review_requested=True,
        )
        self.assertIsNone(decision)

    def test_review_revise_single_owner_auto_chains_to_rework(self):
        decision = team_policy.decide_auto_chain_next(
            wave_steps=[
                _review_step('2-2', verdict='PASS', scope_paths=['tatai/core/a.py']),
                _review_step('2-2', verdict='REVISE', verdict_reason='missing null guard', scope_paths=['tatai/core/b.py']),
            ],
            team_cfg=self.team_cfg,
            current_role=self.roles['3-1'],
            write_role_ids={'2-1#batch:1', '2-1#batch:2'},
            roles=self.roles,
            auto_rework_count=0,
            max_auto_rework=1,
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision['action'], 'auto_rework')
        self.assertEqual(decision['target_role_id'], '2-1')
        self.assertEqual(decision['mode'], 'code')
        self.assertEqual(decision['verify_mode'], 'targeted')
        self.assertEqual(decision['scope_paths'], ['tatai/core/b.py'])
        self.assertEqual(decision['auto_chained_from'], 'review_revise')

    def test_review_revise_multi_writer_or_max_rework_or_pass_returns_none(self):
        # Multiple distinct writers -> wake coordinator
        self.assertIsNone(
            team_policy.decide_auto_chain_next(
                wave_steps=[_review_step('2-2', verdict='REVISE', verdict_reason='fix bug')],
                team_cfg=self.team_cfg,
                current_role=self.roles['3-1'],
                write_role_ids={'1-2', '2-1'},
                roles=self.roles,
            )
        )
        # Rework budget exhausted -> wake coordinator
        self.assertIsNone(
            team_policy.decide_auto_chain_next(
                wave_steps=[_review_step('2-2', verdict='REVISE', verdict_reason='fix bug')],
                team_cfg=self.team_cfg,
                current_role=self.roles['3-1'],
                write_role_ids={'2-1'},
                roles=self.roles,
                auto_rework_count=1,
                max_auto_rework=1,
            )
        )
        # PASS -> wake coordinator cleanly once
        self.assertIsNone(
            team_policy.decide_auto_chain_next(
                wave_steps=[_review_step('2-2', verdict='PASS', verdict_reason='LGTM')],
                team_cfg=self.team_cfg,
                current_role=self.roles['3-1'],
                write_role_ids={'2-1'},
                roles=self.roles,
            )
        )
        # REVISE with empty findings -> wake coordinator
        self.assertIsNone(
            team_policy.decide_auto_chain_next(
                wave_steps=[_review_step('2-2', verdict='REVISE', verdict_reason='', clean_reply='')],
                team_cfg=self.team_cfg,
                current_role=self.roles['3-1'],
                write_role_ids={'2-1'},
                roles=self.roles,
            )
        )

    def test_all_safety_boundaries_return_none(self):
        base_kwargs = dict(
            wave_steps=[_code_step('2-1', ['tatai/core/engine.py'])],
            team_cfg=self.team_cfg,
            current_role=self.roles['3-1'],
            write_role_ids={'2-1'},
            roles=self.roles,
            explicit_code_review_requested=True,
        )
        self.assertIsNone(team_policy.decide_auto_chain_next(**{**base_kwargs, 'team_cfg': {'auto_chain': False}}))
        self.assertIsNone(team_policy.decide_auto_chain_next(**{**base_kwargs, 'gate_enabled': False}))
        self.assertIsNone(team_policy.decide_auto_chain_next(**{**base_kwargs, 'wave_steps': []}))
        self.assertIsNone(team_policy.decide_auto_chain_next(**{**base_kwargs, 'has_remaining_delegations': True}))
        self.assertIsNone(team_policy.decide_auto_chain_next(**{**base_kwargs, 'has_unanswered_followups': True}))
        self.assertIsNone(team_policy.decide_auto_chain_next(**{**base_kwargs, 'budget_exhausted': True}))
        self.assertIsNone(team_policy.decide_auto_chain_next(**{**base_kwargs, 'stage_budget_reached': True}))
        self.assertIsNone(team_policy.decide_auto_chain_next(**{**base_kwargs, 'already_reviewed_clean': True}))
        self.assertIsNone(
            team_policy.decide_auto_chain_next(
                **{**base_kwargs, 'wave_steps': [_code_step('2-1', ['a.py'], worker_error=True)]}
            )
        )
        self.assertIsNone(
            team_policy.decide_auto_chain_next(
                **{**base_kwargs, 'wave_steps': [_code_step('2-1', ['a.py'], blocked_or_waiting=True)]}
            )
        )
        self.assertIsNone(
            team_policy.decide_auto_chain_next(
                **{**base_kwargs, 'wave_steps': [_code_step('2-1', ['a.py'], has_failure_signal=True)]}
            )
        )


class ModelFamilyAndBTierBypassTests(unittest.TestCase):
    def test_model_family_strips_provider_prefix_and_maps_all_families(self):
        cases = (
            ('aiden_gw/gpt-6.1-sol', 'codex', 'codex'),
            ('aiden_gw/gpt-6.1-sol', '', 'codex'),
            ('aiden_gw/team-gpt-6.1', 'codex', 'codex'),
            ('  Aiden_GW/GPT-6.1-SOL  ', '', 'codex'),
            ('aiden_gw/gemini-4-neon-high', 'codex', 'gemini'),
            ('aiden_gw/neon-fast', 'codex', 'gemini'),
            ('gemini-4-neon-medium', 'antigravity', 'gemini'),
            ('neon-high', '', 'gemini'),
            ('claude-opus-4-6', 'claude', 'claude'),
            ('anthropic/claude-sonnet-4', '', 'claude'),
            ('opus', '', 'claude'),
            ('sonnet', '', 'claude'),
            ('haiku', '', 'claude'),
            ('gpt-6.2-sol', 'codex', 'codex'),
            ('team-gpt-6.1', '', 'codex'),
            ('codex-mini', '', 'codex'),
            ('o1', '', 'codex'),
            ('o3-pro', '', 'codex'),
            ('o4-mini', '', 'codex'),
            ('', 'antigravity', 'gemini'),
            ('custom-model', 'codex', 'codex'),
            (None, 'claude', 'claude'),
            ('doubao-1.5', '', 'other'),
            (None, None, 'other'),
        )
        for model, host, expected in cases:
            with self.subTest(model=model, host=host):
                self.assertEqual(team_policy.model_family(model, host), expected)

    def test_is_heterogeneous_pair(self):
        self.assertTrue(team_policy.is_heterogeneous_pair(
            'aiden_gw/gpt-6.1-sol', 'codex', 'aiden_gw/gemini-4-neon-high', 'codex',
        ))
        self.assertTrue(team_policy.is_heterogeneous_pair(
            'gpt-6.2-sol', 'codex', 'gemini-4-neon-high', 'antigravity',
        ))
        self.assertTrue(team_policy.is_heterogeneous_pair('opus', 'claude', 'gpt-6.2-sol', 'codex'))
        self.assertFalse(team_policy.is_heterogeneous_pair(
            'aiden_gw/gpt-6.1-sol', 'codex', 'gpt-6.2-sol', 'codex',
        ))
        self.assertFalse(team_policy.is_heterogeneous_pair(
            'gemini-4-neon-high', 'antigravity', 'aiden_gw/gemini-4-neon-medium', 'codex',
        ))
        self.assertFalse(team_policy.is_heterogeneous_pair('doubao-1.5', '', 'opus', 'claude'))
        self.assertFalse(team_policy.is_heterogeneous_pair('doubao-1.5', '', 'ark-pro', ''))

    def test_can_bypass_b_tier_final_gate_boundaries_and_guards(self):
        base = dict(
            changed_files=['tatai/core/engine.py', 'tatai/core/board.py', 'tests/test_engine.py'],
            changed_file_count=10,
            changed_lines=500,
            has_independent_review=True,
            has_heterogeneous_review=True,
            has_passing_verification=True,
        )
        self.assertEqual(team_policy.can_bypass_b_tier_final_gate(**base), (True, 'fast_track_b_tier_verified'))
        self.assertEqual(
            team_policy.can_bypass_b_tier_final_gate(**{**base, 'changed_lines': 0}),
            (True, 'fast_track_b_tier_verified'),
        )

        reject_overrides = (
            {'changed_file_count': 0},
            {'changed_file_count': 11},
            {'changed_file_count': None},
            {'changed_file_count': True},
            {'changed_lines': -1},
            {'changed_lines': 501},
            {'changed_lines': None},
            {'changed_lines': True},
            {'changed_files': []},
            {'changed_files': None},
            {'changed_files': ['tatai/core/final_gate.py']},
            {'changed_files': ['authn/identity.py']},
            {'unmet_required_count': 1},
            {'explicit_closing_request': True},
            {'commit_requested_uncommitted': True},
            {'has_independent_review': False},
            {'has_heterogeneous_review': False},
            {'has_passing_verification': False},
        )
        for override in reject_overrides:
            with self.subTest(override=override):
                self.assertEqual(
                    team_policy.can_bypass_b_tier_final_gate(**{**base, **override}),
                    (False, ''),
                )


class ReadonlyInquiryIntentTests(unittest.TestCase):
    def test_long_readonly_diagnosis_is_not_an_implementation_request(self):
        text = '请核对这条消息的处理耗时，解释等待时间偏长的原因。' + ('已有观察只用于排查和复盘，请看一下当前状态与证据。' * 12)
        self.assertGreater(len(text), 140)
        self.assertTrue(team_policy.is_light_readonly_inquiry(text))
        for text in ('请排查原因并修复代码', '分析后实现新机制', '核对状态，然后部署',
                     '解释原因并写入数据库', '设计方案改造编排', '看下原因，提交修改'):
            with self.subTest(text=text):
                self.assertFalse(team_policy.is_light_readonly_inquiry(text))
        self.assertFalse(team_policy.is_light_readonly_inquiry('解释状态。' * 1000))
        self.assertFalse(team_policy.is_light_readonly_inquiry('任意无指令文字'))


class EphemeralTempPathTests(unittest.TestCase):
    def test_system_roots_suffix_and_directory_boundaries(self):
        for root in ('/tmp', '/private/tmp', '/var/tmp', '/private/var/tmp',
                     '/var/folders', '/private/var/folders', '/dev/shm'):
            for path in (root, root + '/qa/out.apk', root + '/qa/a.py (已删除/还原)',
                         (root + '/qa/log.xml').replace('/', '\\')):
                with self.subTest(path=path):
                    self.assertTrue(team_policy.is_ephemeral_temp_path(path))
            self.assertFalse(team_policy.is_ephemeral_temp_path(root + '_helper/a.py'))
        for path in ('src/tmp_helper.py', 'tests/temp_fixture.py', 'tmp/helper.py',
                     'src/doc-fetch-resources-helper/a.py', 'src/.ui-audit-extra/a.py'):
            self.assertFalse(team_policy.is_ephemeral_temp_path(path))

    def test_artifact_segments_and_review_exclusion(self):
        artifacts = ['.ui-audit/a.py', '/repo/.ui-audit/screenshot.png',
                     'doc-fetch-resources/a.xml', 'sub/Doc-Fetch-Resources/a.py', '/tmp/qa/a.py']
        for path in artifacts:
            self.assertTrue(team_policy.is_ephemeral_temp_path(path))
        self.assertEqual(team_policy.real_code_files_for_async_review(
            [*artifacts, 'src/tmp_helper.py', 'src/tmp_helper.py']), ['src/tmp_helper.py'])

    def test_realpath_and_configured_temp_root_fail_open_for_oserror(self):
        realpath = team_policy.os.path.realpath
        with patch.object(team_policy.tempfile, 'gettempdir', return_value='/scratch/jobs'), \
             patch.object(team_policy.os.path, 'realpath', side_effect=lambda p:
                          '/tmp/target/a.py' if p == '/repo/link/a.py' else realpath(p)):
            self.assertTrue(team_policy.is_ephemeral_temp_path('/repo/link/a.py'))
            self.assertTrue(team_policy.is_ephemeral_temp_path('/scratch/jobs/a.py'))
            self.assertFalse(team_policy.is_ephemeral_temp_path('/scratch/jobs2/a.py'))
        with patch.object(team_policy.tempfile, 'gettempdir', side_effect=OSError), \
             patch.object(team_policy.os.path, 'realpath', side_effect=OSError):
            self.assertTrue(team_policy.is_ephemeral_temp_path('/tmp/a.py'))
            self.assertFalse(team_policy.is_ephemeral_temp_path('/repo/src/a.py'))


class DeferredReviewContractTests(unittest.TestCase):
    def trigger(self, **overrides):
        args = dict(changed_files=['src/basic.py'], changed_lines=1, tests_passed=True)
        return team_policy.should_trigger_async_code_review(**(args | overrides))

    def test_deferred_small_change_and_normal_threshold(self):
        self.assertEqual(self.trigger(), (False, 'below_threshold'))
        self.assertEqual(self.trigger(force_deferred=True), (True, 'deferred_sync_review'))

    def test_deferred_review_preserves_safety_preconditions(self):
        cases = [({'tests_passed': False}, 'tests_not_passed'),
                 ({'has_failure_signal': True}, 'tests_not_passed'),
                 ({'sync_review_already_ran': True}, 'already_reviewed_sync'),
                 ({'turn_read_only': True}, 'read_only'),
                 ({'changed_files': ['README.md', 'tests/test_basic.py']}, 'no_real_code_changes'),
                 ({'changed_files': []}, 'no_real_code_changes')]
        for overrides, reason in cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(self.trigger(force_deferred=True, **overrides), (False, reason))


class DiffSnapshotContractTests(unittest.TestCase):
    def test_empty_and_failed_snapshot_have_zero_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            for cwd, files in (('', ['src/a.py']), (tmp, []), (tmp, ['src/a.py'])):
                with patch.object(async_code_review, '_run_git', return_value=None):
                    result = async_code_review.capture_diff_snapshot(cwd, changed_files=files)
                self.assertEqual(result['raw_diff_chars'], 0)
                self.assertIs(result['truncated'], False)

    def test_snapshot_size_before_clipping_and_unlimited_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            def run_git(cwd, args, **kwargs):
                output = 'a' * 80 if args[0] == 'diff' and '--numstat' not in args else ''
                if args[0] == 'rev-parse':
                    output = 'a' * 40
                return subprocess.CompletedProcess(args, 0, stdout=output, stderr='')
            with patch.object(async_code_review, '_run_git', side_effect=run_git):
                for limit, truncated in ((40, True), (80, False), (100, False), (0, False), (-1, False)):
                    with self.subTest(limit=limit):
                        result = async_code_review.capture_diff_snapshot(
                            tmp, changed_files=['src/a.py'], max_diff_chars=limit)
                        self.assertEqual(result['raw_diff_chars'], 80)
                        self.assertIs(result['truncated'], truncated)
                        if truncated:
                            self.assertLessEqual(len(result['diff_text']), limit)
                        else:
                            self.assertEqual(len(result['diff_text']), 80)


class StickyRoleSourceContractTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(teams._invalidate_cache)
        self.data_dir = Path(temp.name) / 'data'
        preset = teams.tiered_dev_preset()
        self.cfg = dict(preset, mode='dynamic', entry_role='2-2', coordinator_role='3-1')
        teams.enable_team_session('source-test', self.cfg, virtual_root=True, data_dir=self.data_dir)

    def state(self):
        return teams.get_team_session('source-test', data_dir=self.data_dir)['state']

    def update(self, **updates):
        return teams.update_team_state('source-test', data_dir=self.data_dir, **updates)

    def test_default_valid_invalid_and_explicit_clear(self):
        self.assertIsNone(self.state()['sticky_role_source'])
        for source in teams.VALID_STICKY_ROLE_SOURCES:
            self.assertEqual(teams.normalize_sticky_role_source(source), source)
            self.assertEqual(self.update(sticky_role_id='3-1', sticky_role_source=source)['sticky_role_source'], source)
        for value in ('invalid', '', None, [], {}):
            self.assertIsNone(teams.normalize_sticky_role_source(value))
            self.assertIsNone(self.update(sticky_role_source=value)['sticky_role_source'])
        self.update(sticky_role_source='user_mention')
        self.assertIsNone(self.update(sticky_role_id=None)['sticky_role_source'])
        self.assertIsNone(self.update(sticky_role_source='proposal')['sticky_role_source'])

    def test_config_entry_pipeline_and_disabled_role_clear_both(self):
        configs = [dict(self.cfg, entry_role='3-1'), dict(self.cfg, mode='pipeline'),
                   dict(self.cfg, roles=[dict(role, enabled=False) if role['id'] == '3-1' else role
                                         for role in self.cfg['roles']])]
        for cfg in configs:
            with self.subTest(config=cfg.get('mode'), entry=cfg.get('entry_role')):
                teams.enable_team_session('source-test', self.cfg, data_dir=self.data_dir)
                self.update(sticky_role_id='3-1', sticky_role_source='proposal')
                teams.update_team_session_config('source-test', cfg, data_dir=self.data_dir)
                self.assertIsNone(self.state()['sticky_role_id'])
                self.assertIsNone(self.state()['sticky_role_source'])

    def test_enable_pipeline_and_disable_clear_both(self):
        self.update(sticky_role_id='3-1', sticky_role_source='auto_escalation')
        teams.enable_team_session('source-test', dict(self.cfg, mode='pipeline'), data_dir=self.data_dir)
        self.assertIsNone(self.state()['sticky_role_source'])
        self.update(sticky_role_id='3-1', sticky_role_source='user_mention')
        teams.disable_team_session('source-test', data_dir=self.data_dir)
        self.assertIsNone(self.state()['sticky_role_source'])
        self.assertIsNone(self.state()['sticky_role_id'])


if __name__ == '__main__':
    unittest.main()
