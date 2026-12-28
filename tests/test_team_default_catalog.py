"""Verify the shipped team catalog from source, an old database, and a bundle."""
from contextlib import closing
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import teams
from tatai.install import app_installer
import project_install


REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_REL = 'tatai/core/default_team_catalog.json'
CATALOG_PATH = REPO_ROOT / CATALOG_REL
ROLE_IDS = [
    'planner', 'plan-reviewer', 'coder', 'code-reviewer', 'verifier',
    'designer', 'qa', 'researcher', 'ops',
]
LADDER_IDS = ['3-1', '2-2', '2-1', '1-2', 'operator', 'qa']
LEGACY_PRESET_IDS = ['daily-dev', 'fast-dev', 'ui-cua-loop', 'arch-full', 'smart-hub', 'tiered-dev']


class TeamDefaultCatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp_dir = Path(temp.name)
        self.data_dir = self.temp_dir / 'data'
        self.expected = self.normalize_catalog(json.loads(CATALOG_PATH.read_text(encoding='utf-8')))

    @staticmethod
    def normalize_catalog(catalog):
        return dict(catalog, roles=[teams.validate_role_spec(r) for r in catalog['roles']],
                    presets=[teams.validate_team_config(p) for p in catalog['presets']])

    def write_catalog(self, catalog, name='catalog.json'):
        path = self.temp_dir / name
        path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        return path

    def assert_catalog(self, actual, expected=None):
        if expected is None:
            expected = self.expected
        # List and dictionary equality checks ordering and every serialized field.
        expected = self.normalize_catalog(expected)
        self.assertEqual(actual['roles'], expected['roles'])
        self.assertEqual(actual['presets'], expected['presets'])

    def assert_seed_markers(self):
        with closing(sqlite3.connect(self.data_dir / 'teams.sqlite3')) as conn:
            markers = dict(conn.execute("SELECT key, value FROM team_meta WHERE key LIKE 'seed_%'"))
        self.assertEqual(
            markers,
            dict.fromkeys(teams._CURRENT_SEED_MARKERS | {'seed_daily_dev_v1'}, '1'),
        )

    def test_fresh_catalog_matches_shipped_json(self):
        self.assertEqual(teams.load_default_team_catalog(), self.expected)
        self.assertEqual(teams.default_seed_roles(), self.expected['roles'])
        self.assertEqual(teams.default_seed_presets(), self.expected['presets'])
        self.assertEqual([p['id'] for p in teams.legacy_seed_presets()], LEGACY_PRESET_IDS)

        teams.ensure_seeded(self.data_dir)
        actual = teams.load_catalog(self.data_dir)
        self.assertEqual([r['id'] for r in actual['roles']], ROLE_IDS)
        self.assertEqual([p['id'] for p in actual['presets']], ['tiered-dev', 'tiered-dev-claude', 'tiered-dev-company'])
        self.assertEqual(actual['presets'][0]['name'], '私人gemini 职级梯队')
        self.assertEqual([r['id'] for r in actual['presets'][0]['roles']], LADDER_IDS)
        self.assert_catalog(actual)
        self.assert_seed_markers()

    def test_reset_restores_the_shipped_catalog_after_edits(self):
        teams.ensure_seeded(self.data_dir)
        roles = copy.deepcopy(self.expected['roles'][1:])
        roles[0]['prompt'] = '修改已有角色'
        roles.append(dict(roles[0], id='local-role', mention='local-role'))
        team = dict(self.expected['presets'][0], name='修改已有编队')
        custom = dict(team, id='local-team', name='自行添加的编队')
        teams.save_catalog({'roles': roles, 'presets': [team, custom]}, self.data_dir)
        teams.save_catalog({'presets': [custom]}, self.data_dir)
        self.assert_catalog(teams.load_catalog(self.data_dir), {'roles': roles, 'presets': [custom]})

        self.assert_catalog(teams.reset_seed_catalog(self.data_dir))
        self.assert_catalog(teams.load_catalog(self.data_dir))
        self.assert_seed_markers()

    def test_fresh_catalog_preserves_future_edits(self):
        future = copy.deepcopy(self.expected)
        future['roles'][0]['prompt'] = '更新独立角色提示词'
        ladder = future['presets'][0]
        entry = next(role for role in ladder['roles'] if role['id'] == '2-2')
        entry.update(prompt='更新首接角色提示词', archive_mode='read_only')
        ladder['final_gate'].update(model='future-gate-model', effort='high')
        future['presets'].append(dict(ladder, id='second-team', name='新增编队'))

        with patch.object(teams, 'DEFAULT_TEAM_CATALOG_PATH', self.write_catalog(future)):
            teams.ensure_seeded(self.data_dir)
            self.assert_catalog(teams.load_catalog(self.data_dir), future)
            self.assert_seed_markers()
            self.assert_catalog(teams.reset_seed_catalog(self.data_dir), future)

    def test_legacy_upgrade_preserves_custom_team_and_role(self):
        daily = teams.validate_team_config(teams.daily_dev_preset())
        custom = copy.deepcopy(daily)
        custom.update(id='local-team', name='本机自定义编队')
        custom['final_gate']['enabled'] = False
        custom['roles'][0]['prompt'] = '本机自定义提示词'
        original = json.dumps(custom, ensure_ascii=False)
        custom_role = json.dumps(custom['roles'][0], ensure_ascii=False)
        with closing(teams._open_db(self.data_dir, write=True)) as conn, conn:
            conn.execute("INSERT INTO team_meta(key, value) VALUES('seed_v1', '1')")
            conn.executemany(
                'INSERT INTO team_presets(preset_id, spec_json, sort_order, updated_at) VALUES(?, ?, ?, ?)',
                [('daily-dev', json.dumps(daily, ensure_ascii=False), 0, 1.0),
                 ('local-team', original, 1, 2.0)],
            )
            conn.execute(
                'INSERT INTO team_roles(role_id, spec_json, sort_order, updated_at) VALUES(?, ?, 0, 2)',
                (custom['roles'][0]['id'], custom_role),
            )

        actual = teams.load_catalog(self.data_dir)
        self.assertEqual([p['id'] for p in actual['presets']], ['daily-dev', 'local-team', 'tiered-dev-company', 'tiered-dev-claude'])
        self.assertEqual(actual['presets'][1], custom)
        self.assertEqual([r['id'] for r in actual['roles']], [custom['roles'][0]['id']])
        self.assertEqual(actual['roles'][0], custom['roles'][0])
        with closing(sqlite3.connect(self.data_dir / 'teams.sqlite3')) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT spec_json, sort_order, updated_at FROM team_presets WHERE preset_id='local-team'"
                ).fetchone(),
                (original, 1, 2.0),
            )
        with closing(sqlite3.connect(self.data_dir / 'teams.sqlite3')) as conn:
            markers = dict(conn.execute("SELECT key, value FROM team_meta WHERE key LIKE 'seed_%'"))
        self.assertEqual(markers, dict.fromkeys(
            {'seed_v1', teams._COMPANY_PRESET_MARKER, teams._TRIO_PRESET_MARKER,
             teams._CLAUDE_V2_PRESET_MARKER, teams._TIERED_DEV_AIDEN_EXEC_MARKER, teams._OPERATOR_PERSONAL_APP_MARKER,
             teams._COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER, teams._AIDEN_ONLY_AIU_FALLBACK_MARKER}, '1'))

    def test_shipped_catalog_is_sanitized(self):
        body = CATALOG_PATH.read_text(encoding='utf-8')
        self.assertNotRegex(body, r'(?i)dora|bytedcli|douyin|抖音|/users/|bytedance|字节|larkoffice')
        self.assertEqual(body, json.dumps(json.loads(body), ensure_ascii=False, indent=2) + '\n')
        qa = next(r for r in self.expected['roles'] if r['id'] == 'qa')
        ladder = self.expected['presets'][0]
        ladder_qa = next(r for r in ladder['roles'] if r['id'] == 'qa')
        self.assertNotIn('@ops', ladder_qa['prompt'])
        self.assertIn('常规脚本回测交给 @1-2', ladder_qa['prompt'])
        self.assertIn('复杂部署与深层排障交给 @2-1', ladder_qa['prompt'])
        self.assertIn('服务端与开发机全链路脚本回测交给 @ops', qa['prompt'])
        self.assertEqual(qa['archive_mode'], 'read_only')
        self.assertEqual(qa['color'], '#16a34a')
        research_route = ladder['research_route']
        self.assertEqual(research_route['mode'], 'role')
        self.assertEqual(research_route['host'], 'antigravity')
        self.assertEqual(research_route['model'], '')
        self.assertEqual(research_route['effort'], 'medium')

    def test_packaged_source_seeds_the_full_catalog(self):
        expected_digest = hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest()
        self.assertEqual(project_install.backend_manifest(REPO_ROOT)[CATALOG_REL], expected_digest)

        payload = self.temp_dir / 'payload'
        app_installer.assemble_bundle_payload(REPO_ROOT, payload)
        packaged_catalog = payload / CATALOG_REL
        self.assertEqual(hashlib.sha256(packaged_catalog.read_bytes()).hexdigest(), expected_digest)
        manifest = json.loads((payload / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['files'][CATALOG_REL], expected_digest)

        # Keep the test harness guard importable in the subprocess.
        python_paths = [str(payload), str(payload / 'scripts'), os.environ.get('PYTHONPATH', '')]
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, python_paths)))
        script = (
            'import json, sys; '
            'from tatai.core import teams; '
            'catalog = teams.load_catalog(sys.argv[1]); '
            'print(json.dumps([str(teams.DEFAULT_TEAM_CATALOG_PATH), catalog], ensure_ascii=False))'
        )
        result = subprocess.run(
            [sys.executable, '-B', '-c', script, str(self.data_dir)],
            cwd=self.temp_dir, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        source, actual = json.loads(result.stdout)
        self.assertEqual(Path(source), packaged_catalog.resolve())
        self.assert_catalog(actual)
        self.assert_seed_markers()

    def test_catalog_cache_returns_copies_and_detects_file_changes(self):
        catalog = copy.deepcopy(self.expected)
        catalog['roles'][0]['prompt'] = 'a'
        path = self.write_catalog(catalog)
        loaded = teams.load_default_team_catalog(path)
        loaded['roles'].clear()
        loaded['presets'][0]['roles'].clear()
        with patch.object(Path, 'read_text', side_effect=AssertionError('cache missed')):
            self.assertEqual(teams.load_default_team_catalog(path.resolve()), catalog)

        original_stat = path.stat()
        catalog['roles'][0]['prompt'] = 'b'
        self.write_catalog(catalog)
        os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 1_000_000_000))
        self.assertEqual(path.stat().st_size, original_stat.st_size)
        self.assertEqual(teams.load_default_team_catalog(path), catalog)

        changed_stat = path.stat()
        catalog['roles'][0]['prompt'] = 'longer prompt'
        self.write_catalog(catalog)
        os.utime(path, ns=(changed_stat.st_atime_ns, changed_stat.st_mtime_ns))
        self.assertEqual(teams.load_default_team_catalog(path), catalog)

    def test_missing_or_invalid_catalog_has_a_clear_error(self):
        missing = self.temp_dir / 'missing.json'
        with self.assertRaisesRegex(RuntimeError, r'missing\.json'):
            teams.load_default_team_catalog(missing)
        for field, invalid in (
            ('schema_version', 2),
            ('roles', []),
            ('roles', [self.expected['roles'][0]] * 2),
            ('presets', []),
        ):
            with self.subTest(field=field, invalid=invalid):
                path = self.write_catalog(dict(self.expected, **{field: invalid}))
                with self.assertRaisesRegex(ValueError, field):
                    teams.load_default_team_catalog(path)
        path.write_text('{invalid JSON', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, r'catalog\.json'):
            teams.load_default_team_catalog(path)

class TieredAidenExecMigrationTests(unittest.TestCase):
    def test_incremental_upgrade_is_idempotent_and_preserves_custom_roles_and_other_presets(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            teams.ensure_seeded(data)
            catalog = teams.load_catalog(data)
            private = copy.deepcopy(next(p for p in catalog['presets'] if p['id'] == 'tiered-dev'))
            before_other = [p for p in catalog['presets'] if p['id'] != 'tiered-dev']
            for role in private['roles']:
                if role['id'] not in {'2-1', '1-2', 'operator', 'qa'}:
                    continue
                role.update(model='gpt-6.1-terra' if role['id'] == 'operator' else 'gpt-6.2-sol', model_provider='', codex_profile='')
                role.pop('fallback_channels', None)
            custom = next(r for r in private['roles'] if r['id'] == 'qa')
            custom.update(model='my-custom-model', prompt='个人职责配置')
            before_custom = copy.deepcopy(custom)
            before_controllers = [copy.deepcopy(r) for r in private['roles'] if r['id'] in {'3-1', '2-2'}]
            with closing(sqlite3.connect(data / 'teams.sqlite3')) as conn, conn:
                conn.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'", (json.dumps(private, ensure_ascii=False),))
                conn.execute('DELETE FROM team_meta WHERE key=?', (teams._TIERED_DEV_AIDEN_EXEC_MARKER,))
            teams._invalidate_cache()
            teams.ensure_seeded(data)
            upgraded = teams.load_catalog(data)
            roles = next(p for p in upgraded['presets'] if p['id'] == 'tiered-dev')['roles']
            for rid in ('2-1', '1-2', 'operator'):
                role = next(r for r in roles if r['id'] == rid)
                self.assertEqual(role['model'], 'aiden_gw/gpt-6.1-terra' if rid == 'operator' else 'aiden_gw/gpt-6.1-sol')
                self.assertEqual(role['fallback_channels'][0]['model'], 'gpt-6.1-terra' if rid == 'operator' else 'gpt-6.2-sol')
                if rid == 'operator':
                    self.assertEqual(role['harness'], 'app')
            self.assertEqual(next(r for r in roles if r['id'] == 'qa'), before_custom)
            self.assertEqual([r for r in roles if r['id'] in {'3-1', '2-2'}], before_controllers)
            self.assertEqual([p for p in upgraded['presets'] if p['id'] != 'tiered-dev'], before_other)
            teams.ensure_seeded(data)
            self.assertEqual(teams.load_catalog(data), upgraded)

    def test_provider_profile_and_fallback_customizations_are_protected(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            teams.ensure_seeded(data)
            private = next(p for p in teams.load_catalog(data)['presets'] if p['id'] == 'tiered-dev')
            for role in private['roles']:
                if role['id'] not in {'2-1', '1-2', 'operator', 'qa'}:
                    continue
                role.update(model='gpt-6.1-terra' if role['id'] == 'operator' else 'gpt-6.2-sol')
            before = copy.deepcopy(private)
            with closing(sqlite3.connect(data / 'teams.sqlite3')) as conn, conn:
                conn.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'", (json.dumps(private, ensure_ascii=False),))
                conn.execute('DELETE FROM team_meta WHERE key=?', (teams._TIERED_DEV_AIDEN_EXEC_MARKER,))
            teams._invalidate_cache()
            teams.ensure_seeded(data)
            self.assertEqual(next(p for p in teams.load_catalog(data)['presets'] if p['id'] == 'tiered-dev'), before)


class AidenOnlyMigrationTests(unittest.TestCase):
    def test_presets_and_live_session_snapshots_upgrade_idempotently_without_prompt_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            teams.ensure_seeded(data)
            catalog = teams.load_catalog(data)
            company = copy.deepcopy(next(p for p in catalog['presets'] if p['id'] == 'tiered-dev-company'))
            private = copy.deepcopy(next(p for p in catalog['presets'] if p['id'] == 'tiered-dev'))
            company['channel_policy'].update(allowed_providers=['aiden_gw', 'arkcli-agent-plan',
                'volcengine-coding-plan'], allowed_profiles=['ark-connector', 'ark-coding-plan'])
            bad = dict(model='agentplan/gpt-6.2-sol', model_provider='arkcli-agent-plan',
                       codex_profile='ark-connector', effort='medium')
            for cfg in (company, private):
                for r in cfg['roles']:
                    r['prompt'] = '保留职责 ' + r['id']
                    if r['id'] in {'2-1', '1-2', 'qa'}:
                        r['fallback_channels'] = [bad.copy(), dict(model='aiden_gw/team-gpt-6.1',
                            model_provider='aiden_gw', codex_profile='', effort='medium'),
                            dict(model='gpt-6.2-sol', model_provider='', codex_profile='', effort='medium')]
                    elif r['id'] == 'operator':
                        r['fallback_channels'] = [dict(model='aiden_gw/gpt-6.1-terra', model_provider='aiden_gw',
                            codex_profile='', effort='medium'), bad.copy()]
            next(r for r in company['roles'] if r['id'] == '1-2').update(bad)
            company['_session_overrides'] = {'roles': {'1-2': {**bad, 'fallback_channels': [bad.copy()]}}}
            custom = {'id': 'custom', 'roles': [dict(id='custom', host='codex', model='company-code',
                model_provider='custom-company', codex_profile='custom-profile', prompt='自定义职责')]}
            with closing(teams._open_db(data, write=True)) as db, db:
                for cfg in (company, private):
                    db.execute('UPDATE team_presets SET spec_json=? WHERE preset_id=?', (json.dumps(cfg), cfg['id']))
                    db.execute('INSERT INTO team_sessions VALUES(?,?,?,?)',
                               ('live-'+cfg['id'], json.dumps(cfg), '{"status":"running"}', 1))
                db.execute('INSERT INTO team_sessions VALUES(?,?,?,?)', ('custom', json.dumps(custom), '{}', 1))
                db.execute('DELETE FROM team_meta WHERE key=?', (teams._AIDEN_ONLY_AIU_FALLBACK_MARKER,))
            teams._invalidate_cache()
            teams.ensure_seeded(data)
            with closing(teams._open_db(data)) as db:
                migrated = {r['preset_id']: json.loads(r['spec_json']) for r in db.execute('SELECT * FROM team_presets')}
                sessions = {r['root_session_id']: json.loads(r['config_json']) for r in db.execute('SELECT * FROM team_sessions')}
                first = [tuple(r) for r in db.execute('SELECT * FROM team_sessions')]
                self.assertEqual(sessions['custom'], custom)
                for before in (company, private):
                    cfg = migrated[before['id']]
                    self.assertEqual(sessions['live-'+before['id']], cfg)
                    self.assertEqual([r['prompt'] for r in cfg['roles']], [r['prompt'] for r in before['roles']])
                    for role in cfg['roles']:
                        self.assertFalse(teams._is_agentplan_model(role.get('model')))
                        for fallback in role.get('fallback_channels', []):
                            self.assertFalse(teams._agentplan_target_disabled(**fallback_without_effort(fallback)))
                            self.assertNotEqual(fallback.get('codex_profile'), 'ark-connector')
                        if role['id'] in {'2-1', '1-2', 'qa', 'operator'}:
                            self.assertIn('aiden_gw/aiu-gpt-6.1-sol', [t['model'] for t in role['fallback_channels']])
                            self.assertLessEqual(len(role['fallback_channels']), 4)
                    if before['id'] == 'tiered-dev-company':
                        self.assertEqual(cfg['channel_policy']['allowed_providers'], ['aiden_gw'])
                        self.assertEqual(cfg['channel_policy']['allowed_profiles'], [])
                        self.assertTrue(cfg['channel_policy']['allow_operator_personal_app'])
                        self.assertEqual(cfg['_session_overrides']['roles']['1-2']['model'], 'aiden_gw/gpt-6.1-sol')
                self.assertEqual(json.loads(db.execute('SELECT state_json FROM team_sessions WHERE root_session_id=?',
                    ('live-tiered-dev-company',)).fetchone()[0]), {'status': 'running'})
            teams.ensure_seeded(data)
            with closing(teams._open_db(data)) as db:
                self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM team_sessions')], first)
            with closing(teams._open_db(data, write=True)) as db, db:
                statements = []
                db.set_trace_callback(statements.append)
                teams._seed_aiden_only_aiu_fallback(db, 99)
                self.assertFalse(any(s.startswith('UPDATE team_') for s in statements))
            # The cleaner itself is independently idempotent even if the seed marker is replayed.
            for cfg in migrated.values():
                self.assertEqual(teams._clean_aiden_only_config(cfg), cfg)

    def test_upgrade_inserts_before_official_and_retains_custom_non_plan_roles(self):
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev')
        original = copy.deepcopy(cfg)
        for role in cfg['roles']:
            if role['id'] in {'2-1','1-2','qa'}:
                role['fallback_channels'] = [dict(model='gpt-6.2-sol', model_provider='', codex_profile='', effort='medium')]
        upgraded = teams._clean_aiden_only_config(cfg)
        for role in upgraded['roles']:
            if role['id'] in {'2-1','1-2','qa'}:
                self.assertEqual([t['model'] for t in role['fallback_channels']],
                                 ['aiden_gw/aiu-gpt-6.1-sol', 'gpt-6.2-sol'])
        self.assertEqual([r['prompt'] for r in upgraded['roles']], [r['prompt'] for r in original['roles']])

    def test_migration_keeps_both_operator_fallbacks_and_is_idempotent_at_limit(self):
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')
        role = next(r for r in cfg['roles'] if r['id'] == 'operator')
        extra = [dict(model='company-'+str(i), model_provider='custom-company',
                      codex_profile='custom-profile', effort='high') for i in range(3)]
        terra = dict(model='aiden_gw/gpt-6.1-terra', model_provider='aiden_gw', codex_profile='', effort='high')
        for fallbacks in ([*extra, terra], [extra[0], extra[0], terra, terra]):
            with self.subTest(fallbacks=fallbacks):
                role['fallback_channels'] = fallbacks
                upgraded = teams._clean_aiden_only_config(cfg)
                self.assertEqual(teams._clean_aiden_only_config(upgraded), upgraded)
                models = next(r for r in upgraded['roles'] if r['id'] == 'operator')['fallback_channels']
                models = [t['model'] for t in models]
                self.assertLessEqual(len(models), 4)
                self.assertEqual(models[models.index(terra['model'])+1], 'aiden_gw/aiu-gpt-6.1-sol')
                self.assertEqual(len(models), len(set(models)))

    def test_custom_session_plan_targets_are_cleaned_without_touching_safe_custom_roles(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            teams.ensure_seeded(data)
            safe = dict(id='custom', host='codex', model='company-code', model_provider='custom-company',
                        codex_profile='custom-profile', prompt='保留自定义职责')
            bad = dict(model='aiden_gw/agentplan/gpt-6.1-sol', model_provider='arkcli-agent-plan',
                       codex_profile='ark-connector', effort='high')
            cfg = dict(id='custom-team', roles=[dict(safe, fallback_channels=[bad]), dict(safe, id='plan', **bad),
                                              dict(safe, id='prefix', model='arkcli-agent-plan/gpt-6.1-sol')])
            with closing(teams._open_db(data, write=True)) as db, db:
                db.execute('INSERT INTO team_sessions VALUES(?,?,?,?)', ('custom-plan', json.dumps(cfg), '{}', 1))
                db.execute('DELETE FROM team_meta WHERE key=?', (teams._AIDEN_ONLY_AIU_FALLBACK_MARKER,))
            teams.ensure_seeded(data)
            with closing(teams._open_db(data)) as db:
                migrated = json.loads(db.execute('SELECT config_json FROM team_sessions WHERE root_session_id=?',
                                                 ('custom-plan',)).fetchone()[0])
            self.assertEqual(migrated['roles'][0], dict(safe, fallback_channels=[]))
            self.assertEqual(migrated['roles'][1]['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(migrated['roles'][1]['prompt'], safe['prompt'])
            self.assertEqual(migrated['roles'][2]['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(cfg['roles'][1]['model'], bad['model'])

    def test_clean_aiden_only_config_handles_override_dict_with_id_key(self):
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev-company')
        cfg['_session_overrides'] = {
            'roles': {
                '1-2': {
                    'id': '1-2',
                    'model': 'aiden_gw/agentplan/gpt-6.1-sol',
                    'model_provider': 'arkcli-agent-plan',
                    'codex_profile': 'ark-connector',
                }
            }
        }
        upgraded = teams._clean_aiden_only_config(cfg)
        override = upgraded['_session_overrides']['roles']['1-2']
        self.assertEqual(override['id'], '1-2')
        self.assertEqual(override['model'], 'aiden_gw/gpt-6.1-sol')
        self.assertEqual(override['model_provider'], 'aiden_gw')
        self.assertEqual(override['codex_profile'], '')
        self.assertEqual(teams._clean_aiden_only_config(upgraded), upgraded)


def fallback_without_effort(target):
    return {key: target.get(key, '') for key in ('model', 'model_provider', 'codex_profile')}
