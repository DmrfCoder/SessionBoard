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
        self.expected = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))

    def write_catalog(self, catalog, name='catalog.json'):
        path = self.temp_dir / name
        path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        return path

    def assert_catalog(self, actual, expected=None):
        if expected is None:
            expected = self.expected
        # List and dictionary equality checks ordering and every serialized field.
        self.assertEqual(actual['roles'], expected['roles'])
        self.assertEqual(actual['presets'], expected['presets'])

    def assert_seed_markers(self):
        with closing(sqlite3.connect(self.data_dir / 'teams.sqlite3')) as conn:
            markers = dict(conn.execute('SELECT key, value FROM team_meta'))
        self.assertEqual(
            markers,
            dict.fromkeys(teams._REQUIRED_SEED_MARKERS | {'seed_daily_dev_v1'}, '1'),
        )

    def test_fresh_catalog_matches_shipped_json(self):
        self.assertEqual(teams.load_default_team_catalog(), self.expected)
        self.assertEqual(teams.default_seed_roles(), self.expected['roles'])
        self.assertEqual(teams.default_seed_presets(), self.expected['presets'])
        self.assertEqual([p['id'] for p in teams.legacy_seed_presets()], LEGACY_PRESET_IDS)

        teams.ensure_seeded(self.data_dir)
        actual = teams.load_catalog(self.data_dir)
        self.assertEqual([r['id'] for r in actual['roles']], ROLE_IDS)
        self.assertEqual([p['id'] for p in actual['presets']], ['tiered-dev'])
        self.assertEqual(actual['presets'][0]['name'], '研发职级梯队')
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

        with patch.object(teams, 'DEFAULT_TEAM_CATALOG_PATH', self.temp_dir / 'missing.json'):
            teams.ensure_seeded(self.data_dir)
            actual = teams.load_catalog(self.data_dir)
        self.assertEqual([p['id'] for p in actual['presets']], ['daily-dev', 'local-team', 'tiered-dev'])
        self.assertEqual(actual['presets'][1], custom)
        self.assertEqual([r['id'] for r in actual['roles']], [custom['roles'][0]['id'], 'researcher', 'ops', 'qa'])
        self.assertEqual(actual['roles'][0], custom['roles'][0])
        with closing(sqlite3.connect(self.data_dir / 'teams.sqlite3')) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT spec_json, sort_order, updated_at FROM team_presets WHERE preset_id='local-team'"
                ).fetchone(),
                (original, 1, 2.0),
            )
        self.assert_seed_markers()

    def test_shipped_catalog_is_sanitized(self):
        body = CATALOG_PATH.read_text(encoding='utf-8')
        self.assertNotRegex(body, r'(?i)dora|bytedcli|douyin|抖音|/users/|bytedance|字节|larkoffice')
        self.assertEqual(body, json.dumps(self.expected, ensure_ascii=False, indent=2) + '\n')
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
        self.assertEqual(research_route['mode'], 'custom')
        self.assertEqual(research_route['host'], 'antigravity')
        self.assertEqual(research_route['model'], 'gemini-4-neon-medium')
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
        python_paths = [str(payload), os.environ.get('PYTHONPATH', '')]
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
