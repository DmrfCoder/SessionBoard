from contextlib import closing
import json
import copy
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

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
        role_changes = {'host', 'harness', 'model', 'effort', 'model_provider', 'codex_profile', 'fallback_channels'}
        ark_fallback = [{'model': 'aiden_gw/aiu-gpt-6.1-sol', 'model_provider': 'aiden_gw', 'codex_profile': '', 'effort': 'medium'}]
        expected_channels = {
            '3-1': ('aiden_gw/gemini-4-neon', 'aiden_gw', '', 'xhigh', None),
            '2-2': ('aiden_gw/gemini-4-neon', 'aiden_gw', '', 'high', None),
            '2-1': ('aiden_gw/gpt-6.1-sol', 'aiden_gw', '', 'medium', ark_fallback),
            '1-2': ('aiden_gw/gpt-6.1-sol', 'aiden_gw', '', 'medium', ark_fallback),
            'operator': ('gpt-6.1-terra', '', '', 'medium', [dict(model='aiden_gw/gpt-6.1-terra', model_provider='aiden_gw', codex_profile='', effort='medium'), *ark_fallback]),
            'qa': ('aiden_gw/gpt-6.1-sol', 'aiden_gw', '', 'medium', ark_fallback),
        }
        batch_rule = '远程 SSH、查库或读日志须合并为 1–2 次批量脚本一次拉齐，严禁逐条发零散命令或用终端做时间换算。'
        self.assertEqual(
            {k: v for k, v in self.original.items() if k not in team_changes},
            {k: v for k, v in self.company.items() if k not in team_changes},
        )
        self.assertEqual(len(self.original['roles']) + 1, len(self.company['roles']))
        self.assertEqual([r['id'] for r in self.company['roles']], ['3-1', '2-2', '2-1', '1-2', 'operator', 'qa', 'deepseek'])
        for original, company in zip(self.original['roles'], self.company['roles']):
            with self.subTest(role=original['id']):
                ignored = role_changes | ({'prompt'} if original['id'] == 'operator' else set())
                self.assertEqual(
                    {k: v for k, v in original.items() if k not in ignored},
                    {k: v for k, v in company.items() if k not in ignored},
                )
                if original['id'] == 'operator':
                    for token in ('chrome_devtools', 'chrome_isolated', 'node_repl', 'DevToolsActivePort', '.ui-audit/'):
                        self.assertIn(token, company['prompt'])
                self.assertEqual((company['host'], company['harness']), ('codex', 'app' if company['id'] == 'operator' else 'cli'))
                exp_model, exp_provider, exp_profile, exp_effort, exp_fallbacks = expected_channels[original['id']]
                self.assertEqual(
                    (company['model'], company['model_provider'], company['codex_profile'], company['effort']),
                    (exp_model, exp_provider, exp_profile, exp_effort),
                )
                if exp_fallbacks is None:
                    self.assertNotIn('fallback_channels', company)
                else:
                    self.assertEqual(company.get('fallback_channels'), exp_fallbacks)
                if original['id'] in ('2-1', '1-2'):
                    self.assertIn(batch_rule, original['prompt'])
                    self.assertIn(batch_rule, company['prompt'])
                for target in teams.role_company_channel_targets(company)[1 if company['id'] == 'operator' else 0:]:
                    self.assertEqual(
                        teams.is_allowed_company_target(
                            self.company,
                            host='codex',
                            model=target['model'],
                            model_provider=target['model_provider'],
                            codex_profile=target['codex_profile'],
                        ),
                        (True, ''),
                    )
        deepseek = self.company['roles'][-1]
        self.assertEqual(deepseek, dict(
            id='deepseek', mention='deepseek', name='公司合规模型', color='#d97706', host='codex',
            harness='cli', model='aiden_gw/ark-deepseek-v4.1-flash-1214', model_provider='aiden_gw',
            codex_profile='', effort='max', level='', permission_mode='write', archive_mode='auto',
            session_policy='auto', can_delegate=False, review_gate=False, pause_after=False,
            enabled=True, optional=False, manual_only=True,
            prompt='公司合规模型（M4，仅限用户手动 @ 触发）。在公司渠道内独立响应用户直接点名的分析、问答、研发或排查任务，不主动发起委派，平时不参与编队自动调度。',
        ))
        self.assertNotIn('fallback_channels', deepseek)
        self.assertEqual(teams.is_allowed_company_target(
            self.company, host=deepseek['host'], model=deepseek['model'],
            model_provider=deepseek['model_provider'], codex_profile=deepseek['codex_profile']), (True, ''))
        self.assertFalse(teams.is_company_operator_app_exempt(self.company, dict(deepseek, harness='app')))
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

    def test_private_claude_v2_matches_jingang_nine_role_channels(self):
        catalog = teams.load_default_team_catalog()
        self.assertEqual([p['id'] for p in catalog['presets']],
                         ['tiered-dev', 'tiered-dev-claude', 'tiered-dev-company'])
        claude = catalog['presets'][1]
        self.assertEqual(claude['name'], '私人claude 职级梯队')
        self.assertEqual([r['id'] for r in claude['roles']],
                         ['3-1', '2-2', '2-1', '1-2', 'operator', 'qa', '3-1-gemini', 'designer', 'ui-reviewer'])
        self.assertEqual(claude['final_gate'], dict(enabled=True, host='antigravity', harness='cli',
                                                  model='', effort='medium', max_rejections=2))
        self.assertEqual(claude['research_route'], dict(mode='custom', host='antigravity', harness='auto',
                                                      model='gemini-4-neon-medium', effort='medium'))
        expected = [('claude', 'cli', 'fable', 'high'), ('claude', 'cli', 'fable', 'medium'),
                    ('codex', 'cli', 'gpt-6.2-sol', 'high'), ('codex', 'cli', 'gpt-6.2-sol', 'medium'),
                    ('codex', 'app', 'gpt-6.1-terra', 'medium'), ('codex', 'cli', 'gpt-6.2-sol', 'medium'),
                    ('antigravity', 'auto', 'gemini-4-neon-xhigh', 'xhigh'),
                    ('claude', 'cli', 'fable', 'high'), ('claude', 'cli', 'opus', 'high')]
        self.assertEqual([(r['host'], r['harness'], r['model'], r['effort']) for r in claude['roles']], expected)
        self.assertEqual((claude['mode'], claude['coordinator_role'], claude['entry_role'], claude['max_hops'],
                          claude['max_revisions'], claude['max_role_cycles'], claude['stage_budget_minutes'],
                          claude['stage_budget_uncached_tokens'], claude['auto_resume_on_restart']),
                         ('dynamic', '3-1', '2-2', 20, 2, 3, 90, 10000000, True))
        roles = {r['id']: r for r in claude['roles']}
        self.assertFalse(roles['3-1-gemini']['enabled'])
        self.assertTrue(roles['3-1-gemini']['optional'])
        for role_id in ('qa', 'designer', 'ui-reviewer'):
            self.assertEqual(roles[role_id]['archive_mode'], 'read_only')
        self.assertTrue(roles['ui-reviewer']['review_gate'])
        self.assertEqual(roles['ui-reviewer']['permission_mode'], 'read_only')
        self.assertTrue(roles['qa']['optional'])

    def _exercise_claude_v2_migration(self, current, duplicate=None):
        with tempfile.TemporaryDirectory() as data:
            data = Path(data)
            teams.ensure_seeded(data)
            with closing(teams._open_db(data, write=True)) as db, db:
                db.execute("DELETE FROM team_meta WHERE key IN "
                           "('seed_tiered_dev_claude_v2', 'seed_tiered_dev_research_role_v1')")
                db.execute("UPDATE team_presets SET spec_json=?, updated_at=1 WHERE preset_id='tiered-dev-claude'",
                           (json.dumps(current, ensure_ascii=False, indent=3),))
                if duplicate is not None:
                    db.execute('INSERT INTO team_presets VALUES(?,?,?,?)',
                               ('tiered-dev-2', json.dumps(duplicate, ensure_ascii=False, indent=3), 3, 1))
                db.execute('INSERT INTO team_presets VALUES(?,?,?,?)',
                           ('custom', '{"id":"custom","name":"保留"}', 4, 1))
                before = {r['preset_id']: tuple(r) for r in db.execute('SELECT * FROM team_presets')}
                role_rows = [tuple(r) for r in db.execute('SELECT * FROM team_roles')]
            teams.ensure_seeded(data)
            with closing(teams._open_db(data)) as db:
                after = {r['preset_id']: tuple(r) for r in db.execute('SELECT * FROM team_presets')}
                markers = dict(db.execute('SELECT key, value FROM team_meta'))
                self.assertEqual(markers['seed_tiered_dev_claude_v2'], '1')
                self.assertNotIn('seed_tiered_dev_research_role_v1', markers)
                self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM team_roles')], role_rows)
                for preset_id in ('tiered-dev', 'tiered-dev-company', 'custom'):
                    self.assertEqual(after[preset_id], before[preset_id])
            # Run the same migration again, without allowing pending legacy rewrites.
            with closing(teams._open_db(data, write=True)) as db, db:
                db.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_claude_v2'")
            teams.ensure_seeded(data)
            with closing(teams._open_db(data)) as db:
                self.assertEqual({r['preset_id']: tuple(r) for r in db.execute('SELECT * FROM team_presets')}, after)
            return before, after

    def test_fresh_claude_v2_and_frozen_v1_baseline(self):
        v2 = teams.load_default_team_catalog()['presets'][1]
        with tempfile.TemporaryDirectory() as data:
            catalog = teams.load_catalog(Path(data))
            self.assertEqual(catalog['presets'][1], v2)
        v1 = teams._tiered_dev_claude_v1_preset()
        self.assertEqual(len(v1['roles']), 6)
        self.assertEqual([(r['host'], r['model'], r['effort']) for r in v1['roles'][:2]],
                         [('claude', 'opus', 'max'), ('claude', 'opus', 'high')])
        v1['roles'].clear()
        self.assertEqual(len(teams._tiered_dev_claude_v1_preset()['roles']), 6)

    def test_invalid_claude_spec_and_duplicate_do_not_trigger_cleanup(self):
        v2 = teams.load_default_team_catalog()['presets'][1]
        duplicate = dict(v2, id='tiered-dev-2', name='职级研发梯队-claude版')
        for current in ([], {'id': 'tiered-dev-claude', 'roles': []}):
            with self.subTest(current=current):
                before, after = self._exercise_claude_v2_migration(current, duplicate)
                self.assertEqual(after['tiered-dev-claude'], before['tiered-dev-claude'])
                self.assertEqual(after['tiered-dev-2'], before['tiered-dev-2'])
        for duplicate in ([], {'id': 'tiered-dev-2', 'name': '职级研发梯队-claude版', 'roles': []}):
            with self.subTest(duplicate=duplicate):
                before, after = self._exercise_claude_v2_migration(v2, duplicate)
                self.assertEqual(after['tiered-dev-2'], before['tiered-dev-2'])

    def test_claude_v1_upgrades_and_exact_v2_duplicate_is_removed(self):
        v2 = teams.load_default_team_catalog()['presets'][1]
        duplicate = dict(v2, id='tiered-dev-2', name='职级研发梯队-claude版')
        for current in (teams._tiered_dev_claude_v1_preset(), v2):
            for extra in (None, duplicate):
                with self.subTest(version=current['roles'][0]['model'], duplicate=extra is not None):
                    _, after = self._exercise_claude_v2_migration(current, extra)
                    self.assertEqual(json.loads(after['tiered-dev-claude'][1]), v2)
                    self.assertNotIn('tiered-dev-2', after)

    def test_claude_user_changes_prevent_upgrade_and_duplicate_cleanup(self):
        v2 = teams.load_default_team_catalog()['presets'][1]
        duplicate = dict(v2, id='tiered-dev-2', name='职级研发梯队-claude版')
        for source in (teams._tiered_dev_claude_v1_preset(), v2):
            for change in ('name', 'prompt', 'model', 'route', 'role'):
                current = copy.deepcopy(source)
                if change == 'name':
                    current['name'] = '我的 Claude'
                elif change == 'prompt':
                    current['roles'][0]['prompt'] += ' 用户要求'
                elif change == 'model':
                    current['roles'][0]['model'] = 'custom-model'
                elif change == 'route':
                    current['research_route']['model'] = 'custom-model'
                else:
                    current['roles'].pop()
                with self.subTest(source=source['roles'][0]['model'], change=change):
                    before, after = self._exercise_claude_v2_migration(current, duplicate)
                    self.assertEqual(after['tiered-dev-claude'], before['tiered-dev-claude'])
                    self.assertEqual(after['tiered-dev-2'], before['tiered-dev-2'])

    def test_claude_duplicate_customizations_are_preserved_after_v1_upgrade(self):
        v2 = teams.load_default_team_catalog()['presets'][1]
        for change in ('name', 'prompt', 'model', 'route', 'role', 'budget', 'enabled'):
            duplicate = copy.deepcopy(dict(v2, id='tiered-dev-2', name='职级研发梯队-claude版'))
            if change == 'name':
                duplicate['name'] += ' 自定义'
            elif change == 'prompt':
                duplicate['roles'][0]['prompt'] += ' 用户要求'
            elif change == 'model':
                duplicate['roles'][0]['model'] = 'custom-model'
            elif change == 'route':
                duplicate['research_route']['model'] = 'custom-model'
            elif change == 'role':
                duplicate['roles'].pop()
            elif change == 'budget':
                duplicate['max_hops'] = 21
            else:
                duplicate['roles'][6]['enabled'] = True
            with self.subTest(change=change):
                before, after = self._exercise_claude_v2_migration(teams._tiered_dev_claude_v1_preset(), duplicate)
                self.assertEqual(json.loads(after['tiered-dev-claude'][1]), v2)
                self.assertEqual(after['tiered-dev-2'], before['tiered-dev-2'])

    def test_trio_additive_migration_renames_only_factory_names_and_is_idempotent(self):
        for custom_names in (False, True):
            with self.subTest(custom_names=custom_names), tempfile.TemporaryDirectory() as data:
                data = Path(data)
                teams.ensure_seeded(data)
                original = dict(self.original, name='我的私人编队' if custom_names else '研发职级梯队')
                company = dict(self.company, name='我的公司编队' if custom_names else '研发职级梯队（公司渠道）')
                original['roles'][0]['prompt'] = '保留自定义职责'
                custom_json = '{"id":"custom","name":"自定义","opaque":true}'
                with closing(teams._open_db(data, write=True)) as db, db:
                    db.execute("DELETE FROM team_meta WHERE key IN "
                               "('seed_tiered_dev_trio_v1', 'seed_tiered_dev_research_role_v1')")
                    db.execute('DELETE FROM team_presets')
                    db.executemany('INSERT INTO team_presets VALUES(?,?,?,?)', [
                        ('tiered-dev', json.dumps(original, ensure_ascii=False), 4, 1),
                        ('custom', custom_json, 5, 2),
                        ('tiered-dev-company', json.dumps(company, ensure_ascii=False), 6, 3)])
                    roles = [tuple(r) for r in db.execute('SELECT * FROM team_roles ORDER BY role_id')]
                teams.ensure_seeded(data)
                with closing(teams._open_db(data)) as db:
                    rows = [tuple(r) for r in db.execute('SELECT * FROM team_presets ORDER BY sort_order')]
                    self.assertEqual([r[0] for r in rows],
                                     ['tiered-dev', 'tiered-dev-claude', 'custom', 'tiered-dev-company'])
                    self.assertEqual([r[2] for r in rows], [4, 5, 6, 7])
                    expected = dict(original, name=original['name'] if custom_names else '私人gemini 职级梯队')
                    self.assertEqual(json.loads(rows[0][1]), expected)
                    self.assertEqual(json.loads(rows[-1][1])['name'],
                                     company['name'] if custom_names else '公司gemini 职级梯队')
                    self.assertEqual(rows[2], ('custom', custom_json, 6, 2))
                    self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM team_roles ORDER BY role_id')], roles)
                    markers = dict(db.execute("SELECT key, value FROM team_meta WHERE key != '__sessions_rev__'"))
                    self.assertEqual(markers['seed_tiered_dev_trio_v1'], '1')
                    self.assertNotIn('seed_tiered_dev_research_role_v1', markers)
                # Re-run the additive migration with its marker removed; no duplicate or reorder.
                with closing(teams._open_db(data, write=True)) as db, db:
                    db.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_trio_v1'")
                teams.ensure_seeded(data)
                with closing(teams._open_db(data)) as db:
                    self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM team_presets ORDER BY sort_order')], rows)

    def test_trio_additive_migration_without_anchor_or_seed_marker(self):
        for existing_row in ('preset', 'role', 'none'):
            with self.subTest(existing_row=existing_row), tempfile.TemporaryDirectory() as data:
                data = Path(data)
                with closing(teams._open_db(data, write=True)) as db, db:
                    if existing_row == 'preset':
                        db.execute('INSERT INTO team_presets VALUES(?,?,?,?)',
                                   ('custom', '{"id":"custom","name":"我的编队"}', 8, 1))
                    elif existing_row == 'role':
                        db.execute('INSERT INTO team_roles VALUES(?,?,?,?)',
                                   ('custom', '{"id":"custom"}', 8, 1))
                teams.ensure_seeded(data)
                with closing(teams._open_db(data)) as db:
                    rows = [tuple(r) for r in db.execute('SELECT * FROM team_presets ORDER BY sort_order')]
                    markers = dict(db.execute('SELECT key, value FROM team_meta'))
                    self.assertIn('seed_tiered_dev_trio_v1', markers)
                    self.assertIn('seed_tiered_dev_company_v1', markers)
                    if existing_row == 'none':
                        self.assertEqual([r[0] for r in rows],
                                         ['tiered-dev', 'tiered-dev-claude', 'tiered-dev-company'])
                        self.assertEqual([r[2] for r in rows], [0, 1, 2])
                    else:
                        self.assertNotIn('seed_v1', markers)
                        self.assertEqual(rows[-1][0], 'tiered-dev-claude')
                        if existing_row == 'preset':
                            self.assertEqual(rows[0], ('custom', '{"id":"custom","name":"我的编队"}', 8, 1))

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
            dict(model='aiden_gw/aiu-gpt-6.1-sol', model_provider='aiden_gw'),
        ):
            self.assertEqual(teams.is_allowed_company_target(self.company, host='codex', **target), (True, ''))
        for target in (
            dict(model='agentplan/ark-code-latest', model_provider='aiden_gw'),
            dict(model='gpt-6.1-sol', model_provider='arkcli-agent-plan'),
            dict(codex_profile='ark-coding-plan', profile_provider='volcengine-coding-plan'),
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

    def test_fallback_channels_validation_and_target_resolution(self):
        # Empty / omitted / all-empty items omit fallback_channels for backward compatibility.
        for raw_fallbacks in (None, [], [{'model': '', 'model_provider': '', 'codex_profile': '', 'effort': ''}]):
            spec = teams.validate_role_spec({'id': 'dev', 'host': 'codex', 'fallback_channels': raw_fallbacks})
            self.assertNotIn('fallback_channels', spec)

        # Non-codex hosts ignore fallback_channels entirely.
        for host in ('claude', 'antigravity'):
            spec = teams.validate_role_spec({
                'id': 'dev',
                'host': host,
                'fallback_channels': [{'model': 'gpt-6.2-sol', 'codex_profile': 'invalid/name', 'effort': 'bogus'}],
            })
            self.assertNotIn('fallback_channels', spec)

        # Deduping preserving order + skipping empty entries + stripping whitespace.
        entry_a = {'model': ' gpt-6.2-sol ', 'model_provider': '', 'codex_profile': 'ark-coding-plan', 'effort': 'MEDIUM'}
        entry_b = {'model': 'aiden_gw/aiu-gpt-6.1-sol', 'model_provider': 'aiden_gw', 'codex_profile': '', 'effort': ''}
        spec = teams.validate_role_spec({
            'id': 'dev',
            'host': 'codex',
            'model': 'aiden_gw/gpt-6.1-sol',
            'model_provider': 'aiden_gw',
            'effort': 'high',
            'fallback_channels': [
                {'model': '', 'model_provider': '', 'codex_profile': ''},
                entry_a,
                dict(entry_a),
                entry_b,
            ],
        })
        self.assertEqual(spec['fallback_channels'], [
            {'model': 'gpt-6.2-sol', 'model_provider': '', 'codex_profile': 'ark-coding-plan', 'effort': 'medium'},
            {'model': 'aiden_gw/aiu-gpt-6.1-sol', 'model_provider': 'aiden_gw', 'codex_profile': '', 'effort': ''},
        ])

        # role_company_channel_targets preserves order and inherits primary effort when fallback effort is empty.
        self.assertEqual(teams.role_company_channel_targets(spec), [
            {'model': 'aiden_gw/gpt-6.1-sol', 'model_provider': 'aiden_gw', 'codex_profile': '', 'effort': 'high'},
            {'model': 'gpt-6.2-sol', 'model_provider': '', 'codex_profile': 'ark-coding-plan', 'effort': 'medium'},
            {'model': 'aiden_gw/aiu-gpt-6.1-sol', 'model_provider': 'aiden_gw', 'codex_profile': '', 'effort': 'high'},
        ])

        # Invalid payloads raise ValueError.
        invalid_payloads = [
            'not-a-list',
            ['not-a-dict'],
            [{'model': f'm-{i}', 'codex_profile': 'ark-coding-plan'} for i in range(5)],
            [{'model': 'gpt-6.2-sol', 'model_provider': 'invalid/provider'}],
            [{'model': 'gpt-6.2-sol', 'codex_profile': 'invalid/profile'}],
            [{'model': 'gpt-6.2-sol', 'codex_profile': 'ark-coding-plan', 'effort': 'max'}],
        ]
        for bad in invalid_payloads:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                teams.validate_role_spec({'id': 'dev', 'host': 'codex', 'fallback_channels': bad})

        # Catalog save/load round-trip preserves fallback_channels.
        with tempfile.TemporaryDirectory() as data:
            teams.save_catalog({'presets': [self.company]}, Path(data))
            stored = teams.load_catalog(Path(data))['presets'][0]
        self.assertEqual(stored, self.company)

    def test_profile_routing_preserves_empty_model_and_never_falls_back(self):
        resolve = Mock(side_effect=AssertionError('explicit channels must not query fallback routes'))
        role = next(r for r in self.company['roles'] if r['id'] == '1-2')
        profile_role = dict(role, model='', model_provider='', codex_profile='ark-coding-plan')
        custom = dict(self.company, channel_policy=dict(mode='company_only',
                      allowed_providers=['custom-company'], allowed_profiles=['ark-coding-plan']))
        for policy in ({}, dict(company_only=True, team_cfg=custom)):
            step = team_policy.resolve_step_route(profile_role, action_mode='code', route_resolver=resolve, **policy)
            self.assertEqual(step, profile_role)
            gate = team_policy.resolve_gate_abundant_override(
                host='codex', tier='light', explicit_model='', default_model='gpt-6.2-sol',
                codex_profile=profile_role['codex_profile'], route_resolver=resolve, **policy,
            )
            self.assertEqual(gate, ('', {'codex_profile': 'ark-coding-plan'}))
        for model in ('gpt-6.2-sol', 'aiden_gw/team-gpt-6.1'):
            step = team_policy.resolve_step_route(
                dict(role, model=model, model_provider='', codex_profile=''), action_mode='code', team_cfg=self.company,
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
            model='company-code-latest', model_provider='custom-company', route_resolver=resolve,
        )
        self.assertEqual((route['model'], route['provider']), ('company-code-latest', 'custom-company'))
        resolve.assert_not_called()

    def test_validate_company_session_config_and_full_serialization(self):
        # Valid company team and ordinary private team pass; disabled non-codex role in company team also passes.
        teams.validate_company_session_config(self.company)
        teams.validate_company_session_config(self.original)
        disabled_private = copy.deepcopy(self.company)
        disabled_private['roles'].append(dict(self.original['roles'][0], id='opt-agy', mention='opt-agy', enabled=False))
        teams.validate_company_session_config(disabled_private)

        # Misconfigured company-locked team with enabled antigravity/claude role raises ValueError.
        mismatched = dict(self.original, channel_policy=copy.deepcopy(self.company['channel_policy']))
        with self.assertRaisesRegex(ValueError, r'锁定了公司渠道.*@3-1.*@2-2'):
            teams.validate_company_session_config(mismatched)

        # Full serialization exposes channel_policy for company sessions only and omits it from slim payloads.
        with tempfile.TemporaryDirectory() as data:
            data = Path(data)
            teams.enable_team_session('sid-company', self.company, virtual_root=True, data_dir=data)
            teams.enable_team_session('sid-private', self.original, virtual_root=True, data_dir=data)
            full_company = teams.public_session_info('sid-company', data_dir=data)
            slim_company = teams.public_session_info('sid-company', data_dir=data, slim=True)
            full_private = teams.public_session_info('sid-private', data_dir=data)
            self.assertEqual(full_company['channel_policy'], self.company['channel_policy'])
            self.assertNotIn('channel_policy', slim_company)
            self.assertNotIn('channel_policy', full_private)

    def test_team_handlers_reject_company_locked_non_codex_payloads(self):
        import threading
        from unittest.mock import patch
        from tatai.web.handlers.teams import TeamHandlers

        mismatched = dict(self.original, channel_policy=copy.deepcopy(self.company['channel_policy']))

        class FakeHandler(TeamHandlers):
            def __init__(self, body):
                self._body = body
                self.sent = []
                self.server = Mock(lock=threading.Lock(), sessions={'sid-1': {'session_id': 'sid-1', 'cwd': ''}})

            def read_browser_json(self, _limit):
                return self._body

            def send_json(self, code, data):
                self.sent.append((code, data))

        create_handler = FakeHandler({})
        create_handler.handle_create_team_session({'prompt': 'test', 'team': mismatched})
        self.assertEqual(create_handler.sent[0][0], 400)
        self.assertIn('锁定了公司渠道', create_handler.sent[0][1]['error'])

        for action, already_team in (('enable', False), ('update', True)):
            with self.subTest(action=action), patch.object(teams, 'is_team_session', return_value=already_team):
                h = FakeHandler({'action': action, 'team': mismatched})
                h.handle_session_team_action('sid-1')
                self.assertEqual(h.sent[0][0], 400)
                self.assertIn('锁定了公司渠道', h.sent[0][1]['error'])


if __name__ == '__main__':
    unittest.main()


class OperatorPersonalAppPolicyTests(unittest.TestCase):
    def setUp(self):
        self.cfg = next(p for p in teams.load_default_team_catalog()['presets'] if p['id'] == 'tiered-dev-company')
        self.role = next(r for r in self.cfg['roles'] if r['id'] == 'operator')

    def test_research_identity_and_blocked_step_fallback_matrix(self):
        self.assertTrue(teams.is_operator_personal_app_channel(self.cfg, self.role))
        self.assertTrue(teams.is_company_operator_app_exempt(self.cfg, self.role, action_mode='research'))
        routed = team_policy.resolve_step_route(self.role, action_mode='research', team_cfg=self.cfg)
        self.assertEqual(routed['harness'], 'app')
        cases = [('review', {}), ('plan', {}), ('research', {'permission_mode': 'read_only'}),
                 ('research', {'coordinator_delegate_only': True}), ('research', {'review_gate': True}),
                 ('research', {'workflow_read_only': True}), ('research', {})]
        for action, changes in cases:
            cfg = self.cfg if changes or action != 'research' else dict(
                self.cfg, channel_policy=dict(self.cfg['channel_policy'], allow_operator_personal_app=False))
            role = dict(self.role, **changes)
            with self.subTest(action=action, changes=changes):
                self.assertTrue(teams.is_operator_personal_app_channel(cfg, role))
                self.assertFalse(teams.is_company_operator_app_exempt(cfg, role, action_mode=action))
                routed = team_policy.resolve_step_route(role, action_mode=action, team_cfg=cfg)
                self.assertNotIn('company_channel_unavailable', routed)
                self.assertEqual((routed['harness'], routed['model_provider']), ('cli', 'aiden_gw'))
                self.assertEqual(routed['fallback_channels'][0]['model'], 'aiden_gw/aiu-gpt-6.1-sol')
        routed = team_policy.resolve_step_route(self.role, action_mode='review', team_cfg=self.cfg,
                                               session_degraded=True)
        self.assertTrue(routed['company_channel_unavailable'])
        routed = team_policy.resolve_step_route(dict(self.role, fallback_channels=[]),
                                               action_mode='review', team_cfg=self.cfg)
        self.assertTrue(routed['company_channel_unavailable'])
        for changes in ({'id': '2-1'}, {'model': 'team-gpt-6.1'}, {'model': 'openai/gpt-6.1'},
                        {'model_provider': 'openai'}, {'host': 'claude'}, {'harness': 'cli'}):
            with self.subTest(changes=changes):
                role = dict(self.role, **changes)
                self.assertFalse(teams.is_operator_personal_app_channel(self.cfg, role))
                routed = team_policy.resolve_step_route(role, action_mode='research', team_cfg=self.cfg)
                self.assertTrue(routed['company_channel_unavailable'])

    def test_operator_research_prompt_both_paths(self):
        for lifecycle in (None, dict(enabled=True, blackboard_text='', blackboard_version=0,
                                     is_cold_session=False)):
            with self.subTest(lifecycle=lifecycle):
                with patch.object(teams, 'list_ledger_entries', return_value=[]):
                    prompt, _ = teams.build_worker_prompt_with_delta(
                        'root', self.cfg, self.role, '查网页', action_mode='research', lifecycle_state=lifecycle)
                self.assertIn('只查不改，禁止提交变更、修改配置或改动本地文件', prompt)

    def test_schema_boolean_roundtrip_and_omission(self):
        for mode in ('default', 'company_only'):
            for value in (None, False, True):
                policy = teams.normalize_channel_policy(dict(mode=mode, allow_operator_personal_app=value))
                self.assertEqual(policy.get('allow_operator_personal_app'), True if mode == 'company_only' and value is True else None)
                self.assertEqual(teams.normalize_channel_policy(policy), policy)
            for value in (0, 1, 'true', [], {}):
                with self.subTest(mode=mode, value=value), self.assertRaisesRegex(ValueError, '仅电脑操作员允许个人桌面 App 配置需为布尔值'):
                    teams.normalize_channel_policy(dict(mode=mode, allow_operator_personal_app=value))
        self.assertTrue(teams.validate_team_config(self.cfg)['channel_policy']['allow_operator_personal_app'])

    def test_single_source_and_absolute_company_target_lock(self):
        self.assertTrue(teams.is_company_operator_app_exempt(self.cfg, self.role))
        self.assertFalse(teams.is_company_operator_app_exempt(self.cfg, self.role, harness_override='cli'))
        for action in ('review', 'plan'):
            self.assertFalse(teams.is_company_operator_app_exempt(self.cfg, self.role, action_mode=action))
        disabled = dict(self.cfg, channel_policy=dict(self.cfg['channel_policy'], allow_operator_personal_app=False))
        self.assertFalse(teams.is_company_operator_app_exempt(disabled, self.role))
        invalid = [dict(self.role, id=rid) for rid in ('3-1', '2-2', '2-1', '1-2', 'qa', 'custom')]
        invalid += [dict(self.role, **change) for change in (
            {'permission_mode': 'read_only'}, {'coordinator_delegate_only': True},
            {'action_mode': 'plan'}, {'action_mode': 'review'}, {'harness': 'cli'},
            {'review_gate': True}, {'workflow_read_only': True},
            {'model': 'team-gpt-6.1'}, {'model': 'x/team-gpt-6.1'}, {'model': 'openai/gpt-6.1-terra'},
            {'model': 'aiden_gw/gpt-6.1-terra'}, {'model': 'volcengine-coding-plan/gpt-6.2-sol'},
            {'model_provider': 'openai'}, {'codex_profile': 'ark-coding-plan'}, {'host': 'claude'},
        )]
        for role in invalid:
            with self.subTest(role=role):
                self.assertFalse(teams.is_company_operator_app_exempt(self.cfg, role))
        self.assertTrue(teams.is_company_operator_app_exempt(self.cfg, dict(self.role, id='operator#parallel:1')))
        self.assertFalse(teams.is_allowed_company_target(self.cfg, host='codex', model=self.role['model'])[0])
        routed = team_policy.resolve_step_route(dict(self.role, company_channel_unavailable='stale'), action_mode='ops', team_cfg=self.cfg)
        self.assertEqual(routed['harness'], 'app')
        self.assertEqual(routed['model'], 'gpt-6.1-terra')
        self.assertNotIn('company_channel_unavailable', routed)
        for role in invalid:
            if not role.get('model_provider') and not role.get('codex_profile') and not role['model'].startswith(('aiden_gw/', 'volcengine-coding-plan/')):
                routed = team_policy.resolve_step_route(role, action_mode=role.get('action_mode') or 'ops', team_cfg=self.cfg)
                if teams.is_operator_personal_app_channel(self.cfg, role):
                    self.assertNotIn('company_channel_unavailable', routed)
                    self.assertEqual(routed['harness'], 'cli')
                else:
                    self.assertIn('company_channel_unavailable', routed)

    def test_migration_is_additive_idempotent_and_preserves_history(self):
        for profile in ('ark-connector', 'ark-coding-plan'):
            for custom_prompt, disabled in ((False, False), (True, False), (True, True)):
                with self.subTest(profile=profile, prompt=custom_prompt, disabled=disabled), tempfile.TemporaryDirectory() as data:
                    data = Path(data)
                    teams.ensure_seeded(data)
                    old = copy.deepcopy(self.cfg)
                    old['channel_policy']['allowed_profiles'] = [profile]
                    old['channel_policy']['allowed_providers'] = ['aiden_gw', 'custom-ark']
                    old['channel_policy'].pop('allow_operator_personal_app')
                    if disabled:
                        old['channel_policy']['allow_operator_personal_app'] = False
                    op = next(r for r in old['roles'] if r['id'] == 'operator')
                    op.update(harness='cli', model='aiden_gw/gpt-6.1-terra', model_provider='aiden_gw',
                              fallback_channels=[dict(model='custom-ark-model', codex_profile=profile, model_provider='', effort='medium')],
                              prompt='用户指引' if custom_prompt else teams._OPERATOR_COMPANY_CLI_FACTORY_PROMPT)
                    with closing(teams._open_db(data, write=True)) as db, db:
                        db.execute('UPDATE team_presets SET spec_json=? WHERE preset_id=?', (json.dumps(old), old['id']))
                        db.execute('DELETE FROM team_meta WHERE key=?', (teams._OPERATOR_PERSONAL_APP_MARKER,))
                        before_history = [tuple(r) for r in db.execute('SELECT * FROM team_sessions')]
                        others = [tuple(r) for r in db.execute("SELECT * FROM team_presets WHERE preset_id != 'tiered-dev-company'")]
                    teams.ensure_seeded(data)
                    with closing(teams._open_db(data, write=True)) as db, db:
                        migrated = json.loads(db.execute('SELECT spec_json FROM team_presets WHERE preset_id=?', (old['id'],)).fetchone()[0])
                        new_op = next(r for r in migrated['roles'] if r['id'] == 'operator')
                        if disabled:
                            self.assertEqual(migrated, old)
                        else:
                            self.assertTrue(migrated['channel_policy']['allow_operator_personal_app'])
                            self.assertEqual(new_op['harness'], 'app')
                            self.assertEqual(new_op['fallback_channels'], teams.role_company_channel_targets(op))
                            self.assertEqual(new_op['fallback_channels'][1]['codex_profile'], profile)
                            self.assertEqual(new_op['prompt'], '用户指引' if custom_prompt else self.role['prompt'])
                        for key in ('allowed_profiles', 'allowed_providers'):
                            self.assertEqual(migrated['channel_policy'][key], old['channel_policy'][key])
                        self.assertEqual([r for r in migrated['roles'] if r['id'] != 'operator'], [r for r in old['roles'] if r['id'] != 'operator'])
                        self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM team_sessions')], before_history)
                        self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM team_presets WHERE preset_id != 'tiered-dev-company'")], others)
                        first_rows = [tuple(r) for r in db.execute('SELECT * FROM team_presets')]
                        db.execute('DELETE FROM team_meta WHERE key=?', (teams._OPERATOR_PERSONAL_APP_MARKER,))
                    teams.ensure_seeded(data)
                    with closing(teams._open_db(data)) as db:
                        self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM team_presets')], first_rows)

    def test_private_migration_preserves_custom_channels_and_prompts(self):
        for model, provider, profile, fallbacks in (
            ('aiden_gw/gpt-6.1-terra', 'aiden_gw', '', [dict(model='gpt-6.1-terra'), dict(model='custom', model_provider='custom-provider')]),
            ('gpt-6.1-terra', '', '', []),
            ('my-model', '', '', []), ('gpt-6.1-terra', 'my-provider', '', []),
        ):
            with self.subTest(model=model, provider=provider), tempfile.TemporaryDirectory() as data:
                data = Path(data)
                teams.ensure_seeded(data)
                preset = next(p for p in teams.load_default_team_catalog()['presets'] if p['id'] == 'tiered-dev')
                op = next(r for r in preset['roles'] if r['id'] == 'operator')
                op.update(model=model, model_provider=provider, codex_profile=profile, fallback_channels=fallbacks, prompt='自定义提示词')
                original = copy.deepcopy(op)
                with closing(teams._open_db(data, write=True)) as db, db:
                    db.execute('UPDATE team_presets SET spec_json=? WHERE preset_id=?', (json.dumps(preset), preset['id']))
                    db.execute('DELETE FROM team_meta WHERE key=?', (teams._OPERATOR_PERSONAL_APP_MARKER,))
                teams.ensure_seeded(data)
                with closing(teams._open_db(data)) as db:
                    new = json.loads(db.execute('SELECT spec_json FROM team_presets WHERE preset_id=?', (preset['id'],)).fetchone()[0])
                new_op = next(r for r in new['roles'] if r['id'] == 'operator')
                self.assertEqual(new_op['prompt'], original['prompt'])
                if model in ('aiden_gw/gpt-6.1-terra', 'gpt-6.1-terra') and provider in ('', 'aiden_gw'):
                    self.assertEqual(new_op['model'], 'gpt-6.1-terra')
                    self.assertEqual(new_op['model_provider'], '')
                    self.assertEqual(new_op['fallback_channels'][0]['model'], 'aiden_gw/gpt-6.1-terra')
                    if provider == 'aiden_gw':
                        self.assertEqual(new_op['fallback_channels'][1]['model_provider'], 'custom-provider')
                else:
                    self.assertEqual(new_op, original)


class ManualOnlySchemaAndMigrationTests(unittest.TestCase):
    def setUp(self):
        self.company = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')
        self.manual = self.company['roles'][-1]
        self.addCleanup(teams._invalidate_cache)

    def test_schema_boolean_validation_and_round_trip(self):
        self.assertEqual(teams.validate_role_spec(self.manual), self.manual)
        for value in (None, False):
            with self.subTest(value=value):
                role = teams.validate_role_spec(dict(self.manual, manual_only=value))
                self.assertNotIn('manual_only', role)
        raw = dict(self.manual)
        raw.pop('manual_only')
        self.assertEqual(teams.validate_role_spec(raw), raw)
        for value in ('true', 'false', 0, 1, [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '仅手动 @ 触发配置需为布尔值'):
                teams.validate_role_spec(dict(self.manual, manual_only=value))
        self.assertEqual(teams.validate_team_config(self.company), self.company)
        self.assertFalse(teams.is_manual_only_role(None))
        self.assertTrue(teams.is_manual_only_role(self.manual))

    def test_default_controller_and_entry_prefer_automatic_roles(self):
        automatic = self.company['roles'][1]
        cfg = teams.validate_team_config(dict(self.company, roles=[dict(self.manual, can_delegate=True), automatic],
                                             coordinator_role='', entry_role=''))
        self.assertEqual((cfg['coordinator_role'], cfg['entry_role']), (automatic['mention'], automatic['mention']))
        cfg = teams.validate_team_config(dict(cfg, coordinator_role='deepseek', entry_role=''))
        self.assertEqual(cfg['entry_role'], automatic['mention'])
        cfg = teams.validate_team_config(dict(cfg, roles=[self.manual], coordinator_role='', entry_role=''))
        self.assertEqual((cfg['coordinator_role'], cfg['entry_role']), ('deepseek', 'deepseek'))

    def test_additive_migration_is_idempotent_and_preserves_custom_data_and_sessions(self):
        with tempfile.TemporaryDirectory() as data:
            data = Path(data)
            teams.ensure_seeded(data)
            custom = json.loads(json.dumps(self.company))
            custom['roles'] = custom['roles'][:-1]
            custom['roles'][0].update(prompt='我的提示词', codex_profile='ark-connector')
            custom['roles'].append(dict(custom['roles'][0], id='custom', mention='custom', name='自定义'))
            custom['channel_policy']['allowed_codex_profiles'] = ['ark-connector']
            custom['custom_metadata'] = {'preserve': True}
            teams.enable_team_session('historical', custom, data_dir=data)
            with closing(teams._open_db(data, write=True)) as db, db:
                db.execute('DELETE FROM team_meta WHERE key IN (?,?)',
                           (teams._COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER, 'seed_tiered_dev_research_role_v1'))
                db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev-company'",
                           (json.dumps(custom, ensure_ascii=False),))
                sessions_before = [tuple(r) for r in db.execute('SELECT * FROM team_sessions')]
                others_before = [tuple(r) for r in db.execute("SELECT * FROM team_presets WHERE preset_id!='tiered-dev-company'")]
                roles_before = [tuple(r) for r in db.execute('SELECT * FROM team_roles')]
            teams.ensure_seeded(data)
            with closing(teams._open_db(data, write=True)) as db, db:
                row = db.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev-company'").fetchone()
                after = json.loads(row['spec_json'])
                self.assertEqual(after, dict(custom, roles=[*custom['roles'], self.manual]))
                self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM team_sessions')], sessions_before)
                self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM team_presets WHERE preset_id!='tiered-dev-company'")], others_before)
                self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM team_roles')], roles_before)
                self.assertIn(teams._COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER, teams._applied_seed_markers(db))
                self.assertNotIn('seed_tiered_dev_research_role_v1', teams._applied_seed_markers(db))
                before = tuple(row)
                db.execute('DELETE FROM team_meta WHERE key=?', (teams._COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER,))
            teams.ensure_seeded(data)
            teams.ensure_seeded(data)
            with closing(teams._open_db(data)) as db:
                self.assertEqual(tuple(db.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev-company'").fetchone()), before)
                self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM team_sessions')], sessions_before)

    def test_existing_id_or_mention_and_non_company_rows_remain_byte_identical(self):
        cases = [dict(self.company, channel_policy={'mode': 'any'}),
                 dict(self.company, roles=[dict(self.manual, mention='custom')]),
                 dict(self.company, roles=[dict(self.manual, id='custom')])]
        for preset in cases:
            with self.subTest(preset=preset), tempfile.TemporaryDirectory() as data:
                data = Path(data)
                teams.ensure_seeded(data)
                with closing(teams._open_db(data, write=True)) as db, db:
                    db.execute("UPDATE team_presets SET spec_json=?, updated_at=1 WHERE preset_id='tiered-dev-company'",
                               (json.dumps(preset, ensure_ascii=False, indent=3),))
                    before = tuple(db.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev-company'").fetchone())
                    teams._seed_company_deepseek_manual(db, 5)
                    self.assertEqual(tuple(db.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev-company'").fetchone()), before)
        with tempfile.TemporaryDirectory() as data, closing(teams._open_db(Path(data), write=True)) as db, db:
            teams._seed_company_deepseek_manual(db, 5)
            self.assertIsNone(db.execute("SELECT 1 FROM team_presets WHERE preset_id='tiered-dev-company'").fetchone())
            self.assertIn(teams._COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER, teams._applied_seed_markers(db))


class AgentPlanHardBlockTests(unittest.TestCase):
    def test_all_route_entrypoints_block_agentplan_without_calling_resolvers(self):
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')
        for fields in ({'model': 'agentplan/gpt-6.2-sol'}, {'model': 'aiden_gw/agentplan/gpt-6.1-sol'},
                       {'model': 'arkcli-agent-plan/gpt-6.1-sol'},
                       {'model': 'ark-connector/gpt-6.1-sol'},
                       {'model': 'gpt-6.1-sol', 'codex_profile': 'ark-connector'},
                       {'model': 'gpt-6.1-sol', 'model_provider': 'ark-connector'},
                       {'model': 'gpt-6.1-sol', 'model_provider': 'ARKCLI_AGENT_PLAN'},
                       {'model': 'gpt-6.1-sol', 'model_provider': 'arkcli-agent-plan'},
                       {'model': 'gpt-6.1-sol', 'codex_profile': 'agentplan-profile'}):
            with self.subTest(fields=fields):
                resolve = Mock(side_effect=AssertionError('must reject before discovery'))
                self.assertFalse(teams.is_allowed_company_target(cfg, host='codex', **fields)[0])
                self.assertEqual(teams.is_allowed_company_target({}, host='codex', **fields), (True, ''))
                step = team_policy.resolve_step_route(dict(id='1-2', host='codex', **fields),
                    action_mode='code', route_resolver=resolve)
                self.assertIn('Agent Plan', step['company_channel_unavailable'])
                route = team_policy.resolve_abundant_route(route_resolver=resolve, **fields)
                self.assertEqual(route['reason'], 'agentplan_disabled')
                model, options = team_policy.resolve_gate_abundant_override(host='codex', tier='light',
                    explicit_model=fields.get('model', ''), default_model='gpt-6.2-sol', route_resolver=resolve,
                    **{k:v for k,v in fields.items() if k != 'model'})
                self.assertEqual(model, '')
                self.assertIn('Agent Plan', options['company_channel_unavailable'])
                resolve.assert_not_called()

    def test_legacy_profile_is_blocked_without_provider_expansion(self):
        import app_server_bridge
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')
        cfg = dict(cfg, channel_policy=dict(cfg['channel_policy'], allowed_profiles=['ark-connector']))
        fields = dict(model='gpt-6.1-sol', codex_profile='ark-connector')
        self.assertEqual(teams.is_allowed_company_target(cfg, host='codex', **fields),
                         (False, teams._AGENTPLAN_DISABLED_REASON))
        resolver = Mock(side_effect=AssertionError('must reject before discovery'))
        step = team_policy.resolve_step_route(dict(id='1-2', host='codex', **fields),
            action_mode='code', team_cfg=cfg, route_resolver=resolver)
        self.assertEqual(step['company_channel_unavailable'], teams._AGENTPLAN_DISABLED_REASON)
        resolver.assert_not_called()
        with patch.object(app_server_bridge, 'resolve_codex_profile') as profile:
            with self.assertRaisesRegex(app_server_bridge.BridgeError, 'Agent Plan'):
                app_server_bridge.resolve_codex_launch_channel(**fields)
            profile.assert_not_called()
        for label in ('ark-connector', ' ARK_CONNECTOR ', 'Ark   Agent_Plan', 'agentplan', 'agent-plan'):
            with self.subTest(label=label):
                self.assertTrue(app_server_bridge.is_agentplan_channel(label))
                for key in ('model_provider', 'codex_profile', 'profile_provider'):
                    self.assertTrue(teams._agentplan_target_disabled(**{key: label}))
        for label in ('ark-connector-custom', 'custom-profile', 'volcengine-coding-plan', 'ark-coding-plan'):
            self.assertFalse(app_server_bridge.is_agentplan_channel(label))
            self.assertFalse(teams._is_agentplan_channel_name(label))

    def test_agentplan_cannot_be_returned_by_resolver_or_official_default(self):
        for fields in ({'model': 'aiden_gw/agentplan/gpt-6.1-sol', 'provider': 'aiden_gw'},
                       {'model': 'gpt-6.1-sol', 'provider': 'arkcli-agent-plan'},
                       {'model': 'gpt-6.1-sol', 'provider': 'aiden_gw', 'codex_profile': 'agent-plan-profile'}):
            with self.subTest(fields=fields):
                route = team_policy.resolve_abundant_route(route_resolver=lambda **_: fields)
                self.assertEqual(route['reason'], 'agentplan_disabled')
                self.assertEqual(route['model'], '')
        resolver = Mock()
        route = team_policy.resolve_abundant_route(official_model='agentplan/gpt-6.2-sol',
                                                  session_degraded=True, route_resolver=resolver)
        self.assertEqual(route['reason'], 'agentplan_disabled')
        resolver.assert_not_called()

    def test_aiu_is_gpt_family_and_heterogeneous_with_neon(self):
        self.assertEqual(team_policy.model_family('aiden_gw/aiu-gpt-6.1-sol', 'codex'), 'codex')
        self.assertTrue(team_policy.is_heterogeneous_pair('aiden_gw/aiu-gpt-6.1-sol', 'codex',
                                                        'aiden_gw/gemini-4-neon', 'codex'))
