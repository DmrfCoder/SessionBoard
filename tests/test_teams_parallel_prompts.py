"""Tests for lightweight scope-based parallel coding protocol, path scope helpers,
parallel slot `role_id` normalization, v5 preset migration, and prompt disciplines.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import hook_bridge, teams


class TeamsParallelAndPromptsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        patcher = patch.object(paths, 'DATA_DIR', self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        teams._invalidate_cache()

    def test_parse_delegations_backward_compatibility_and_v3(self):
        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        long_slice = '  多空格\t\n' + ('超长需求名称' * 10)
        text = (
            f'<tower-delegate to="coder" slice="{long_slice}" scope="tatai\\core\\a.py, ./tests/test_a.py/" '
            'effort="high" fresh="true" verify="targeted">实现模块 A</tower-delegate>\n'
            '<tower-delegate to="coder" slice="auth-flow / v2" scope="tatai/core/b.py; tests/test_b.py" '
            'parallel="FALSE">实现模块 B</tower-delegate>\n'
            '<tower-delegate to="coder" slice="   " scope=" , ; " parallel="true">空白过滤</tower-delegate>\n'
            '<tower-delegate to="operator" fallback="cli" parallel="No">无头检查</tower-delegate>\n'
            '<tower-delegate to="researcher" slice="可逆开关" parallel="0">调研开关</tower-delegate>'
        )

        # Default 4-tuple, include_fresh 5-tuple, include_verify 5-tuple, v2/full 6-tuple stay 100% compatible
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles']),
            [
                (by_id['coder'], '实现模块 A', False, 'high'),
                (by_id['coder'], '实现模块 B', False, None),
                (by_id['coder'], '空白过滤', False, None),
                (by_id['operator'], '无头检查', True, None),
                (by_id['researcher'], '调研开关', False, None),
            ],
        )
        self.assertEqual(
            teams.parse_delegations_extended(text, cfg['roles']),
            [
                (by_id['coder'], '实现模块 A', False, 'high', True),
                (by_id['coder'], '实现模块 B', False, None, False),
                (by_id['coder'], '空白过滤', False, None, False),
                (by_id['operator'], '无头检查', True, None, False),
                (by_id['researcher'], '调研开关', False, None, False),
            ],
        )
        self.assertEqual(
            teams.parse_delegations(text, cfg['roles'], include_verify=True),
            [
                (by_id['coder'], '实现模块 A', False, 'high', 'targeted'),
                (by_id['coder'], '实现模块 B', False, None, None),
                (by_id['coder'], '空白过滤', False, None, None),
                (by_id['operator'], '无头检查', True, None, None),
                (by_id['researcher'], '调研开关', False, None, None),
            ],
        )
        expected_6 = [
            (by_id['coder'], '实现模块 A', False, 'high', True, 'targeted'),
            (by_id['coder'], '实现模块 B', False, None, False, None),
            (by_id['coder'], '空白过滤', False, None, False, None),
            (by_id['operator'], '无头检查', True, None, False, None),
            (by_id['researcher'], '调研开关', False, None, False, None),
        ]
        self.assertEqual(teams.parse_delegations_v2(text, cfg['roles']), expected_6)
        self.assertEqual(teams.parse_delegations_full(text, cfg['roles']), expected_6)

        # include_parallel=True -> 5-tuple when alone
        p_only = teams.parse_delegations(text, cfg['roles'], include_parallel=True)
        self.assertEqual(len(p_only[0]), 5)
        self.assertEqual(p_only[2][4], {})

        # parse_delegations_v3 -> 7-tuple with parallel_meta
        v3 = teams.parse_delegations_v3(text, cfg['roles'])
        expected_slice_0 = ('多空格 ' + ('超长需求名称' * 10))[:40]
        self.assertEqual(
            v3,
            [
                (
                    by_id['coder'],
                    '实现模块 A',
                    False,
                    'high',
                    True,
                    'targeted',
                    {'slice': expected_slice_0, 'scope': ['tatai/core/a.py', 'tests/test_a.py']},
                ),
                (
                    by_id['coder'],
                    '实现模块 B',
                    False,
                    None,
                    False,
                    None,
                    {'slice': 'auth-flow / v2', 'scope': ['tatai/core/b.py', 'tests/test_b.py'], 'parallel': False},
                ),
                (by_id['coder'], '空白过滤', False, None, False, None, {}),
                (by_id['operator'], '无头检查', True, None, False, None, {'parallel': False}),
                (by_id['researcher'], '调研开关', False, None, False, None, {'slice': '可逆开关', 'parallel': False}),
            ],
        )

    def test_scope_normalization_narrow_check_and_overlap(self):
        self.assertEqual(
            teams.normalize_delegate_scope(' tatai\\core\\a.py , ./tests/test_a.py/ ; ; tatai/core/a.py '),
            ['tatai/core/a.py', 'tests/test_a.py'],
        )
        self.assertEqual(
            teams.normalize_delegate_scope(['./web/src/', 'web\\src\\app.js', '']),
            ['web/src', 'web/src/app.js'],
        )
        self.assertEqual(teams.normalize_delegate_scope('./'), ['.'])
        self.assertEqual(teams.normalize_delegate_scope('/'), ['/'])
        self.assertEqual(teams.normalize_delegate_scope(None), [])

        # Narrow scope checks
        self.assertTrue(teams.is_narrow_scope(['tatai/core/a.py', 'tests/test_a.py']))
        self.assertTrue(teams.is_narrow_scope(['tatai/core']))
        for bad in (
            [],
            ['.'],
            ['./'],
            ['..'],
            ['../outside.py'],
            ['tatai/../secrets'],
            ['/'],
            ['/abs/path'],
            ['C:/repo/a.py'],
            ['*'],
            ['**'],
            ['tatai/*'],
            ['tatai/**'],
            ['*.py'],
            ['tatai/a?.py'],
        ):
            with self.subTest(bad=bad):
                self.assertFalse(teams.is_narrow_scope(bad))

        # Overlap checks
        self.assertTrue(teams.scopes_overlap(['tatai/core/a.py'], ['tatai/core/a.py']))
        self.assertTrue(teams.scopes_overlap(['tatai/core'], ['tatai/core/a.py']))
        self.assertTrue(teams.scopes_overlap(['tatai/core/a.py'], ['tatai/core']))
        # Sibling directory prefix must NOT trigger false overlap
        self.assertFalse(teams.scopes_overlap(['a/b'], ['a/b2']))
        self.assertFalse(teams.scopes_overlap(['tatai/core/a.py', 'tests/test_a.py'], ['tatai/core/b.py', 'tests/test_b.py']))
        # Wildcard / empty / root / escape conservatively report overlap
        for unsafe in ([], ['.'], ['..'], ['*'], ['**'], ['tatai/*'], ['/etc/passwd']):
            with self.subTest(unsafe=unsafe):
                self.assertTrue(teams.scopes_overlap(unsafe, ['tatai/core/a.py']))
                self.assertTrue(teams.scopes_overlap(['tatai/core/a.py'], unsafe))

    def test_base_role_id_normalization_across_teams_and_hook_bridge(self):
        self.assertEqual(teams.base_role_id('coder#batch123:1'), 'coder')
        self.assertEqual(teams.base_role_id('researcher#b1:2'), 'researcher')
        self.assertEqual(teams.base_role_id('coder#x#y'), 'coder')
        self.assertEqual(teams.base_role_id('code-reviewer'), 'code-reviewer')
        self.assertEqual(teams.base_role_id(''), '')
        self.assertIsNone(teams.base_role_id(None))

        sid = 'p-root-001'
        cfg = teams.daily_dev_preset()
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        worker_sid = 'worker-coder-slot-1'
        teams.bind_worker_session(sid, 'coder#batch99:1', worker_sid, 'codex', worker_sid, data_dir=self.data)

        teams.append_ledger_entry(sid, 'role_reply', '并行编码切片回执', role_id='coder', data_dir=self.data)
        teams.append_ledger_entry(sid, 'role_reply', '调研员发现接口定义', role_id='researcher', data_dir=self.data)

        hook_delta = teams.consume_worker_delta_for_desktop_hook(worker_sid, data_dir=self.data)
        self.assertIsNotNone(hook_delta)
        self.assertNotIn('并行编码切片回执', hook_delta['system_message'])
        self.assertIn('调研员发现接口定义', hook_delta['system_message'])
        # Cursor updated on exact `coder#batch99:1` row
        slot_row = teams.get_team_session(sid, data_dir=self.data)['workers']['coder#batch99:1']
        self.assertEqual(slot_row['cursor_seq'], 2)

        # hook_bridge resolves worker slot key back to base role ID
        board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={})
        event = {'hook_event_name': 'PreToolUse', 'provider': 'codex', 'session_id': worker_sid, 'tool_name': 'Read'}
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            hook_bridge.request_policy(board, event)
            payload = post.call_args.args[1]
            self.assertEqual(payload['team_role_id'], 'coder')
            self.assertFalse(payload['is_coordinator'])

    def test_daily_dev_v5_prompts_and_non_destructive_migration(self):
        catalog = teams.load_catalog(self.data)
        daily = next(p for p in catalog['presets'] if p['id'] == 'daily-dev')
        by_id = {r['id']: r for r in daily['roles']}

        lead_prompt = by_id['lead']['prompt']
        reviewer_prompt = by_id['reviewer']['prompt']
        self.assertIn('slice="简短需求名"', lead_prompt)
        self.assertIn('scope="路径1,路径2"', lead_prompt)
        self.assertIn('parallel="false"', lead_prompt)
        self.assertIn('compaction', lead_prompt)
        self.assertIn('[需人工前置]', lead_prompt)
        self.assertNotIn('worktree', lead_prompt.lower())
        self.assertIn('git diff', reviewer_prompt)
        self.assertIn('严禁机械重跑同一批常规单测', reviewer_prompt)

        # 1) Unmodified v4 lead + v4 reviewer -> both upgraded cleanly
        v4_preset = json.loads(json.dumps(daily))
        v4_preset['roles'][0]['prompt'] = '\n' + teams._DAILY_DEV_V4_FACTORY_LEAD_PROMPT.replace('\n', ' \n ')
        next(r for r in v4_preset['roles'] if r['id'] == 'reviewer')['prompt'] = (
            ' ' + teams._DAILY_DEV_V4_FACTORY_REVIEWER_PROMPT
        )
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v5'")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(v4_preset),))
        migrated_v4 = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == 'daily-dev')
        m_by_id = {r['id']: r for r in migrated_v4['roles']}
        self.assertEqual(m_by_id['lead']['prompt'], lead_prompt)
        self.assertEqual(m_by_id['reviewer']['prompt'], reviewer_prompt)

        # 2) Unmodified v3 lead + v4 reviewer -> both upgraded cleanly
        v3_preset = json.loads(json.dumps(daily))
        v3_preset['roles'][0]['prompt'] = teams._DAILY_DEV_V3_FACTORY_LEAD_PROMPT
        next(r for r in v3_preset['roles'] if r['id'] == 'reviewer')['prompt'] = teams._DAILY_DEV_V4_FACTORY_REVIEWER_PROMPT
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v5'")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(v3_preset),))
        migrated_v3 = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == 'daily-dev')
        m3_by_id = {r['id']: r for r in migrated_v3['roles']}
        self.assertEqual(m3_by_id['lead']['prompt'], lead_prompt)
        self.assertEqual(m3_by_id['reviewer']['prompt'], reviewer_prompt)

        # 3) Customizations on lead or reviewer must NEVER be overwritten
        custom_preset = json.loads(json.dumps(daily))
        custom_lead = teams._DAILY_DEV_V4_FACTORY_LEAD_PROMPT + '\n用户定制主控规则'
        custom_reviewer = teams._DAILY_DEV_V4_FACTORY_REVIEWER_PROMPT + '\n用户定制审查规则'
        custom_preset['roles'][0]['prompt'] = custom_lead
        next(r for r in custom_preset['roles'] if r['id'] == 'reviewer')['prompt'] = custom_reviewer
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v5'")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(custom_preset),))
        kept = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == 'daily-dev')
        k_by_id = {r['id']: r for r in kept['roles']}
        self.assertEqual(k_by_id['lead']['prompt'], custom_lead)
        self.assertEqual(k_by_id['reviewer']['prompt'], custom_reviewer)

    def test_build_worker_prompt_with_delta_scope_protocol_and_reviewer_discipline(self):
        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        sid = 'p-prompt-001'
        teams.enable_team_session(sid, cfg, data_dir=self.data)

        # Coordinator prompt documents slice/scope/parallel without worktree
        p_lead, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['lead'], '拆分多需求', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        proto = p_lead.split('委派协议')[1]
        self.assertIn('slice="简短需求名"', proto)
        self.assertIn('scope="路径1,路径2"', proto)
        self.assertIn('parallel="false"', proto)
        self.assertNotIn('worktree', p_lead.lower())

        # Parallel coder receives parallel_scope_note before instruction and strips cleanly
        p_coder, _ = teams.build_worker_prompt_with_delta(
            sid,
            cfg,
            by_id['coder'],
            '实现开关接口',
            parallel_scope_note='本分片【可逆开关】允许范围：tatai/core/a.py, tests/test_a.py',
            data_dir=self.data,
        )
        self.assertIn('同目录并行文件边界纪律', p_coder)
        self.assertIn('tatai/core/a.py, tests/test_a.py', p_coder)
        self.assertLess(p_coder.index('同目录并行文件边界纪律'), p_coder.index('实现开关接口'))
        self.assertEqual(teams.strip_team_envelopes(p_coder), '实现开关接口')

        # Blank parallel_scope_note does not inject section
        p_coder_plain, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['coder'], '普通单', parallel_scope_note='   ', data_dir=self.data,
        )
        self.assertNotIn('同目录并行文件边界纪律', p_coder_plain)

        # Reviewer gets diff-focus & deduplication discipline; researcher & coder do not
        p_rev, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['reviewer'], '审查改动', data_dir=self.data,
        )
        self.assertIn('优先基于本轮变更差异审查', p_rev)
        self.assertIn('勿机械重复执行编码刚跑通的常规测试套件', p_rev)

        custom_code_rev = dict(by_id['reviewer'], id='code-reviewer', review_gate=True)
        p_crev, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, custom_code_rev, '审查改动', data_dir=self.data,
        )
        self.assertIn('优先基于本轮变更差异审查', p_crev)

        p_res, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['researcher'], '摸底仓库', data_dir=self.data,
        )
        self.assertNotIn('勿机械重复执行编码刚跑通的常规测试套件', p_res)
        self.assertNotIn('勿机械重复执行编码刚跑通的常规测试套件', p_coder_plain)

    def test_ops_default_medium_effort_v6_migration_and_coordinator_hint(self):
        # 1) Fresh factory defaults in both daily_dev_preset() and default_seed_roles()
        daily_ops = next(r for r in teams.daily_dev_preset()['roles'] if r['id'] == 'ops')
        seed_ops = next(r for r in teams.default_seed_roles() if r['id'] == 'ops')
        self.assertEqual(daily_ops['effort'], 'medium')
        self.assertEqual(seed_ops['effort'], 'medium')

        # Catalog & reset_seed_catalog preserve ops medium and record seed_daily_dev_v5/v6
        catalog = teams.load_catalog(self.data)
        cat_daily_ops = next(
            r for r in next(p for p in catalog['presets'] if p['id'] == 'daily-dev')['roles']
            if r['id'] == 'ops'
        )
        cat_role_ops = next(r for r in catalog['roles'] if r['id'] == 'ops')
        self.assertEqual(cat_daily_ops['effort'], 'medium')
        self.assertEqual(cat_role_ops['effort'], 'medium')

        teams.reset_seed_catalog(self.data)
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db:
            meta_keys = {
                row[0] for row in db.execute(
                    "SELECT key FROM team_meta WHERE key IN ('seed_daily_dev_v5', 'seed_daily_dev_v6')"
                ).fetchall()
            }
        self.assertEqual(meta_keys, {'seed_daily_dev_v5', 'seed_daily_dev_v6'})

        # 2) Unmodified v5 `ops` (codex + high + factory prompt) upgrades cleanly in BOTH preset and team_roles
        v5_preset = json.loads(json.dumps(next(p for p in catalog['presets'] if p['id'] == 'daily-dev')))
        preset_ops = next(r for r in v5_preset['roles'] if r['id'] == 'ops')
        preset_ops['effort'] = 'high'
        preset_ops['prompt'] = '\n ' + teams._DAILY_DEV_V5_FACTORY_OPS_PROMPT + ' '
        v5_role_ops = json.loads(json.dumps(cat_role_ops))
        v5_role_ops['effort'] = 'high'
        v5_role_ops['prompt'] = teams._DAILY_DEV_V5_FACTORY_OPS_PROMPT
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v6'")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(v5_preset),))
            db.execute("UPDATE team_roles SET spec_json=? WHERE role_id='ops'", (json.dumps(v5_role_ops),))

        upgraded_cat = teams.load_catalog(self.data)
        upgraded_preset_ops = next(
            r for r in next(p for p in upgraded_cat['presets'] if p['id'] == 'daily-dev')['roles']
            if r['id'] == 'ops'
        )
        upgraded_role_ops = next(r for r in upgraded_cat['roles'] if r['id'] == 'ops')
        self.assertEqual(upgraded_preset_ops['effort'], 'medium')
        self.assertEqual(upgraded_role_ops['effort'], 'medium')

        # 3) Customized `ops` prompt, effort (`xhigh` / `low`), or host must NEVER be overwritten
        for label, patch_fn in (
            ('custom_prompt', lambda r: r.update(effort='high', prompt=teams._DAILY_DEV_V5_FACTORY_OPS_PROMPT + '\n自定义排障规则')),
            ('custom_effort_xhigh', lambda r: r.update(effort='xhigh', prompt=teams._DAILY_DEV_V5_FACTORY_OPS_PROMPT)),
            ('custom_effort_low', lambda r: r.update(effort='low', prompt=teams._DAILY_DEV_V5_FACTORY_OPS_PROMPT)),
            ('custom_host', lambda r: r.update(host='claude', effort='high', prompt=teams._DAILY_DEV_V5_FACTORY_OPS_PROMPT)),
        ):
            with self.subTest(case=label):
                custom_preset = json.loads(json.dumps(v5_preset))
                c_preset_ops = next(r for r in custom_preset['roles'] if r['id'] == 'ops')
                patch_fn(c_preset_ops)
                c_role_ops = json.loads(json.dumps(v5_role_ops))
                patch_fn(c_role_ops)
                expected_effort = c_preset_ops['effort']
                expected_prompt = c_preset_ops['prompt']
                with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
                    db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v6'")
                    db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(custom_preset),))
                    db.execute("UPDATE team_roles SET spec_json=? WHERE role_id='ops'", (json.dumps(c_role_ops),))
                kept_cat = teams.load_catalog(self.data)
                k_preset_ops = next(
                    r for r in next(p for p in kept_cat['presets'] if p['id'] == 'daily-dev')['roles']
                    if r['id'] == 'ops'
                )
                k_role_ops = next(r for r in kept_cat['roles'] if r['id'] == 'ops')
                self.assertEqual(k_preset_ops['effort'], expected_effort)
                self.assertEqual(k_preset_ops['prompt'], expected_prompt)
                self.assertEqual(k_role_ops['effort'], expected_effort)
                self.assertEqual(k_role_ops['prompt'], expected_prompt)

        # 4) Coordinator protocol injects @ops medium/escalation hint ONLY when `ops` is enabled & coordinator=True
        cfg = teams.daily_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        sid = 'p-ops-hint-001'
        teams.enable_team_session(sid, cfg, data_dir=self.data)

        p_coord_on, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['lead'], '安排回测', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertIn('排障与回测员（@ops）默认采用中等思考深度（medium）以加快部署与测试轮询；仅在极复杂多服务根因排障时按单临时指定 effort="high"。', p_coord_on)

        # Disabled `ops` omits the hint cleanly
        cfg_ops_off = json.loads(json.dumps(cfg))
        next(r for r in cfg_ops_off['roles'] if r['id'] == 'ops')['enabled'] = False
        p_coord_off, _ = teams.build_worker_prompt_with_delta(
            sid, cfg_ops_off, by_id['lead'], '安排回测', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertNotIn('排障与回测员（@ops）默认采用中等思考深度（medium）', p_coord_off)

        # Non-coordinator role omits coordinator hint even if allow_delegation=True
        p_non_coord, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['coder'], '写代码', allow_delegation=True, is_coordinator=False, data_dir=self.data,
        )
        self.assertNotIn('排障与回测员（@ops）默认采用中等思考深度（medium）', p_non_coord)


if __name__ == '__main__':
    unittest.main()
