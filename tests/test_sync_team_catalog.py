"""Test catalog synchronization using only disposable SQLite and JSON files."""

from contextlib import closing
import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import sync_team_catalog as sync
from tatai.core.teams import validate_role_spec, validate_team_config


ROLES = [
    {'id': 'qa', 'mention': ' @qa ', 'name': ' 测试员 ', 'host': ' CLAUDE ',
     'harness': ' cli ', 'prompt': ' 验证安装和交互。 ', 'updated_at': 101},
    {'id': 'dev', 'name': '研发', 'color': 'invalid', 'prompt': '实现功能。'},
    {'id': 'reviewer', 'name': '审查', 'review_gate': True, 'enabled': False},
]
PRESETS = [
    {'id': 'tiered-dev', 'name': '研发职级梯队', 'roles': [ROLES[0], ROLES[1]],
     'coordinator_role': '@dev', 'max_hops': 99, 'updated_at': 102},
    {'id': 'review', 'name': '审查编队', 'roles': [ROLES[2]], 'mode': 'pipeline'},
]


def create_db(path, roles=ROLES, presets=PRESETS, *, wal=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        if wal:
            conn.execute('PRAGMA journal_mode=WAL').fetchone()
        for table, id_col, rows in (
            ('team_roles', 'role_id', roles),
            ('team_presets', 'preset_id', presets),
        ):
            conn.execute(f'CREATE TABLE {table} ('
                         f'{id_col} TEXT PRIMARY KEY, spec_json TEXT NOT NULL, '
                         'sort_order INTEGER NOT NULL, updated_at REAL NOT NULL)')
            for index, item in enumerate(rows):
                # Two tied rows and timestamps in reverse order expose different ORDER BYs.
                sort_order = 1 if index == 0 else 0
                conn.execute(f'INSERT INTO {table} VALUES (?, ?, ?, ?)',
                             (item['id'], json.dumps(item), sort_order, 100 - index))
        conn.commit()


class SyncTeamCatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.db = self.root / 'source ?# 中文' / 'teams.sqlite3'
        self.out = self.root / 'catalog.json'

    def run_cli(self, *args, out=None):
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        return subprocess.run(
            [sys.executable, '-B', str(Path(sync.__file__).resolve()),
             '--out', str(self.out if out is None else out), *map(str, args)],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=10,
        )

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, '')

    def read_catalog(self):
        return json.loads(self.out.read_text(encoding='utf-8'))

    def test_export_preserves_order_and_formats_normalized_catalog(self):
        create_db(self.db)
        result = self.run_cli('--db', self.db)
        self.assert_success(result)
        self.assertIn('角色 3 个，编队 2 个', result.stdout)
        expected = {
            'schema_version': 1,
            'roles': [validate_role_spec(ROLES[index]) for index in (1, 2, 0)],
            'presets': [validate_team_config(PRESETS[index]) for index in (1, 0)],
        }
        expected_bytes = (json.dumps(expected, ensure_ascii=False, indent=2) + '\n').encode()
        self.assertEqual(self.out.read_bytes(), expected_bytes)
        self.assertNotIn(b'updated_at', expected_bytes)
        self.assert_success(self.run_cli('--data-dir', self.db.parent))
        self.assertEqual(self.out.read_bytes(), expected_bytes)

    def test_dry_run_previews_creation_and_updates_without_writing(self):
        create_db(self.db)
        result = self.run_cli('--db', self.db, '--dry-run')
        self.assert_success(result)
        self.assertIn('将创建', result.stdout)
        self.assertIn('角色 3 个，编队 2 个', result.stdout)
        self.assertFalse(self.out.exists())

        self.out.write_bytes(b'original catalog')
        result = self.run_cli('--db', self.db, '--dry-run')
        self.assert_success(result)
        self.assertIn('将更新', result.stdout)
        self.assertEqual(self.out.read_bytes(), b'original catalog')

    def test_check_uses_exact_export_bytes_and_never_writes(self):
        create_db(self.db)
        self.assert_success(self.run_cli('--db', self.db))
        self.assert_success(self.run_cli('--db', self.db, '--check'))
        changed = self.out.read_bytes().rstrip(b'\n')
        self.out.write_bytes(changed)
        result = self.run_cli('--db', self.db, '--check')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('不一致', result.stderr)
        self.assertEqual(self.out.read_bytes(), changed)

    def test_check_catalog_validates_without_any_database(self):
        self.out.write_text(json.dumps(
            {'schema_version': 1, 'roles': ROLES, 'presets': PRESETS},
            ensure_ascii=False,
        ), encoding='utf-8')
        self.assert_success(self.run_cli('--check-catalog', '--db', self.db))
        self.assertFalse(self.db.exists())

    def test_check_catalog_rejects_malformed_invalid_empty_or_sensitive_input(self):
        invalid = [
            ('malformed JSON', '{bad json', 'Expecting property name'),
            ('duplicate keys', '{"roles": ["bytedcli"], "roles": []}', 'JSON 对象含重复字段'),
            ('non-finite number', '{"schema_version": 1, "roles": NaN}', 'JSON 含非有限数字'),
            ('wrong schema', {'schema_version': True}, 'schema_version=1'),
            ('empty roles', {'roles': []}, 'roles 必须为非空数组'),
            ('empty presets', {'presets': []}, 'presets 必须为非空数组'),
            ('empty team', {'presets': [{'id': 'empty', 'roles': []}]}, 'presets[empty] 配置无效'),
            ('duplicate role', {'roles': [ROLES[0], ROLES[0]]}, 'roles[qa] 的 ID 重复'),
            ('invalid role', {'roles': [{'id': 'qa', 'host': 'invalid'}]}, 'roles[qa] 配置无效'),
            ('sensitive prompt', {'roles': [dict(ROLES[0], prompt='请用 BytedCLI')]},
             'roles[qa].prompt'),
        ]
        for name, changes, detail in invalid:
            with self.subTest(name=name):
                raw = changes if isinstance(changes, str) else json.dumps(
                    {'schema_version': 1, 'roles': ROLES, 'presets': PRESETS, **changes},
                    ensure_ascii=False,
                )
                self.out.write_text(raw, encoding='utf-8')
                result = self.run_cli('--check-catalog')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(detail, result.stderr)
                self.assertEqual(self.out.read_text(encoding='utf-8'), raw)

    def test_sensitive_sources_are_blocked_without_overwriting_target(self):
        keywords = (
            ('Dora 云真机', 'Dora', False),
            ('BYTEDCLI', 'bytedcli', False),
            ('抖音', '抖音', False),
            ('/Users/alice/code', '本机用户绝对路径', True),
            ('ghp_1234567890123456789012', 'ghp_ Token', True),
        )
        for index, (keyword, rule, redact) in enumerate(keywords):
            with self.subTest(rule=rule):
                db = self.root / str(index) / 'teams.sqlite3'
                roles = [dict(ROLES[0], prompt=f'使用{keyword}执行检查。')]
                nested = [dict(PRESETS[0], roles=roles)]
                create_db(db, roles, nested)
                self.out.write_bytes(b'existing')
                for action in ([], ['--check'], ['--dry-run']):
                    result = self.run_cli('--db', db, *action)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('roles[qa].prompt', result.stderr)
                    self.assertIn('presets[tiered-dev].roles[qa].prompt', result.stderr)
                    self.assertIn(rule, result.stderr)
                    if redact:
                        self.assertNotIn(keyword, result.stderr)
                    self.assertEqual(self.out.read_bytes(), b'existing')

    def test_guard_walks_nested_strings_and_covers_remaining_rules(self):
        samples = [
            'DORA-CLOUD-DEVICE', '字节BYTEDANCE业务', 'Douyin', 'LarkOffice',
            'alice@bytedance.com', '/home/alice', r'C:\Users\alice',
            'sk-1234567890abcdef', 'xoxp-test', 'cli_1234567890ab',
            '-----BEGIN OPENSSH PRIVATE KEY-----', '使用Dora执行',
        ]
        catalog = {'roles': [], 'presets': [{
            'id': 'tiered-dev', 'extra': {'strings': samples + ['adorable Pandora dorado']},
        }]}
        findings = sync.find_sensitive_findings(catalog)
        positions = {f'presets[tiered-dev].extra.strings[{i}]' for i in range(len(samples))}
        self.assertEqual({path for path, _, _ in findings}, positions)

    def test_auto_discovery_prefers_tower_then_tatai_then_codex(self):
        support = self.home / 'Library' / 'Application Support'
        tower = support / 'Tower' / 'teams.sqlite3'
        tatai = support / 'Tatai' / 'teams.sqlite3'
        codex = self.home / '.codex' / 'session-board-ui' / 'teams.sqlite3'
        create_db(tower, [], [])
        create_db(tatai, [dict(ROLES[0], name='Tatai')], PRESETS)
        create_db(codex, [dict(ROLES[0], name='Codex')], PRESETS)
        self.assert_success(self.run_cli())
        self.assertEqual(self.read_catalog()['roles'][0]['name'], 'Tatai')

        with closing(sqlite3.connect(tower)) as conn:
            conn.execute('INSERT INTO team_roles VALUES (?, ?, ?, ?)',
                         ('qa', json.dumps(dict(ROLES[0], name='Tower')), 0, 0))
            conn.commit()
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('presets 必须为非空数组', result.stderr)
        with closing(sqlite3.connect(tower)) as conn:
            conn.execute('INSERT INTO team_presets VALUES (?, ?, ?, ?)',
                         ('tiered-dev', json.dumps(PRESETS[0]), 0, 0))
            conn.commit()
        self.assert_success(self.run_cli())
        self.assertEqual(self.read_catalog()['roles'][0]['name'], 'Tower')

        tower.unlink()
        tatai.unlink()
        self.assert_success(self.run_cli())
        self.assertEqual(self.read_catalog()['roles'][0]['name'], 'Codex')
        codex.unlink()
        self.assertNotEqual(self.run_cli().returncode, 0)

    def test_read_only_wal_database_without_sidecars_is_not_modified(self):
        create_db(self.db, wal=True)
        self.assertEqual(self.db.read_bytes()[18:20], b'\x02\x02')
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])
        self.addCleanup(self.db.parent.chmod, 0o700)
        self.db.chmod(0o400)
        self.db.parent.chmod(0o500)
        original = (self.db.read_bytes(), self.db.stat().st_mtime_ns)

        self.assert_success(self.run_cli('--db', self.db))

        self.assertEqual((self.db.read_bytes(), self.db.stat().st_mtime_ns), original)
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_export_reads_the_latest_committed_wal_rows(self):
        create_db(self.db, wal=True)
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute('UPDATE team_roles SET spec_json=? WHERE role_id=?',
                           (json.dumps(dict(ROLES[0], name='WAL latest')), 'qa'))
            writer.commit()
            wal = self.db.with_name(self.db.name + '-wal')
            self.assertGreater(wal.stat().st_size, 0)
            stable_files = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                            for path in self.db.parent.iterdir()}
            self.assert_success(self.run_cli('--db', self.db))
            self.assertEqual(self.read_catalog()['roles'][-1]['name'], 'WAL latest')
            self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                              for path in self.db.parent.iterdir()}, stable_files)

    def test_missing_shm_with_uncheckpointed_wal_fails_without_stale_output(self):
        create_db(self.db, wal=True)
        self.out.write_bytes(b'original')
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("DELETE FROM team_roles WHERE role_id='qa'")
            writer.commit()
            shm = self.db.with_name(self.db.name + '-shm')
            shm.unlink()
            result = self.run_cli('--db', self.db)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('WAL 尚有数据', result.stderr)
            self.assertFalse(shm.exists())
            self.assertEqual(self.out.read_bytes(), b'original')

    def test_missing_source_is_not_created_and_output_cannot_alias_source(self):
        self.assertNotEqual(self.run_cli('--db', self.db).returncode, 0)
        self.assertFalse(self.db.exists())
        create_db(self.db)
        original = self.db.read_bytes()
        result = self.run_cli('--db', self.db, out=self.db)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--out 不能指向源数据库', result.stderr)
        self.assertEqual(self.db.read_bytes(), original)

    def test_atomic_replace_failure_preserves_target_and_removes_temp_file(self):
        self.out.write_bytes(b'original')
        with patch.object(sync.os, 'replace', side_effect=OSError('replace failed')):
            with self.assertRaisesRegex(OSError, 'replace failed'):
                sync.atomic_write(self.out, b'new')
        self.assertEqual(self.out.read_bytes(), b'original')
        self.assertEqual(list(self.root.glob('.catalog.json.*')), [])

    def test_legacy_preset_without_spec_id_uses_database_id(self):
        create_db(self.db)
        raw = copy.deepcopy(PRESETS[0])
        del raw['id']
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('UPDATE team_presets SET spec_json=? WHERE preset_id=?',
                         (json.dumps(raw), 'tiered-dev'))
            conn.commit()
        self.assert_success(self.run_cli('--db', self.db))
        self.assertEqual(self.read_catalog()['presets'][-1]['id'], 'tiered-dev')
        self.assert_success(self.run_cli('--db', self.db, '--check'))
