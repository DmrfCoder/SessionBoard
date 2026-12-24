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
        teams.ensure_seeded(self.data)
        daily = teams.validate_team_config(teams.daily_dev_preset())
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
            db.execute("INSERT INTO team_presets VALUES('daily-dev', ?, -1, 1)", (json.dumps(v4_preset),))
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

        # Delegation stays in the shared workspace. Probe restrictions are a separate protocol.
        p_lead, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['lead'], '拆分多需求', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        proto = p_lead.split('主控拆解与委派协议', 1)[1].split('\n\n', 1)[0]
        self.assertIn('slice="简短需求名"', proto)
        self.assertIn('scope="路径1,路径2"', proto)
        self.assertIn('parallel="false"', proto)
        self.assertNotIn('worktree', proto.lower())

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

    def test_universal_early_stopping_and_compact_return_protocol(self):
        daily = teams.daily_dev_preset()
        daily_by_id = {r['id']: r for r in daily['roles']}
        tiered = teams.tiered_dev_preset()
        tiered_by_id = {r['id']: r for r in tiered['roles']}
        custom = teams.validate_team_config({
            'id': 'custom-compact',
            'name': '自定义紧凑回传队',
            'mode': 'dynamic',
            'coordinator_role': 'owner',
            'roles': [
                {'id': 'owner', 'mention': 'owner', 'name': '总控', 'host': 'antigravity', 'can_delegate': True},
                {'id': 'helper', 'mention': 'helper', 'name': '助手', 'host': 'codex'},
            ],
        })
        sid = 'p-early-stop-001'
        teams.enable_team_session(sid, daily, data_dir=self.data)

        # 1) All coordinators (`lead`, `2-2`, `3-1`, custom) get the compact delegation rule in 主控拆解与委派协议
        #    and do NOT get the sub-worker return discipline.
        for cfg_obj, coord_role in (
            (daily, daily_by_id['lead']),
            (tiered, tiered_by_id['2-2']),
            (tiered, tiered_by_id['3-1']),
            (custom, custom['roles'][0]),
        ):
            p_coord, _ = teams.build_worker_prompt_with_delta(
                sid, cfg_obj, coord_role, '排查核心问题', allow_delegation=True, is_coordinator=True, data_dir=self.data,
            )
            self.assertIn('mode="research" 仅静态只读（待证问题/停止条件/锚点）', p_coord)
            self.assertNotIn('回执纪律（铁证即止 + 精简回传）', p_coord)

        # 2) ALL non-coordinator sub-workers (`1-2`, `2-1`, `2-2` as child, `researcher`, `ops`, `reviewer`, `operator`, `qa`, custom)
        #    receive the universal early-stopping + compact-return discipline.
        for cfg_obj, worker_role in (
            (tiered, tiered_by_id['1-2']),
            (tiered, tiered_by_id['2-1']),
            (tiered, tiered_by_id['2-2']),
            (tiered, tiered_by_id['operator']),
            (tiered, tiered_by_id['qa']),
            (daily, daily_by_id['researcher']),
            (daily, daily_by_id['ops']),
            (daily, daily_by_id['reviewer']),
            (custom, custom['roles'][1]),
        ):
            p_worker, _ = teams.build_worker_prompt_with_delta(
                sid, cfg_obj, worker_role, '执行子任务', is_coordinator=False, data_dir=self.data,
            )
            self.assertIn('回执纪律（铁证即止 + 精简回传）', p_worker)
            self.assertIn('仅回传精简结论、关键事实与证据坐标（路径/行号/时间戳/ID）', p_worker)

        # 3) Action disciplines for research, ops, and review enforce early-stopping + compact returns
        p_research, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, tiered_by_id['1-2'], '定位配置', action_mode='research', data_dir=self.data,
        )
        self.assertIn('坚持铁证即止（定位到能直接回答核心问题的最小充分证据链即刻收口停手', p_research)
        self.assertIn('1 句结论 + 3–5 条关键事实 + 证据坐标', p_research)

        p_ops, _ = teams.build_worker_prompt_with_delta(
            sid, daily, daily_by_id['ops'], '部署回测', action_mode='ops', data_dir=self.data,
        )
        self.assertIn('排障取证坚持铁证即止，精简回传结论、结构化原始指标与关键证据坐标', p_ops)

        p_review, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, tiered_by_id['2-2'], '独立审查', action_mode='review', data_dir=self.data,
        )
        self.assertIn('独立审阅本轮变更差异，按严重程度精简列出真实缺陷与证据坐标，严禁无目的全仓扫描或冗长复述', p_review)

    def test_ops_default_medium_effort_v6_migration_and_coordinator_hint(self):
        # 1) The legacy daily-dev preset and the current ops role use medium effort
        daily_ops = next(r for r in teams.daily_dev_preset()['roles'] if r['id'] == 'ops')
        seed_ops = next(r for r in teams.default_seed_roles() if r['id'] == 'ops')
        self.assertEqual(daily_ops['effort'], 'medium')
        self.assertEqual(seed_ops['effort'], 'medium')

        # Catalog and reset preserve the standalone ops role and record the v5/v6 markers
        catalog = teams.load_catalog(self.data)
        cat_role_ops = next(r for r in catalog['roles'] if r['id'] == 'ops')
        self.assertEqual(cat_role_ops['effort'], 'medium')

        restored = teams.reset_seed_catalog(self.data)
        restored_ops = next(r for r in restored['roles'] if r['id'] == 'ops')
        self.assertEqual(restored_ops['effort'], 'medium')
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db:
            meta_keys = {
                row[0] for row in db.execute(
                    "SELECT key FROM team_meta WHERE key IN ('seed_daily_dev_v5', 'seed_daily_dev_v6')"
                ).fetchall()
            }
        self.assertEqual(meta_keys, {'seed_daily_dev_v5', 'seed_daily_dev_v6'})

        # 2) Unmodified v5 `ops` (codex + high + factory prompt) upgrades cleanly in BOTH preset and team_roles
        v5_preset = teams.validate_team_config(teams.daily_dev_preset())
        preset_ops = next(r for r in v5_preset['roles'] if r['id'] == 'ops')
        preset_ops['effort'] = 'high'
        preset_ops['prompt'] = '\n ' + teams._DAILY_DEV_V5_FACTORY_OPS_PROMPT + ' '
        v5_role_ops = json.loads(json.dumps(cat_role_ops))
        v5_role_ops['effort'] = 'high'
        v5_role_ops['prompt'] = teams._DAILY_DEV_V5_FACTORY_OPS_PROMPT
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v6'")
            db.execute("INSERT INTO team_presets VALUES('daily-dev', ?, -1, 1)", (json.dumps(v5_preset),))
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
        self.assertIn('@ops 默认 effort="medium"，深层排障才用 "high"。', p_coord_on)

        # Disabled `ops` omits the hint cleanly
        cfg_ops_off = json.loads(json.dumps(cfg))
        next(r for r in cfg_ops_off['roles'] if r['id'] == 'ops')['enabled'] = False
        p_coord_off, _ = teams.build_worker_prompt_with_delta(
            sid, cfg_ops_off, by_id['lead'], '安排回测', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertNotIn('@ops 默认 effort="medium"', p_coord_off)

        # Non-coordinator role omits coordinator hint even if allow_delegation=True
        p_non_coord, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['coder'], '写代码', allow_delegation=True, is_coordinator=False, data_dir=self.data,
        )
        self.assertNotIn('@ops 默认 effort="medium"', p_non_coord)
        self.assertNotIn('禁止主控代跑终验取证', p_non_coord)

    def test_coordinator_anti_proxy_discipline_operator_fallback_and_v7_v3_migration(self):
        # 1) Runtime prompt injection for coordinators across daily-dev, tiered-dev, and custom dynamic teams
        daily = teams.daily_dev_preset()
        daily_by_id = {r['id']: r for r in daily['roles']}
        tiered = teams.tiered_dev_preset()
        tiered_by_id = {r['id']: r for r in tiered['roles']}
        custom_team = {
            'id': 'custom-ios',
            'name': '自定义团队',
            'mode': 'dynamic',
            'coordinator_role': 'ios-lead',
            'roles': [
                {'id': 'ios-lead', 'mention': 'ios-lead', 'name': '主控', 'host': 'antigravity', 'permission_mode': 'write', 'can_delegate': True},
                {'id': 'operator', 'mention': 'operator', 'name': '操作员', 'host': 'codex', 'permission_mode': 'standard'},
                {'id': 'coder', 'mention': 'coder', 'name': '开发', 'host': 'codex', 'permission_mode': 'write'},
            ],
        }
        sid = 'p-anti-proxy-001'
        teams.enable_team_session(sid, daily, data_dir=self.data)

        for cfg_obj, role_obj in (
            (daily, daily_by_id['lead']),
            (tiered, tiered_by_id['3-1']),
            (tiered, tiered_by_id['2-2']),
            (custom_team, custom_team['roles'][0]),
        ):
            p_coord, _ = teams.build_worker_prompt_with_delta(
                sid, cfg_obj, role_obj, '完成验收', allow_delegation=True, is_coordinator=True, data_dir=self.data,
            )
            self.assertIn('禁止主控代跑终验取证', p_coord)
            self.assertIn('安装/部署/浏览器/真机须派专职', p_coord)
            self.assertIn('原始回执', p_coord)
            self.assertNotIn('浏览器实测兜底纪律', p_coord)

        # @operator (and parallel slot id) receives isolated headless fallback; other workers do not
        for op_role in (daily_by_id['operator'], dict(daily_by_id['operator'], id='operator#b1:1')):
            p_op, _ = teams.build_worker_prompt_with_delta(
                sid, daily, op_role, '核验页面', data_dir=self.data,
            )
            self.assertIn('浏览器实测兜底纪律', p_op)
            self.assertIn('独立临时用户目录（--user-data-dir=/tmp/...）', p_op)
            self.assertNotIn('禁止主控代跑终验取证', p_op)

        for non_op in (daily_by_id['coder'], daily_by_id['qa'], daily_by_id['ops']):
            p_worker, _ = teams.build_worker_prompt_with_delta(
                sid, daily, non_op, '执行工单', data_dir=self.data,
            )
            self.assertNotIn('浏览器实测兜底纪律', p_worker)
            self.assertNotIn('禁止主控代跑终验取证', p_worker)

        # 2) Factory presets and reset_seed_catalog include v7 / v3 markers and concise wording
        self.assertIn('严禁在子角色验证失败后亲自代跑浏览器或回测并直接写进结单', daily_by_id['lead']['prompt'])
        self.assertIn('独立临时目录无头浏览器', daily_by_id['operator']['prompt'])
        self.assertIn('独立临时目录无头浏览器', tiered_by_id['operator']['prompt'])

        teams.reset_seed_catalog(self.data)
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db:
            markers = {
                r[0] for r in db.execute(
                    "SELECT key FROM team_meta WHERE key IN ('seed_daily_dev_v7', 'seed_tiered_dev_v3')"
                ).fetchall()
            }
        self.assertEqual(markers, {'seed_daily_dev_v7', 'seed_tiered_dev_v3'})

        # 3) Unmodified v6 daily-dev (lead + operator) and v2 tiered-dev (operator) upgrade cleanly
        v6_daily = teams.validate_team_config(teams.daily_dev_preset())
        next(r for r in v6_daily['roles'] if r['id'] == 'lead')['prompt'] = '\n' + teams._DAILY_DEV_V6_FACTORY_LEAD_PROMPT + ' '
        next(r for r in v6_daily['roles'] if r['id'] == 'operator')['prompt'] = ' ' + teams._DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT

        v2_tiered = teams.validate_team_config(teams.tiered_dev_preset())
        next(r for r in v2_tiered['roles'] if r['id'] == 'operator')['prompt'] = '\n' + teams._DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT

        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key IN ('seed_daily_dev_v7', 'seed_tiered_dev_v3')")
            db.execute("INSERT INTO team_presets VALUES('daily-dev', ?, -1, 1)", (json.dumps(v6_daily),))
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'", (json.dumps(v2_tiered),))

        upgraded = {p['id']: p for p in teams.load_catalog(self.data)['presets']}
        up_daily = {r['id']: r for r in upgraded['daily-dev']['roles']}
        up_tiered = {r['id']: r for r in upgraded['tiered-dev']['roles']}
        self.assertEqual(up_daily['lead']['prompt'], daily_by_id['lead']['prompt'])
        self.assertEqual(up_daily['operator']['prompt'], daily_by_id['operator']['prompt'])
        self.assertEqual(up_tiered['operator']['prompt'], tiered_by_id['operator']['prompt'])

        # 4) User-customized lead/operator prompts must NEVER be overwritten by v7 / v3 migrations
        custom_daily = json.loads(json.dumps(v6_daily))
        custom_lead_p = teams._DAILY_DEV_V6_FACTORY_LEAD_PROMPT + '\n用户定制主控'
        custom_op_p = teams._DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT + '\n用户定制操作员'
        next(r for r in custom_daily['roles'] if r['id'] == 'lead')['prompt'] = custom_lead_p
        next(r for r in custom_daily['roles'] if r['id'] == 'operator')['prompt'] = custom_op_p

        custom_tiered = json.loads(json.dumps(v2_tiered))
        custom_t_op_p = teams._DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT + '\n用户定制职级操作员'
        next(r for r in custom_tiered['roles'] if r['id'] == 'operator')['prompt'] = custom_t_op_p

        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key IN ('seed_daily_dev_v7', 'seed_tiered_dev_v3')")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(custom_daily),))
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'", (json.dumps(custom_tiered),))

        kept = {p['id']: p for p in teams.load_catalog(self.data)['presets']}
        k_daily = {r['id']: r for r in kept['daily-dev']['roles']}
        k_tiered = {r['id']: r for r in kept['tiered-dev']['roles']}
        self.assertEqual(k_daily['lead']['prompt'], custom_lead_p)
        self.assertEqual(k_daily['operator']['prompt'], custom_op_p)
        self.assertEqual(k_tiered['operator']['prompt'], custom_t_op_p)

    def test_final_gate_medium_v1_migration_preserves_customizations(self):
        # 1) The new default and legacy daily-dev both use low effort & max_rejections=1
        fresh = teams.load_catalog(self.data)
        self.assertEqual([p['id'] for p in fresh['presets']], ['tiered-dev', 'tiered-dev-claude', 'tiered-dev-company'])
        self.assertEqual(len(fresh['roles']), 9)
        self.assertEqual(fresh['presets'][0]['final_gate']['effort'], 'low')
        self.assertEqual(fresh['presets'][0]['final_gate']['max_rejections'], 1)
        daily = teams.validate_team_config(teams.daily_dev_preset())
        self.assertEqual(daily['final_gate']['effort'], 'low')
        self.assertEqual(daily['final_gate']['max_rejections'], 1)

        restored = teams.reset_seed_catalog(self.data)
        self.assertEqual(restored['presets'], fresh['presets'])
        self.assertEqual(restored['roles'], fresh['roles'])
        catalog = {'daily-dev': daily, 'tiered-dev': teams.validate_team_config(teams.tiered_dev_preset())}
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db:
            marker = db.execute(
                "SELECT value FROM team_meta WHERE key='seed_final_gate_low_v1'"
            ).fetchone()
        self.assertEqual(marker, ('1',))

        # 2) Unmodified factory daily-dev and tiered-dev with old effort='xhigh' / 'medium' migrate to 'low' & 1
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            for order, (pid, preset) in enumerate(catalog.items(), start=-1):
                old_preset = dict(preset, final_gate={
                    'enabled': True, 'host': 'auto', 'harness': 'cli', 'model': '',
                    'effort': 'xhigh', 'max_rejections': 2,
                })
                db.execute("INSERT OR REPLACE INTO team_presets VALUES(?,?,?,1)",
                           (pid, json.dumps(old_preset), order))
            db.execute("DELETE FROM team_meta WHERE key IN ('seed_final_gate_medium_v1', 'seed_final_gate_low_v1')")

        migrated = {p['id']: p for p in teams.load_catalog(self.data)['presets']}
        self.assertEqual(migrated['daily-dev']['final_gate']['effort'], 'low')
        self.assertEqual(migrated['daily-dev']['final_gate']['max_rejections'], 1)
        self.assertEqual(migrated['tiered-dev']['final_gate']['effort'], 'low')
        self.assertEqual(migrated['tiered-dev']['final_gate']['max_rejections'], 1)

        # 3) Customized built-ins (host/model/enabled changed) and custom presets MUST keep 'xhigh'
        custom_builtin = json.loads(json.dumps(catalog['daily-dev']))
        custom_builtin['final_gate'].update(host='claude', effort='xhigh')
        custom_model_builtin = json.loads(json.dumps(catalog['tiered-dev']))
        custom_model_builtin['final_gate'].update(model='opus', effort='xhigh')
        user_preset = json.loads(json.dumps(catalog['daily-dev']))
        user_preset['id'] = 'user-custom-gate'
        user_preset['name'] = '用户自建编队'
        user_preset['final_gate'].update(host='auto', model='', enabled=True, effort='xhigh')

        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key IN ('seed_final_gate_medium_v1', 'seed_final_gate_low_v1')")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(custom_builtin),))
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'", (json.dumps(custom_model_builtin),))
            db.execute(
                "INSERT OR REPLACE INTO team_presets(preset_id, spec_json, sort_order, updated_at) VALUES(?,?,99,0)",
                ('user-custom-gate', json.dumps(user_preset)),
            )

        preserved = {p['id']: p for p in teams.load_catalog(self.data)['presets']}
        self.assertEqual(preserved['daily-dev']['final_gate']['effort'], 'xhigh')
        self.assertEqual(preserved['tiered-dev']['final_gate']['effort'], 'xhigh')
        self.assertEqual(preserved['user-custom-gate']['final_gate']['effort'], 'xhigh')

        # Also verify disabled built-in with xhigh is NOT migrated
        disabled_builtin = json.loads(json.dumps(catalog['daily-dev']))
        disabled_builtin['final_gate'].update(host='auto', model='', enabled=False, effort='xhigh')
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_final_gate_medium_v1'")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", (json.dumps(disabled_builtin),))

        kept_disabled = {p['id']: p for p in teams.load_catalog(self.data)['presets']}
        self.assertEqual(kept_disabled['daily-dev']['final_gate']['effort'], 'xhigh')

    def test_daily_dev_reviewer_gate_migration_preserves_custom_roles_and_presets(self):
        def reviewer(preset):
            return next(role for role in preset['roles'] if role['id'] == 'reviewer')

        teams.reset_seed_catalog(self.data)
        daily = teams.validate_team_config(teams.daily_dev_preset())
        self.assertIs(reviewer(daily)['review_gate'], True)
        custom = dict(json.loads(json.dumps(daily)), id='custom-team')
        reviewer(custom)['review_gate'] = False
        marker = 'seed_daily_dev_reviewer_gate_v1'
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT value FROM team_meta WHERE key=?', (marker,)).fetchone(), ('1',))
            with db:
                db.execute('INSERT INTO team_presets VALUES(?,?,?,?)', ('custom-team', json.dumps(custom), 99, 1))
            for permission, was_enabled, should_enable in (
                ('read_only', False, True), ('write', False, False), ('read_only', True, True),
            ):
                with self.subTest(permission=permission, was_enabled=was_enabled):
                    saved = json.loads(json.dumps(daily))
                    reviewer(saved).update(permission_mode=permission, review_gate=was_enabled, prompt='用户自定义审查提示词')
                    with db:
                        db.execute('DELETE FROM team_meta WHERE key=?', (marker,))
                        db.execute("INSERT OR REPLACE INTO team_presets VALUES('daily-dev', ?, -1, 1)",
                                   (json.dumps(saved),))
                    migrated = {preset['id']: preset for preset in teams.load_catalog(self.data)['presets']}
                    reviewer(saved)['review_gate'] = should_enable
                    self.assertEqual(migrated['daily-dev'], saved)
                    self.assertEqual(migrated['custom-team'], custom)
                    self.assertEqual(db.execute('SELECT value FROM team_meta WHERE key=?', (marker,)).fetchone(), ('1',))

                    row_query = "SELECT spec_json, updated_at FROM team_presets WHERE preset_id='daily-dev'"
                    migrated_row = db.execute(row_query).fetchone()
                    self.assertEqual(migrated_row[1] > 1, was_enabled != should_enable)
                    with db:
                        db.execute('DELETE FROM team_meta WHERE key=?', (marker,))
                    teams.ensure_seeded(self.data)
                    self.assertEqual(db.execute(row_query).fetchone(), migrated_row)

    def test_convergence_stall_migration_preserves_custom_presets_and_limits(self):
        restored = teams.reset_seed_catalog(self.data)
        self.assertEqual([p['id'] for p in restored['presets']], ['tiered-dev', 'tiered-dev-claude', 'tiered-dev-company'])
        self.assertEqual(len(restored['roles']), 9)
        self.assertEqual(restored['presets'][0]['max_role_cycles'], 3)
        daily = teams.validate_team_config(teams.daily_dev_preset())
        self.assertEqual(daily['max_role_cycles'], 3)
        catalog = {'daily-dev': daily, 'tiered-dev': teams.validate_team_config(teams.tiered_dev_preset())}
        factory_ids = tuple(catalog)
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            marker = db.execute(
                "SELECT value FROM team_meta WHERE key='seed_convergence_stall_v1'"
            ).fetchone()
            self.assertEqual(marker, ('1',))
            db.execute("DELETE FROM team_meta WHERE key='seed_convergence_stall_v1'")
            for order, (preset_id, preset) in enumerate(catalog.items(), start=-1):
                old = dict(preset, max_role_cycles=6, description='保留已定制的描述')
                db.execute('INSERT OR REPLACE INTO team_presets VALUES(?,?,?,1)',
                           (preset_id, json.dumps(old), order))
            custom = dict(catalog['daily-dev'], id='custom-team', name='自建编队', max_role_cycles=6)
            db.execute(
                'INSERT INTO team_presets(preset_id, spec_json, sort_order, updated_at) VALUES(?,?,99,0)',
                ('custom-team', json.dumps(custom)),
            )
        migrated = {p['id']: p for p in teams.load_catalog(self.data)['presets']}
        for preset_id in factory_ids:
            self.assertEqual(migrated[preset_id], dict(catalog[preset_id], description='保留已定制的描述'))
        self.assertEqual(migrated['custom-team'], custom)

        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_convergence_stall_v1'")
            for preset_id, limit in zip(factory_ids, (0, 8)):
                preset = dict(migrated[preset_id], max_role_cycles=limit)
                db.execute('UPDATE team_presets SET spec_json=? WHERE preset_id=?', (json.dumps(preset), preset_id))
        preserved = {p['id']: p for p in teams.load_catalog(self.data)['presets']}
        self.assertEqual([preserved[preset_id]['max_role_cycles'] for preset_id in factory_ids], [0, 8])
        self.assertEqual(preserved['custom-team'], custom)

    def test_tiered_entry_archive_migration_only_updates_old_entry_or_delegating_role(self):
        marker = 'seed_tiered_dev_entry_archive_v1'
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db:
            teams.reset_seed_catalog(self.data)
            self.assertEqual(db.execute('SELECT value FROM team_meta WHERE key=?', (marker,)).fetchone(), ('1',))
            for entry_role, can_delegate in (('2-2', False), ('3-1', True), ('3-1', False)):
                with self.subTest(entry_role=entry_role, can_delegate=can_delegate):
                    old = teams.validate_team_config(teams._tiered_dev_v1_preset())
                    old['entry_role'] = entry_role
                    triage = next(role for role in old['roles'] if role['id'] == '2-2')
                    triage.update(prompt='保留自定义提示词', model='gemini-4-neon-xhigh', can_delegate=can_delegate)
                    qa = next(role for role in old['roles'] if role['id'] == 'qa')
                    qa['archive_mode'] = 'read_only'
                    custom = dict(old, id='custom-tiered', name='自建编队')
                    custom_json = json.dumps(custom, ensure_ascii=False)
                    with db:
                        db.execute('DELETE FROM team_meta WHERE key=?', (marker,))
                        db.execute("UPDATE team_presets SET spec_json=?, updated_at=0 WHERE preset_id='tiered-dev'",
                                   (json.dumps(old, ensure_ascii=False),))
                        db.execute('INSERT OR REPLACE INTO team_presets VALUES(?,?,99,0)', ('custom-tiered', custom_json))

                    teams.ensure_seeded(self.data)
                    row_query = "SELECT spec_json, updated_at FROM team_presets WHERE preset_id='tiered-dev'"
                    migrated_row = db.execute(row_query).fetchone()
                    if entry_role == '2-2' or can_delegate:
                        triage['archive_mode'] = 'auto'
                        self.assertGreater(migrated_row[1], 0)
                    else:
                        self.assertEqual(migrated_row[1], 0)
                    self.assertEqual(json.loads(migrated_row[0]), old)
                    self.assertEqual(db.execute(
                        "SELECT spec_json, updated_at FROM team_presets WHERE preset_id='custom-tiered'"
                    ).fetchone(), (custom_json, 0))
                    self.assertEqual(db.execute('SELECT value FROM team_meta WHERE key=?', (marker,)).fetchone(), ('1',))
                    with db:
                        db.execute('DELETE FROM team_meta WHERE key=?', (marker,))
                    teams.ensure_seeded(self.data)
                    self.assertEqual(db.execute(row_query).fetchone(), migrated_row)

    def test_tiered_dev_v6_wave_flattening_and_breakeven_prompts(self):
        teams.reset_seed_catalog(self.data)
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db:
            marker = db.execute("SELECT value FROM team_meta WHERE key='seed_tiered_dev_v6'").fetchone()
        self.assertEqual(marker, ('1',))

        cfg = teams.tiered_dev_preset()
        by_id = {r['id']: r for r in cfg['roles']}
        sid = 'p-tiered-v6-001'
        teams.enable_team_session(sid, cfg, data_dir=self.data)

        p_first, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['2-2'], '查看当前端口配置', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertIn('已知事实/1–2 条只读轻查直接答零派单', p_first)
        self.assertIn('长日志/外部会话/跨仓查证派 @1-2（mode="research" 只读或 mode="ops" 取证，可并发）', p_first)

        p_arch, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['3-1'], '接管多模块重构', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertIn('均衡并发拆派 @2-1 编码分片', p_arch)
        self.assertIn('测试适配/UI微调/单模块小改与常规 ops 交 @1-2', p_arch)

        # Custom entry/coordinator mentions resolve dynamically inside 架构总控协议.
        custom_cfg = {
            'id': 'custom-ladder',
            'name': '自定义梯队',
            'mode': 'dynamic',
            'coordinator_role': 'lead-arch',
            'entry_role': 'triage-lead',
            'roles': [
                dict(by_id['3-1'], id='lead-arch', mention='lead-arch'),
                dict(by_id['2-2'], id='triage-lead', mention='triage-lead'),
                dict(by_id['2-1'], id='senior-dev', mention='senior-dev'),
                dict(by_id['1-2'], id='support-dev', mention='scout'),
            ],
        }
        p_custom, _ = teams.build_worker_prompt_with_delta(
            sid, custom_cfg, custom_cfg['roles'][0], '统筹重构', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertIn('收到 @triage-lead 升级交棒或点名后', p_custom)
        self.assertIn('@senior-dev 编码分片', p_custom)
        self.assertIn('@scout mode="research" 分片调研', p_custom)
        self.assertIn('@triage-lead 仅做局部只读调研', p_custom)
        p_custom_first, _ = teams.build_worker_prompt_with_delta(
            sid, custom_cfg, custom_cfg['roles'][1], '处理首接请求',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertIn('方案与大改必升 @lead-arch', p_custom_first)
        self.assertIn('<tower-delegate to="lead-arch" escalate="true">', p_custom_first)
        self.assertIn('查证派 @scout', p_custom_first)
        self.assertIn('派 @senior-dev 单路编码', p_custom_first)

    def test_v8_upfront_evidence_and_compact_review_prompts(self):
        tiered = teams.tiered_dev_preset()
        tiered_by_id = {r['id']: r for r in tiered['roles']}
        daily = teams.daily_dev_preset()
        daily_by_id = {r['id']: r for r in daily['roles']}
        sid = 'p-v8-rework-review-001'
        teams.enable_team_session(sid, tiered, data_dir=self.data)

        # 1) Both coordinator variants require upfront evidence and targeted verification.
        for cfg_obj, coord_role in ((daily, daily_by_id['lead']), (tiered, tiered_by_id['3-1'])):
            p_coord, _ = teams.build_worker_prompt_with_delta(
                sid, cfg_obj, coord_role, '实现并部署', allow_delegation=True, is_coordinator=True, data_dir=self.data,
            )
            self.assertIn('前置验收命令', p_coord)
            self.assertIn('targeted', p_coord)

        p_arch, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, tiered_by_id['3-1'], '统筹返修', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        for rule in ('任务与验收命令', 'targeted(默认)/full(全量)/none(纯文档)'):
            self.assertEqual(p_arch.count(rule), 1)

        # 2) Compact git diff / scoped review discipline & PASS/REVISE verdict budget
        p_triage_rev, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, tiered_by_id['2-2'], '独立审查', action_mode='review', data_dir=self.data,
        )
        self.assertIn('git diff / 工单 scope 改动文件与直接关联测试', p_triage_rev)
        self.assertIn('PASS 仅用 3–5 行确认', p_triage_rev)
        self.assertIn('REVISE 仅按严重程度列真实阻塞缺陷', p_triage_rev)

        p_daily_rev, _ = teams.build_worker_prompt_with_delta(
            sid, daily, daily_by_id['reviewer'], '审查改动', data_dir=self.data,
        )
        self.assertIn('严格锚定 git diff 改动块与直接关联用例', p_daily_rev)
        self.assertIn('PASS 仅用 3–5 行确认核查范围与通过结论', p_daily_rev)
        self.assertIn('REVISE 仅列真实阻塞缺陷', p_daily_rev)

    def test_worker_prompt_injects_turn_spec_review_diff_context_and_warm_reuse(self):
        tiered = teams.tiered_dev_preset()
        by_id = {r['id']: r for r in tiered['roles']}
        sid = 'p-pillar1-spec-001'
        teams.enable_team_session(sid, tiered, data_dir=self.data)

        # 1) Non-coordinator receives turn_spec right after user_goal; coordinator does not
        p_coder, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, by_id['2-1'], '实现切片 A',
            user_goal='完成架构重构',
            turn_spec='  文件边界：tatai/core/teams.py\n红线：幂等迁移  ',
            is_coordinator=False,
            data_dir=self.data,
        )
        self.assertIn('本轮架构施工契约（编码须严格遵循，审查须逐条对照核验）：\n文件边界：tatai/core/teams.py\n红线：幂等迁移', p_coder)
        self.assertLess(p_coder.index('本轮用户原始总目标（最高优先级）'), p_coder.index('本轮架构施工契约'))
        self.assertLess(p_coder.index('本轮架构施工契约'), p_coder.index('你的默认角色职责'))

        p_coord, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, by_id['3-1'], '统筹',
            user_goal='完成架构重构',
            turn_spec='不应注入给总控',
            review_diff_context='不应注入给非审查总控',
            review_warm_reuse=False,
            allow_delegation=True,
            is_coordinator=True,
            data_dir=self.data,
        )
        self.assertNotIn('本轮架构施工契约', p_coord)
        self.assertNotIn('本单精准代码差异包', p_coord)
        self.assertNotIn('同轮热复审纪律', p_coord)

        # 2) Review worker receives review_warm_reuse + review_diff_context right after review discipline
        p_rev, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, by_id['2-2'], '复审返修',
            action_mode='review',
            turn_spec='契约内容',
            review_diff_context='diff --git a/tatai/core/teams.py b/tatai/core/teams.py\n+SPEC_TAG_RE',
            review_warm_reuse=True,
            is_coordinator=False,
            data_dir=self.data,
        )
        self.assertIn('审查聚焦与去重纪律', p_rev)
        self.assertIn('同轮热复审纪律：当前沿用上轮审查热会话', p_rev)
        self.assertIn('本单精准代码差异包（系统已按归因变更自动提取，请直接从此切入审查，无需满仓盲读）：', p_rev)
        self.assertIn('+SPEC_TAG_RE', p_rev)
        self.assertLess(p_rev.index('审查聚焦与去重纪律'), p_rev.index('同轮热复审纪律'))
        self.assertLess(p_rev.index('同轮热复审纪律'), p_rev.index('本单精准代码差异包'))

        # 3) Coordinator with review_gate=True also receives review_diff_context when provided
        gate_coord = dict(by_id['2-2'], review_gate=True)
        p_gate, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, gate_coord, '终验把关',
            review_diff_context='diff --git a/x.py b/x.py',
            is_coordinator=True,
            data_dir=self.data,
        )
        self.assertIn('本单精准代码差异包', p_gate)

    def test_architect_and_coordinator_prompts_cover_spec_downshift_and_milestones(self):
        tiered = teams.tiered_dev_preset()
        by_id = {r['id']: r for r in tiered['roles']}
        sid = 'p-pillars-124-001'
        teams.enable_team_session(sid, tiered, data_dir=self.data)

        p_arch, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, by_id['3-1'], '统筹多阶段交付',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        arch_proto = p_arch.split('架构总控协议：', 1)[1].split('\n\n', 1)[0]
        for rule in (
            '<tower-spec>（边界/接口/红线/必测命令）',
            '测试适配/UI微调/单模块小改与常规 ops 交 @1-2（mode="code"/"ops"，medium）',
            '禁将常规 ops 派 @2-1',
            '先验 Milestone 1 再开下阶段',
        ):
            self.assertIn(rule, arch_proto)

        self.assertEqual(p_arch.count('多文件编码先写 <tower-spec>'), 1)

    def test_status_query_detection_and_research_vs_ops_boundary_prompt(self):
        positive_queries = (
            '当前工程是否已经部署生效到本地了',
            '部署了吗',
            '线上有没有发布成功',
            '当前llm_wiki 2.5版本是否已经生效了',
            '是否已经把这个问题修复了',
        )
        action_requests = (
            '请检查是否部署生效，如果没生效请立刻部署',
            '检查是否部署生效，把当前仓库部署到线上',
            '如果没部署就帮我部署',
            '把当前仓库和远程关联起来并推送代码',
            '修复这个 bug 并部署上线',
            '修复这个 bug 并确认是否已经部署生效',
        )
        for prompt in positive_queries:
            with self.subTest(positive=prompt):
                self.assertTrue(teams.is_acceptance_query(prompt), prompt)
                self.assertEqual(teams.extract_user_acceptance_items(prompt), [], prompt)
        for prompt in action_requests:
            with self.subTest(action=prompt):
                self.assertFalse(teams.is_acceptance_query(prompt), prompt)

        tiered = teams.tiered_dev_preset()
        by_id = {r['id']: r for r in tiered['roles']}
        sid = 'p-mode-boundary-001'
        teams.enable_team_session(sid, tiered, data_dir=self.data)
        p_arch, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, by_id['3-1'], '核查线上接口状态', allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        self.assertIn(
            'mode="research" 仅静态只读（待证问题/停止条件/锚点），脚本/探接口/复现派 mode="ops"（禁改码）',
            p_arch,
        )

    def test_wave2_flat_first_balanced_slicing_and_anti_blind_rerun_prompts(self):
        tiered = teams.tiered_dev_preset()
        by_id = {r['id']: r for r in tiered['roles']}
        daily = teams.daily_dev_preset()
        daily_by_id = {r['id']: r for r in daily['roles']}
        sid = 'p-wave2-slice-a-001'
        teams.enable_team_session(sid, tiered, data_dir=self.data)

        p_first, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, by_id['2-2'], '修复跨两个模块的双根因 Bug',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        p_arch, _ = teams.build_worker_prompt_with_delta(
            sid, tiered, by_id['3-1'], '重构跨系统协议',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )
        p_lead, _ = teams.build_worker_prompt_with_delta(
            sid, daily, daily_by_id['lead'], '并行修复多文件缺陷',
            allow_delegation=True, is_coordinator=True, data_dir=self.data,
        )

        self.assertIn('快通道闭环', p_first)
        self.assertIn('方案与大改必升 @3-1', p_first)
        self.assertIn('跨模块或需 ≥2 路并行编码', p_first)
        self.assertNotIn('B 档不升级', p_first)
        self.assertNotIn('四象限', p_first)

        # All coordinators enforce Option B + async review, pure-test re-review skip, and anti-blind-rerun (once without bloat)
        pure_test_rule = '显式过审后，仅微调纯测试/文档且全绿即收口'
        no_blind_rerun_rule = '已定位缺陷/竞态一次修复，禁零改动重跑只读测试。'
        for prompt in (p_first, p_arch):
            self.assertEqual(prompt.count(pure_test_rule), 1)
            self.assertEqual(prompt.count(no_blind_rerun_rule), 1)
            self.assertIn('单片禁塞 >2–3 大核源码', prompt)
            self.assertIn('默认 medium', prompt)
        for prompt in (p_first, p_arch, p_lead):
            self.assertIn(no_blind_rerun_rule, prompt)
            self.assertIn('后台异构 diff 审查', prompt)
        self.assertIn('后续仅微调纯测试/文档且全绿直接收口', p_lead)


if __name__ == '__main__':
    unittest.main()
