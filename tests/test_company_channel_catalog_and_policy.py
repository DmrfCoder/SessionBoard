from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import team_policy, teams
from scripts import sync_team_catalog


class CompanyChannelTests(unittest.TestCase):
    def setUp(self):
        catalog = teams.load_default_team_catalog()
        self.original, self.company = (
            next(preset for preset in catalog['presets'] if preset['id'] == preset_id)
            for preset_id in ('tiered-dev', 'tiered-dev-company')
        )

    def test_company_preset_preserves_role_structure_and_budgets(self):
        team_changes = {'id', 'name', 'roles', 'channel_policy', 'final_gate', 'research_route'}
        role_changes = {'host', 'harness', 'model', 'effort', 'model_provider', 'codex_profile'}
        self.assertEqual(
            {k: v for k, v in self.original.items() if k not in team_changes},
            {k: v for k, v in self.company.items() if k not in team_changes},
        )
        self.assertEqual(len(self.original['roles']), len(self.company['roles']))
        for original, company in zip(self.original['roles'], self.company['roles']):
            with self.subTest(role=original['id']):
                self.assertEqual(
                    {k: v for k, v in original.items() if k not in role_changes},
                    {k: v for k, v in company.items() if k not in role_changes},
                )
                self.assertEqual((company['host'], company['harness']), ('codex', 'cli'))
                if original['id'] == '3-1':
                    self.assertEqual((company['model'], company['model_provider'], company['codex_profile'],
                                      company['effort']), ('aiden_gw/gemini-4-neon', 'aiden_gw', '', 'xhigh'))
                else:
                    effort = 'high' if original['id'] == '2-2' else 'medium'
                    self.assertEqual((company['model'], company['model_provider'], company['codex_profile'],
                                      company['effort']), ('', '', 'ark-coding-plan', effort))
        self.assertEqual(self.company['final_gate'],
                         dict(enabled=True, host='codex', harness='cli', model='', effort='low', max_rejections=1))
        self.assertEqual(self.company['research_route'],
                         dict(mode='role', host='codex', harness='cli', model='', effort='medium'))
        catalog = teams.load_default_team_catalog()
        self.assertEqual(sync_team_catalog.validate_catalog(json.loads(json.dumps(catalog))), catalog)

    def test_additive_migration_preserves_existing_rows_with_pending_legacy_migration(self):
        for existing_company in (None, '{"id": "tiered-dev-company", "name": "我的公司编队"}'):
            with self.subTest(existing_company=existing_company), tempfile.TemporaryDirectory() as data:
                data = Path(data)
                teams.ensure_seeded(data)
                with closing(sqlite3.connect(data / 'teams.sqlite3')) as db:
                    with db:
                        db.execute("DELETE FROM team_meta WHERE key IN "
                                   "('seed_tiered_dev_company_v1', 'seed_tiered_dev_research_role_v1')")
                        db.execute("DELETE FROM team_presets WHERE preset_id='tiered-dev-company'")
                        custom = dict(self.original, name='我的编队', research_route=team_policy.LEGACY_TIERED_RESEARCH_ROUTE)
                        db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'",
                                   (json.dumps(custom, ensure_ascii=False, indent=3),))
                        if existing_company:
                            db.execute("INSERT INTO team_presets VALUES('tiered-dev-company', ?, 5, 1)",
                                       (existing_company,))
                    before = db.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
                    roles = db.execute("SELECT * FROM team_roles ORDER BY role_id").fetchall()
                    markers_sql = "SELECT * FROM team_meta WHERE key != '__sessions_rev__'"
                    markers = set(db.execute(markers_sql))
                    self.assertIn('tiered-dev-company', [p['id'] for p in teams.load_catalog(data)['presets']])
                    self.assertEqual(db.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone(),
                                     before)
                    self.assertEqual(db.execute("SELECT * FROM team_roles ORDER BY role_id").fetchall(), roles)
                    self.assertEqual(set(db.execute(markers_sql)) - markers,
                                     {('seed_tiered_dev_company_v1', '1')})
                    row = db.execute("SELECT spec_json FROM team_presets WHERE preset_id='tiered-dev-company'").fetchone()
                    self.assertIsNotNone(row)
                    if existing_company:
                        self.assertEqual(row[0], existing_company)
                    else:
                        self.assertEqual(json.loads(row[0]), self.company)

    def test_channel_schema_and_allowed_targets(self):
        self.assertFalse(teams.is_company_only_team(self.original))
        self.assertNotIn('channel_policy', self.original)
        self.assertEqual(teams.company_channel_on_unavailable(self.company), 'pause')
        self.assertEqual(teams.normalize_channel_policy(dict(mode='company_only', allowed_profiles=['ark', 'ark'])),
                         dict(mode='company_only', allowed_profiles=['ark'], allowed_providers=[], on_unavailable='pause'))
        for field in ('model_provider', 'codex_profile'):
            self.assertEqual(teams.validate_role_spec(dict(id='role'))[field], '')
            self.assertEqual(teams.validate_role_spec({'id': 'role', 'host': 'claude', field: 'ark'})[field], '')
            with self.assertRaises(ValueError):
                teams.validate_role_spec({'id': 'role', field: 'invalid/name'})
        with self.assertRaises(ValueError):
            teams.normalize_channel_policy(dict(allowed_profiles=['']))
        for target in (
            dict(model='aiden_gw/gemini-4-neon'),
            dict(model='agentplan/ark-code-latest', model_provider='volcengine-coding-plan'),
            dict(codex_profile='ark-coding-plan', profile_provider='volcengine-coding-plan'),
        ):
            self.assertEqual(teams.is_allowed_company_target(self.company, host='codex', **target), (True, ''))
        for target in (
            dict(host='antigravity'), dict(host='claude'), {},
            dict(model='gpt-6.2-sol'), dict(model='aiden_gw/team-gpt-6.1'),
            dict(codex_profile='unlisted', model='aiden_gw/gemini-4-neon'),
            dict(codex_profile='ark-coding-plan', profile_provider='openai'),
            dict(model='aiden_gw/gemini-4-neon', model_provider='volcengine-coding-plan'),
        ):
            with self.subTest(target=target):
                self.assertEqual(teams.is_allowed_company_target(self.original, **(dict(host='codex') | target)),
                                 (True, ''))
                allowed, reason = teams.is_allowed_company_target(self.company, **(dict(host='codex') | target))
                self.assertFalse(allowed)
                self.assertTrue(reason)

    def test_gate_and_research_channels_are_host_specific_and_optional(self):
        channels = dict(codex_profile='ark-coding-plan', model_provider='volcengine-coding-plan')
        for normalize, host, supported in (
            (teams.normalize_final_gate, 'auto', True),
            (teams.normalize_final_gate, 'codex', True),
            (teams.normalize_final_gate, 'claude', False),
            (teams.normalize_research_route, 'codex', True),
            (teams.normalize_research_route, 'claude', False),
        ):
            with self.subTest(normalize=normalize.__name__, host=host):
                base = normalize(dict(host=host))
                self.assertEqual(normalize(dict(host=host, **channels)), base | (channels if supported else {}))
                self.assertEqual(normalize(dict(host=host, codex_profile='', model_provider=None)), base)
                if supported:
                    for field in channels:
                        for invalid in ('invalid/name', 0):
                            with self.assertRaises(ValueError):
                                normalize({'host': host, field: invalid})

    def test_gate_and_research_channels_survive_catalog_round_trip(self):
        channels = dict(codex_profile='ark-coding-plan', model_provider='volcengine-coding-plan')
        settings = dict(
            final_gate=dict(self.company['final_gate'], **channels),
            research_route=dict(self.company['research_route'], **channels),
        )
        raw = dict(self.company, **settings)
        validated = teams.validate_team_config(raw)
        with tempfile.TemporaryDirectory() as data:
            teams.save_catalog({'presets': [raw]}, Path(data))
            stored = teams.load_catalog(Path(data))['presets'][0]
        for section, expected in settings.items():
            self.assertEqual(validated[section], expected)
            self.assertEqual(stored[section], expected)
            for field in channels:
                with self.subTest(section=section, field=field), self.assertRaises(ValueError):
                    teams.validate_team_config(raw | {section: expected | {field: 'invalid/name'}})

    def test_known_families_and_virtual_models(self):
        for model, expected in (
            ('agentplan/ark-code-latest', 'other'), ('ark-next', 'other'), ('auto', 'other'),
            ('custom-route', 'other'),
            ('doubao-seed', 'doubao'), ('seed-2', 'doubao'), ('deepseek-v4', 'deepseek'),
            ('glm-5', 'glm'), ('kimi-k2', 'kimi'), ('gemini-4-neon', 'gemini'),
        ):
            self.assertEqual(team_policy.model_family(model, 'codex'), expected)
        self.assertEqual(team_policy.model_family('', 'codex', codex_profile='ark-coding-plan'), 'other')
        self.assertEqual(team_policy.model_family('', 'codex', model_provider='volcengine-coding-plan'), 'other')
        self.assertFalse(team_policy.is_heterogeneous_pair('ark-code-latest', 'codex', 'gemini-4-neon', 'codex'))
        self.assertFalse(team_policy.is_heterogeneous_pair('', 'codex', 'gemini-4-neon', 'codex',
                                                          writer_codex_profile='ark-coding-plan'))
        self.assertTrue(team_policy.is_heterogeneous_pair('doubao-seed', 'codex', 'gemini-4-neon', 'codex'))

    def test_profile_routing_preserves_empty_model_and_never_falls_back(self):
        resolve = Mock(side_effect=AssertionError('explicit channels must not query fallback routes'))
        role = next(r for r in self.company['roles'] if r['id'] == '1-2')
        for policy in ({}, dict(company_only=True, team_cfg=self.company)):
            step = team_policy.resolve_step_route(role, action_mode='code', route_resolver=resolve, **policy)
            self.assertEqual(step, role)
            gate = team_policy.resolve_gate_abundant_override(
                host='codex', tier='light', explicit_model='', default_model='gpt-6.2-sol',
                codex_profile=role['codex_profile'], route_resolver=resolve, **policy,
            )
            self.assertEqual(gate, ('', {'codex_profile': 'ark-coding-plan'}))
        for model in ('gpt-6.2-sol', 'aiden_gw/team-gpt-6.1'):
            step = team_policy.resolve_step_route(
                dict(role, model=model, codex_profile=''), action_mode='code', team_cfg=self.company,
            )
            self.assertEqual(step['model'], '')
            self.assertIn('company_channel_unavailable', step)
            selected, extra = team_policy.resolve_gate_abundant_override(
                host='codex', tier='light', explicit_model=model, default_model='gpt-6.2-sol',
                team_cfg=self.company, route_resolver=resolve,
            )
            self.assertEqual(selected, '')
            self.assertIn('company_channel_unavailable', extra)
            abundant = team_policy.resolve_abundant_route(model=model, team_cfg=self.company, route_resolver=resolve)
            self.assertEqual(abundant['model'], '')
            self.assertTrue(abundant['unavailable_reason'])
        route = team_policy.resolve_abundant_route(
            model='agentplan/ark-code-latest', model_provider='volcengine-coding-plan', route_resolver=resolve,
        )
        self.assertEqual((route['model'], route['provider']), ('agentplan/ark-code-latest', 'volcengine-coding-plan'))
        resolve.assert_not_called()


if __name__ == '__main__':
    unittest.main()
