"""Focused regressions for the role ladder and its delegation protocol."""
from difflib import SequenceMatcher
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import team_orchestrator as orchestrator, team_policy, teams


class FrontlineEscalationPolicyTests(unittest.TestCase):
    def test_frontline_escalation_precedence_and_small_fix_boundary(self):
        scoped = {'role_id': '2-1', 'action_mode': 'code', 'scope_paths': ['src/auth.py', 'src/a.py']}
        unscoped = dict(scoped, scope_paths=[])
        ops = dict(scoped, action_mode='ops')
        documentation = dict(scoped, scope_paths=['README', 'docs/guide.md', 'theme.css', 'tests/test_auth.py'])
        assets = dict(scoped, scope_paths=['assets/icon.svg', 'i18n/en.json'])
        prior = ['src/b.py', 'src/c.py']
        cases = (
            ('spec', dict(has_spec=True, design_confirm_requested=True, mutating_delegations=[scoped]),
             'frontline_spec_authored'),
            ('design', dict(design_confirm_requested=True, mutating_delegations=[ops]), 'frontline_design_confirm'),
            ('no mutating delegation', dict(prior_written_files=prior, gate_rejects=1), ''),
            ('ops only', dict(mutating_delegations=[ops, ops], prior_written_files=prior, gate_rejects=1), ''),
            ('low-risk exemption', dict(mutating_delegations=[documentation, assets, ops],
                                        prior_written_files=['README', 'tests/test_b.py'], gate_rejects=1), ''),
            ('empty scope cannot claim exemption', dict(mutating_delegations=[documentation, unscoped]),
             'frontline_multi_slice_code'),
            ('prior code disqualifies exemption', dict(mutating_delegations=[documentation],
                                                       prior_written_files=prior, gate_rejects=1),
             'frontline_post_gate_reject_rework'),
            ('gate precedes slicing', dict(mutating_delegations=[scoped, unscoped], gate_rejects=1),
             'frontline_post_gate_reject_rework'),
            ('slicing precedes scope and risk', dict(mutating_delegations=[scoped, unscoped],
                                                    prior_written_files=prior), 'frontline_multi_slice_code'),
            ('scope precedes risk', dict(mutating_delegations=[scoped, ops], prior_written_files=prior),
             'frontline_scope_exceeds_small_fix'),
            ('exactly three deduplicated files', dict(mutating_delegations=[dict(
                scoped, scope_paths=['./src/b.py', 'src/a.py', 'theme.css', 'tests/test_a.py'],
            ), ops], prior_written_files=prior), ''),
        )
        self.assertEqual(team_policy.FRONTLINE_SMALL_FIX_MAX_FILES, 3)
        for label, signals, expected in cases:
            with self.subTest(label=label):
                escalate, code, reason = team_policy.should_auto_escalate_frontline_step(**signals)
                self.assertEqual((escalate, code, bool(reason)), (bool(expected), expected, bool(expected)))

    def test_frontline_senior_risk_checks_declared_and_already_written_paths(self):
        expected = 'frontline_senior_high_risk_code'
        for role_id, level, scope, prior, reason in (
            ('2-1#batch:1', '', ['tatai/core/team_orchestrator.py'], [], expected),
            ('coder', '', [], ['src/authn.py'], expected),
            ('custom', '2-1', ['src/main.py'], ['src/StateMachine.kt'], expected),
            ('1-2', '1-2', ['tatai/core/team_orchestrator.py'], [], 'frontline_high_risk_code'),
            ('2-1', '2-1', ['src/author.py'], [], ''),
        ):
            with self.subTest(role_id=role_id, scope=scope, prior=prior):
                escalate, code, detail = team_policy.should_auto_escalate_frontline_step(
                    mutating_delegations=[{
                        'role_id': role_id, 'role_level': level, 'action_mode': 'code', 'scope_paths': scope,
                    }],
                    prior_written_files=prior,
                )
                self.assertEqual((escalate, code, bool(detail)), (bool(reason), reason, bool(reason)))

    def test_production_subsystems_ignore_assets_and_root_files(self):
        self.assertEqual(team_policy.extract_code_subsystems([
            './frontend/view.ts', 'internal/handler.py', 'packages/client/src/main.ts',
            'packages/server/src/main.ts', 'apps/mobile/main.kt', 'services/api/main.go',
            'modules/core/main.rs', 'crates/tool/main.rs', 'root.py', 'README.md',
            'tests/test_auth.py', 'frontend/style.css', 'frontend/view.test.ts',
        ]), {'frontend', 'internal', 'packages/client', 'packages/server', 'apps/mobile',
             'services/api', 'modules/core', 'crates/tool'})
        self.assertEqual(team_policy.extract_code_subsystems(['a.py', 'b.py', 'docs/a.md']), set())
        self.assertEqual(team_policy.extract_code_subsystems(['SRC/a.py', 'src/deep/b.py']), {'src'})

    def test_direct_write_objective_guard_and_precedence(self):
        cases = (
            (dict(direct_written_files=['src/a.py', 'src/b.py', 'src/c.py']), ''),
            (dict(direct_written_files=['a.py', 'b.py', 'c.py', 'd.py']), 'frontline_scope_exceeds_small_fix'),
            (dict(direct_written_files=['frontend/view.ts', 'internal/handler.py']), 'frontline_cross_subsystem_code'),
            (dict(direct_written_files=['packages/a/main.ts', 'packages/b/main.ts']), 'frontline_cross_subsystem_code'),
            (dict(prior_written_files=['frontend/view.ts'], direct_written_files=['internal/handler.py']),
             'frontline_cross_subsystem_code'),
            (dict(direct_written_files=['src/auth.py']), 'frontline_high_risk_code'),
            (dict(direct_written_files=['tatai/core/team_orchestrator.py']), 'frontline_high_risk_code'),
            (dict(direct_written_files=['docs/a.md', 'tests/test_auth.py'], gate_rejects=1), ''),
            (dict(prior_written_files=['src/auth.py'], direct_written_files=['docs/a.md'], gate_rejects=1), ''),
            (dict(direct_written_files=['src/a.py'], gate_rejects=1), 'frontline_post_gate_reject_rework'),
            (dict(direct_written_files=['src/auth.py'], mutating_delegations=[dict(
                role_id='2-1', action_mode='code', scope_paths=['src/a.py'])]), 'frontline_high_risk_code'),
        )
        for signals, reason in cases:
            with self.subTest(signals=signals):
                result = team_policy.should_auto_escalate_frontline_step(**signals)
                self.assertEqual(result[:2], (bool(reason), reason))


class TeamLevelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name) / 'data'
        self.data.mkdir()
        data_dir_patch = patch.object(paths, 'DATA_DIR', self.data)
        data_dir_patch.start()
        self.addCleanup(data_dir_patch.stop)
        self.addCleanup(teams._invalidate_cache)
        self.cfg = next(p for p in teams.load_default_team_catalog()['presets'] if p['id'] == 'tiered-dev')
        self.roles = {role['id']: role for role in self.cfg['roles']}
        self.sid = '45a1bc34-2571-4428-b99a-5cc553bf2472'

    def test_role_level_normalization_and_session_projection(self):
        for value, expected in ((' L1-2 ', '1-2'), ('l2-1', '2-1'), ('2-2', '2-2'), ('3-1', '3-1'),
                                ('3-1-2', ''), ('LL1-2', ''), ('', ''), (None, ''), (12, '')):
            with self.subTest(value=value):
                self.assertEqual(teams.validate_role_spec({'id': 'custom', 'level': value})['level'], expected)
        teams.enable_team_session(self.sid, self.cfg)
        roles = teams.public_session_info(self.sid)['roles']
        self.assertEqual({role['id']: role['level'] for role in roles},
                         {'3-1': '3-1', '2-2': '2-2', '2-1': '2-1', '1-2': '1-2', 'operator': '1-2', 'qa': '1-2'})

    def test_default_route_keeps_proposal_owner_when_no_sticky_role(self):
        proposal = {'last_turn_was_proposal': True, 'last_design_coordinator_role_id': '3-1'}
        self.assertEqual(teams.resolve_default_role_id(self.cfg, proposal), '3-1')
        self.assertEqual(teams.resolve_default_role_id(self.cfg, dict(proposal, sticky_role_id='2-1')), '2-1')
        self.assertEqual(teams.resolve_default_role_id(self.cfg, dict(proposal, sticky_role_id='unknown')), '3-1')
        self.assertEqual(teams.resolve_default_role_id(self.cfg, dict(proposal, last_turn_was_proposal=False)), '2-2')
        self.assertEqual(teams.resolve_default_role_id(self.cfg, dict(proposal, last_design_coordinator_role_id='x')), '2-2')
        self.assertEqual(teams.resolve_default_role_id(self.cfg), '2-2')
        self.assertTrue(teams.is_independent_single_agent_entry(self.cfg, '2-2'))
        pipeline = dict(self.cfg, mode='pipeline')
        self.assertEqual(teams.resolve_default_role_id(pipeline, dict(proposal, sticky_role_id='2-1')), '2-2')
        rollback = dict(self.cfg, single_agent_default_entry=False)
        self.assertEqual(teams.resolve_default_role_id(rollback), '2-2')
        self.assertFalse(teams.is_independent_single_agent_entry(rollback, '2-2'))
        self.roles['3-1']['enabled'] = False
        self.assertEqual(teams.resolve_default_role_id(self.cfg, proposal), '2-2')

    def _replace_tiered_baseline(self, **fields):
        catalog = teams.load_catalog()
        preset = next(p for p in catalog['presets'] if p['id'] == 'tiered-dev')
        preset.update(fields)
        teams.save_catalog({'presets': catalog['presets']})
        return teams.validate_team_config(preset)

    def _stored_config(self):
        conn = teams._open_db()
        try:
            row = conn.execute('SELECT config_json FROM team_sessions WHERE root_session_id=?', (self.sid,)).fetchone()
            return json.loads(row['config_json'])
        finally:
            conn.close()

    def _store_legacy_config(self, config):
        teams.enable_team_session(self.sid, config)
        self._store_session_snapshot(config)

    def _store_session_snapshot(self, config):
        conn = teams._open_db(write=True)
        try:
            with conn:
                conn.execute('UPDATE team_sessions SET config_json=? WHERE root_session_id=?',
                             (json.dumps(config), self.sid))
        finally:
            conn.close()

    def _store_preset_before_migration(self, config, markers):
        conn = teams._open_db(write=True)
        try:
            with conn:
                conn.execute('UPDATE team_presets SET spec_json=? WHERE preset_id=?',
                             (json.dumps(config), config['id']))
                conn.executemany('DELETE FROM team_meta WHERE key=?', [(marker,) for marker in markers])
        finally:
            conn.close()

    def test_default_session_inherits_baseline_and_falls_back_to_snapshot_after_removal(self):
        old_baseline = self._replace_tiered_baseline(
            final_gate=dict(self.cfg['final_gate'], effort='xhigh'),
            roles=[dict(r, prompt='初版提示词') if r['id'] == '2-2' else r for r in self.cfg['roles']],
        )
        teams.enable_team_session(self.sid, dict(old_baseline, _session_overrides={'max_hops': 1}))
        self.assertEqual(self._stored_config(), dict(old_baseline, _session_overrides={}))

        teams.save_catalog({'presets': [self.cfg]})
        self.assertEqual(teams.get_team_session(self.sid)['config'], self.cfg)
        projected = teams.public_session_info(self.sid)
        self.assertEqual(projected['final_gate']['effort'], 'low')
        self.assertEqual(next(r['prompt'] for r in projected['roles'] if r['id'] == '2-2'), self.roles['2-2']['prompt'])
        self.assertNotIn('_session_overrides', projected)
        self.assertEqual(self._stored_config()['final_gate']['effort'], 'xhigh')

        teams.save_catalog({'presets': []})
        self.assertEqual(teams.get_team_session(self.sid)['config'], old_baseline)

    def test_session_update_keeps_only_differences_against_baseline(self):
        teams.enable_team_session(self.sid, self.cfg)
        submitted = teams.public_session_info(self.sid)
        submitted.update(entry_role='operator', max_hops=27, final_gate=dict(submitted['final_gate'], effort='xhigh'))
        roles = {r['id']: r for r in submitted['roles']}
        roles['2-2'].update(mention='triage', enabled=False)
        roles.pop('qa')
        roles['custom'] = dict(roles['1-2'], id='custom', mention='custom')
        submitted['roles'] = list(roles.values())
        teams.update_team_session_config(self.sid, submitted)
        stored = self._stored_config()
        self.assertEqual(stored['_session_overrides'], {
            'entry_role': 'operator', 'max_hops': 27, 'final_gate': {'effort': 'xhigh'},
            'roles': {'2-2': {'mention': 'triage', 'enabled': False}, 'qa': None,
                      'custom': teams.validate_role_spec(roles['custom'])},
        })
        self.assertEqual(stored['description'], self.cfg['description'])

        self._replace_tiered_baseline(
            description='新模板描述', max_revisions=4, max_role_cycles=5,
            final_gate=dict(self.cfg['final_gate'], effort='high', max_rejections=1),
            roles=[dict(r, prompt='新版首接提示词') if r['id'] == '2-2' else r for r in self.cfg['roles']]
            + [dict(self.roles['qa'], id='extra', mention='extra')],
        )
        config = teams.get_team_session(self.sid)['config']
        self.assertEqual((config['description'], config['entry_role'], config['max_hops'],
                          config['max_revisions'], config['max_role_cycles']), ('新模板描述', 'operator', 27, 4, 5))
        self.assertEqual((config['final_gate']['effort'], config['final_gate']['max_rejections']), ('xhigh', 1))
        by_id = {r['id']: r for r in config['roles']}
        self.assertEqual((by_id['2-2']['mention'], by_id['2-2']['enabled'], by_id['2-2']['prompt']),
                         ('triage', False, '新版首接提示词'))
        self.assertNotIn('qa', by_id)
        self.assertIn('custom', by_id)
        self.assertIn('extra', by_id)

    def test_legacy_tiered_session_adopts_historical_defaults_field_by_field(self):
        for customized in (False, True):
            with self.subTest(customized=customized):
                legacy = teams.validate_team_config(teams._tiered_dev_v1_preset())
                legacy.pop('research_route')
                legacy['entry_role'] = '2-2'
                legacy['roles'][1] = dict(self.roles['2-2'], prompt=teams._TIERED_DEV_V3_FACTORY_TRIAGE_PROMPT_NORMALIZED)
                if customized:
                    legacy['max_hops'] = 26
                    legacy['roles'][1]['prompt'] += ' 保留我的首接规则'
                    legacy['final_gate']['model'] = 'custom-model'
                    legacy['roles'].remove(next(r for r in legacy['roles'] if r['id'] == 'qa'))
                self._store_legacy_config(legacy)

                config = teams.get_team_session(self.sid)['config']
                expected = teams.validate_team_config(self.cfg)
                if customized:
                    expected['max_hops'] = 26
                    expected['roles'][1]['prompt'] = legacy['roles'][1]['prompt']
                    expected['final_gate'] = legacy['final_gate']
                    expected['roles'] = [r for r in expected['roles'] if r['id'] != 'qa']
                self.assertEqual(config, expected)
                self.assertNotIn('_session_overrides', self._stored_config())

    def test_legacy_daily_session_recognizes_factory_ops_and_preserves_custom_ops(self):
        catalog = teams.load_catalog()
        teams.save_catalog({'presets': [teams.daily_dev_preset(), *catalog['presets']]})
        for customized in (False, True):
            with self.subTest(customized=customized):
                legacy = teams.validate_team_config(teams.daily_dev_preset())
                ops = next(r for r in legacy['roles'] if r['id'] == 'ops')
                ops.update(effort='high', prompt=teams._DAILY_DEV_V5_FACTORY_OPS_PROMPT)
                if customized:
                    ops['prompt'] += ' 自定义回测规范'
                self._store_legacy_config(legacy)
                current = next(r for r in teams.get_team_session(self.sid)['config']['roles'] if r['id'] == 'ops')
                expected = ops if customized else teams.validate_role_spec(
                    next(r for r in teams.daily_dev_preset()['roles'] if r['id'] == 'ops')
                )
                self.assertEqual(current, expected)

    def test_legacy_daily_session_inherits_read_only_reviewer_gate(self):
        catalog = teams.load_catalog()
        teams.save_catalog({'presets': [teams.daily_dev_preset(), *catalog['presets']]})
        legacy = teams.validate_team_config(teams.daily_dev_preset())
        reviewer = next(r for r in legacy['roles'] if r['id'] == 'reviewer')
        reviewer.update(review_gate=False, prompt='我的只读审查规范')
        self._store_legacy_config(legacy)
        config = teams.get_team_session(self.sid)['config']
        self.assertEqual(next(r for r in config['roles'] if r['id'] == 'reviewer'),
                         dict(reviewer, review_gate=True))

        catalog = teams.load_catalog()
        teams.save_catalog(catalog)
        self.assertEqual(self._stored_config()['_session_overrides'],
                         {'roles': {'reviewer': {'prompt': reviewer['prompt']}}})

    def test_legacy_session_inherits_gate_effort_with_custom_rejection_limit(self):
        legacy_gate = dict(self.cfg['final_gate'], effort='xhigh', max_rejections=3)
        self._store_legacy_config(dict(self.cfg, final_gate=legacy_gate))
        config = teams.get_team_session(self.sid)['config']
        self.assertEqual(config['final_gate'], dict(legacy_gate, effort='low'))

        teams.save_catalog({'presets': [self.cfg]})
        self.assertEqual(self._stored_config()['_session_overrides'], {'final_gate': {'max_rejections': 3}})

    def test_first_session_access_migrates_preset_without_loading_catalog(self):
        legacy = teams.validate_team_config(self.cfg)
        legacy['max_role_cycles'] = 6
        legacy['final_gate']['effort'] = 'xhigh'
        next(r for r in legacy['roles'] if r['id'] == '2-2')['prompt'] = teams._TIERED_DEV_V4_FACTORY_TRIAGE_PROMPT
        legacy = teams.validate_team_config(legacy)
        markers = ('seed_tiered_dev_v5', 'seed_convergence_stall_v1', 'seed_final_gate_medium_v1', 'seed_final_gate_low_v1')
        for access in ('read', 'update'):
            with self.subTest(access=access):
                self._store_legacy_config(legacy)
                self._store_preset_before_migration(legacy, markers)
                with patch.object(teams, 'ensure_seeded', wraps=teams.ensure_seeded) as ensure_seeded:
                    expected = self.cfg
                    if access == 'update':
                        expected = dict(self.cfg, max_hops=27)
                        teams.update_team_session_config(self.sid, expected, data_dir=self.data)
                        self.assertEqual(self._stored_config()['_session_overrides'], {'max_hops': 27})
                    else:
                        self.assertEqual(teams.get_team_session(self.sid, data_dir=self.data)['config'], expected)
                    self.assertEqual(teams.get_team_session(self.sid, data_dir=self.data)['config'], expected)
                    ensure_seeded.assert_called_once_with(self.data)
                conn = teams._open_db()
                try:
                    self.assertTrue(set(markers) <= {row['key'] for row in conn.execute('SELECT key FROM team_meta')})
                finally:
                    conn.close()

    def test_first_session_read_uses_existing_preset_when_migration_is_read_only(self):
        legacy = dict(self.cfg, final_gate=dict(self.cfg['final_gate'], effort='xhigh'))
        self._store_legacy_config(legacy)
        self._store_preset_before_migration(legacy, ('seed_final_gate_medium_v1', 'seed_final_gate_low_v1'))
        open_db = teams._open_db

        def open_read_only(data_dir=None, *, write=False):
            if not write:
                return open_db(data_dir)
            conn = sqlite3.connect(teams._db_file(data_dir).as_uri() + '?mode=ro', uri=True)
            conn.row_factory = sqlite3.Row
            return conn

        with patch.object(teams, '_open_db', side_effect=open_read_only):
            self.assertEqual(teams.get_team_session(self.sid)['config'], legacy)
        with patch.object(teams, 'ensure_seeded', side_effect=PermissionError) as ensure_seeded:
            self.assertEqual(teams.get_team_session(self.sid)['config'], legacy)
            ensure_seeded.assert_called_once_with(None)
        self.assertEqual(teams.get_team_session(self.sid)['config'], self.cfg)

    def test_malformed_session_overrides_fall_back_to_saved_snapshot(self):
        snapshot = dict(self.cfg, description='会话快照', max_hops=27)
        teams.enable_team_session(self.sid, snapshot)
        teams.save_catalog({'presets': [dict(self.cfg, description='新模板描述', max_hops=30)]})
        for overrides in (
            None, [], {'roles': None}, {'roles': {'2-2': []}}, {'final_gate': []}, {'research_route': []},
            {'role_order': '2-2'}, {'role_order': [{}]}, {'roles': {'missing': {'enabled': True}}},
            {'roles': {'2-2': {'mention': None}}},
        ):
            with self.subTest(overrides=overrides):
                self._store_session_snapshot(dict(snapshot, _session_overrides=overrides))
                self.assertEqual(teams.get_team_session(self.sid)['config'], snapshot)

    def test_catalog_edit_preserves_legacy_custom_template_inheritance(self):
        preset = dict(self.cfg, id='my-template', max_hops=25)
        teams.save_catalog({'presets': [preset]})
        self._store_legacy_config(dict(preset, max_revisions=3))
        teams.save_catalog({'presets': [dict(preset, max_hops=30, max_revisions=4)]})
        config = teams.get_team_session(self.sid)['config']
        self.assertEqual((config['max_hops'], config['max_revisions']), (30, 3))
        self.assertEqual(self._stored_config()['_session_overrides'], {'max_revisions': 3})

    def test_session_role_selection_survives_template_removal(self):
        teams.enable_team_session(self.sid, dict(self.cfg, coordinator_role='2-1', entry_role='operator'))
        self._replace_tiered_baseline(
            name='调整后的职级梯队',
            roles=[dict(r, enabled=False) if r['id'] == '2-1' else r for r in self.cfg['roles'] if r['id'] != 'operator'],
        )
        config = teams.get_team_session(self.sid)['config']
        self.assertEqual((config['name'], config['coordinator_role'], config['entry_role']),
                         ('调整后的职级梯队', '2-1', 'operator'))
        self.assertTrue(next(r['enabled'] for r in config['roles'] if r['id'] == '2-1'))

    def test_single_model_keeps_the_coordinator_worker_at_disable_time(self):
        teams.enable_team_session(self.sid, self.cfg)
        teams.bind_worker_session(self.sid, '3-1', 'architect-worker', 'antigravity', 'architect-worker')
        teams.bind_worker_session(self.sid, '2-2', 'triage-worker', 'antigravity', 'triage-worker')
        self._replace_tiered_baseline(coordinator_role='2-2')
        self.assertTrue(teams.disable_team_session(self.sid))
        self._replace_tiered_baseline(coordinator_role='3-1')
        info = teams.get_team_session(self.sid)
        self.assertEqual(info['config']['coordinator_role'], '3-1')
        self.assertEqual(teams.coordinator_worker_sid(info), 'triage-worker')
        self.assertEqual(teams.resolve_single_model_target(self.sid), 'triage-worker')
        teams.enable_team_session(self.sid, info['config'], delta_messages=[{'role': 'assistant', 'text': '补充回执'}])
        receipt = next(e for e in teams.list_ledger_entries(self.sid) if e['text'] == '补充回执')
        self.assertEqual(receipt['role_id'], '2-2')
        self.assertEqual(teams.coordinator_worker_sid(teams.get_team_session(self.sid)), 'architect-worker')

    def test_tiered_preset(self):
        preset = teams.tiered_dev_preset()
        self.assertEqual((preset['id'], preset['name'], preset['mode'], preset['coordinator_role'], preset['entry_role']),
                         ('tiered-dev', '私人gemini 职级梯队', 'dynamic', '3-1', '2-2'))
        self.assertEqual((preset['max_hops'], preset['max_revisions'], preset['max_role_cycles']), (20, 2, 3))
        self.assertEqual(preset['final_gate'], teams.DEFAULT_FINAL_GATE)
        self.assertIsNot(preset['final_gate'], teams.DEFAULT_FINAL_GATE)
        self.assertEqual(preset['research_route'], teams.TIERED_DEV_DEFAULT_RESEARCH_ROUTE)
        self.assertEqual(teams.daily_dev_preset()['research_route'], teams.DEFAULT_RESEARCH_ROUTE)
        expected = {
            '3-1': ('antigravity', 'auto', 'gemini-4-neon-xhigh', 'xhigh', 'write', '#1e3a8a'),
            '2-2': ('antigravity', 'auto', 'gemini-4-neon-high', 'high', 'write', '#7c3aed'),
            '2-1': ('codex', 'cli', 'aiden_gw/gpt-6.1-sol', 'medium', 'write', '#0f766e'),
            '1-2': ('codex', 'cli', 'aiden_gw/gpt-6.1-sol', 'medium', 'write', '#0284c7'),
            'operator': ('codex', 'app', 'gpt-6.1-terra', 'medium', 'standard', '#059669'),
            'qa': ('codex', 'cli', 'aiden_gw/gpt-6.1-sol', 'medium', 'standard', '#16a34a'),
        }
        fields = ('host', 'harness', 'model', 'effort', 'permission_mode', 'color')
        self.assertEqual({key: tuple(role[field] for field in fields) for key, role in self.roles.items()}, expected)
        self.assertEqual([role['id'] for role in self.roles.values() if role['can_delegate']], ['3-1', '2-2'])
        self.assertEqual(self.roles['2-2']['session_policy'], 'auto')
        self.assertFalse(self.roles['2-2']['review_gate'])
        self.assertEqual(self.roles['2-2']['archive_mode'], 'auto')
        self.assertEqual(self.roles['qa']['archive_mode'], 'read_only')
        self.assertTrue(self.roles['qa']['optional'])

    def test_shipped_tiered_qa_delegates_to_its_own_members(self):
        shipped = teams.load_default_team_catalog()
        self.assertEqual(shipped['presets'][0], self.cfg)
        qa_prompt = self.roles['qa']['prompt']
        self.assertIn('常规脚本回测交给 @1-2，复杂部署与深层排障交给 @2-1', qa_prompt)
        self.assertNotIn('@ops', qa_prompt)
        for requirement in ('.ui-audit/', '严禁修改业务源码', '用完云真机必须核验归还'):
            self.assertIn(requirement, qa_prompt)
        daily_qa = next(role for role in teams.daily_dev_preset()['roles'] if role['id'] == 'qa')
        self.assertIn('服务端与开发机全链路脚本回测交给 @ops', daily_qa['prompt'])

    def test_research_route_preserves_session_overrides_during_preset_edits(self):
        route = dict(self.cfg['research_route'], host='codex', harness='cli', model='  custom-model  ')
        expected = dict(route, model='custom-model')
        self.assertEqual(teams.validate_team_config(dict(self.cfg, research_route=route))['research_route'], expected)
        public = teams.enable_team_session(self.sid, dict(self.cfg, research_route=route))
        self.assertEqual(public['research_route'], expected)
        self.assertEqual(self._stored_config()['_session_overrides'], {
            'research_route': {'host': 'codex', 'harness': 'cli', 'model': 'custom-model'},
        })

        baseline = self._replace_tiered_baseline(research_route=dict(self.cfg['research_route'], effort='max'))
        expected['effort'] = 'max'
        self.assertEqual(teams.public_session_info(self.sid)['research_route'], expected)
        draft = dict(baseline, max_hops=24)
        draft.pop('research_route')
        self.assertEqual(teams.update_team_session_config(self.sid, draft)['research_route'], expected)

    def test_normalize_research_route(self):
        for raw in (None, [], {'mode': 'invalid', 'host': [], 'harness': 3, 'model': 99, 'effort': 'ultra'}):
            with self.subTest(raw=raw):
                self.assertEqual(teams.normalize_research_route(raw), teams.DEFAULT_RESEARCH_ROUTE)
        for effort in ('', 'low', 'medium', 'high', 'xhigh', 'max'):
            with self.subTest(effort=effort):
                route = {'mode': 'custom', 'host': 'codex', 'harness': 'cli', 'model': 'x' * 130, 'effort': effort}
                self.assertEqual(teams.normalize_research_route(route), dict(route, model='x' * 120))

    def test_legacy_session_inherits_research_route_only_when_absent(self):
        for explicit_route in (None, dict(teams.DEFAULT_RESEARCH_ROUTE)):
            with self.subTest(explicit_route=explicit_route):
                legacy = dict(self.cfg)
                if explicit_route is None:
                    legacy.pop('research_route')
                else:
                    legacy['research_route'] = explicit_route
                self._store_legacy_config(legacy)
                expected = explicit_route if explicit_route is not None else self.cfg['research_route']
                self.assertEqual(teams.public_session_info(self.sid)['research_route'], expected)

    def test_tiered_migration_preserves_existing_and_custom_presets(self):
        catalog = teams.load_catalog()
        self.assertEqual([preset['id'] for preset in catalog['presets']], ['tiered-dev', 'tiered-dev-claude', 'tiered-dev-company'])
        self.assertEqual(len(catalog['roles']), 9)
        daily = dict(teams.daily_dev_preset(), name='用户自定义日常开发')
        custom = dict(daily, id='custom')
        saved = teams.save_catalog({'presets': [daily, custom]})
        self.assertEqual([preset['id'] for preset in saved['presets']], ['daily-dev', 'custom'])
        for existing_tier in (False, True):
            with self.subTest(existing_tier=existing_tier):
                conn = teams._open_db(write=True)
                try:
                    with conn:
                        conn.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_v1'")
                        if existing_tier:
                            tier = dict(self.cfg, name='用户自定义职级梯队')
                            conn.execute("INSERT OR REPLACE INTO team_presets VALUES('tiered-dev', ?, 2, 1)",
                                         (json.dumps(tier),))
                finally:
                    conn.close()
                teams.ensure_seeded()
                migrated = teams.load_catalog()['presets']
                self.assertEqual(migrated[:2], saved['presets'])
                self.assertEqual(migrated[2]['id'], 'tiered-dev')
                self.assertEqual(migrated[2]['name'], '用户自定义职级梯队' if existing_tier else self.cfg['name'])
        restored = teams.reset_seed_catalog()
        self.assertEqual(restored['presets'], catalog['presets'])
        self.assertEqual(restored['roles'], catalog['roles'])

    def test_entry_role_normalizes_enabled_id_or_mention_and_falls_back(self):
        raw = dict(self.cfg, roles=[
            dict(self.roles['3-1'], mention='architect'),
            dict(self.roles['2-2'], mention='triage'),
            dict(self.roles['qa'], enabled=False),
        ])
        for supplied, mention, role_id in (
            (' @2-2 ', 'triage', '2-2'), ('@triage', 'triage', '2-2'), ('qa', 'architect', '3-1'),
            ('missing', 'architect', '3-1'), (None, 'architect', '3-1'),
        ):
            with self.subTest(supplied=supplied):
                cfg = teams.validate_team_config(dict(raw, entry_role=supplied))
                self.assertEqual(cfg['entry_role'], mention)
                self.assertEqual(teams.entry_role_id(cfg), role_id)
                teams.enable_team_session(self.sid, cfg)
                self.assertEqual(teams.public_session_info(self.sid)['entry_role'], mention)

    def test_tiered_v2_only_migrates_the_unchanged_v1_factory_preset(self):
        teams.load_catalog()
        for customization in ('none', 'entry', 'prompt', 'coordinator', 'other-role', 'research-route',
                              'stage-budget', 'deleted'):
            with self.subTest(customization=customization):
                legacy = teams.validate_team_config(teams._tiered_dev_v1_preset())
                legacy.pop('entry_role')
                legacy.pop('research_route')
                legacy.pop('stage_budget_minutes')
                legacy.pop('stage_budget_uncached_tokens')
                if customization == 'entry':
                    legacy['entry_role'] = '3-1'
                elif customization == 'prompt':
                    legacy['roles'][1]['prompt'] += '用户定制'
                elif customization == 'coordinator':
                    legacy['coordinator_role'] = '2-1'
                elif customization == 'other-role':
                    legacy['roles'][2]['effort'] = 'medium'
                elif customization == 'research-route':
                    legacy['research_route'] = dict(teams.DEFAULT_RESEARCH_ROUTE)
                elif customization == 'stage-budget':
                    legacy.update(stage_budget_minutes=0, stage_budget_uncached_tokens=5_500_000)
                conn = teams._open_db(write=True)
                try:
                    with conn:
                        conn.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_v2'")
                        conn.execute("DELETE FROM team_presets WHERE preset_id='tiered-dev'")
                        if customization != 'deleted':
                            conn.execute('INSERT INTO team_presets VALUES(?,?,?,?)',
                                         ('tiered-dev', json.dumps(legacy), 7, 1))
                finally:
                    conn.close()
                preset = next((p for p in teams.load_catalog()['presets'] if p['id'] == 'tiered-dev'), None)
                if customization == 'none':
                    self.assertEqual(preset, teams.validate_team_config(teams.tiered_dev_preset()))
                    self.assertEqual((preset['stage_budget_minutes'], preset['stage_budget_uncached_tokens']),
                                     (90, 10_000_000))
                elif customization == 'research-route':
                    self.assertEqual(preset, dict(teams.validate_team_config(teams.tiered_dev_preset()), research_route=legacy['research_route']))
                elif customization == 'stage-budget':
                    self.assertEqual(preset, dict(teams.validate_team_config(teams.tiered_dev_preset()), stage_budget_minutes=0,
                                                  stage_budget_uncached_tokens=5_500_000))
                elif customization == 'deleted':
                    self.assertIsNone(preset)
                else:
                    legacy.setdefault('entry_role', legacy['coordinator_role'])
                    legacy.setdefault('research_route', teams.DEFAULT_RESEARCH_ROUTE)
                    legacy.setdefault('stage_budget_minutes', 90)
                    legacy.setdefault('stage_budget_uncached_tokens', 10_000_000)
                    self.assertEqual(preset, legacy)

    def test_tiered_v1_factory_limit_and_entry_migrate_together(self):
        teams.reset_seed_catalog()
        legacy = teams.validate_team_config(teams._tiered_dev_v1_preset())
        legacy.pop('entry_role')
        legacy.pop('research_route')
        legacy['max_role_cycles'] = 6
        legacy['final_gate']['effort'] = 'xhigh'
        operator = next(role for role in legacy['roles'] if role['id'] == 'operator')
        operator['prompt'] = teams._DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT
        markers = ('seed_tiered_dev_v2', 'seed_convergence_stall_v1', 'seed_tiered_dev_entry_archive_v1')
        conn = teams._open_db(write=True)
        try:
            with conn:
                conn.executemany('DELETE FROM team_meta WHERE key=?', [(key,) for key in markers])
                conn.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'",
                             (json.dumps(legacy),))
            preset = next(p for p in teams.load_catalog()['presets'] if p['id'] == 'tiered-dev')
            self.assertEqual((preset['entry_role'], preset['max_role_cycles']), ('2-2', 3))
            self.assertEqual(preset, teams.validate_team_config(teams.tiered_dev_preset()))
            self.assertEqual(next(r for r in preset['roles'] if r['id'] == '2-2')['archive_mode'], 'auto')
            for key in markers:
                self.assertEqual(conn.execute('SELECT value FROM team_meta WHERE key=?', (key,)).fetchone()['value'], '1')
        finally:
            conn.close()

    def test_tiered_v4_migrates_only_the_factory_triage_prompt(self):
        teams.reset_seed_catalog()
        for customized in (False, True):
            with self.subTest(customized=customized):
                legacy = teams.validate_team_config(teams.tiered_dev_preset())
                legacy['name'] = '我的研发梯队'
                triage = next(role for role in legacy['roles'] if role['id'] == '2-2')
                triage['prompt'] = teams._TIERED_DEV_V3_FACTORY_TRIAGE_PROMPT_NORMALIZED.replace('使用 <tower', '使用\n <tower')
                if customized:
                    triage['prompt'] += '\n用户定制提示词'

                conn = teams._open_db(write=True)
                try:
                    self.assertIsNotNone(conn.execute(
                        "SELECT 1 FROM team_meta WHERE key='seed_tiered_dev_v4'"
                    ).fetchone())
                    with conn:
                        conn.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_v4'")
                        conn.execute("UPDATE team_presets SET spec_json=?, updated_at=1 WHERE preset_id='tiered-dev'",
                                     (json.dumps(legacy),))
                    teams.ensure_seeded()
                    first = conn.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
                    teams.ensure_seeded()
                    second = conn.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
                    self.assertEqual(first, second)
                    self.assertIsNotNone(conn.execute(
                        "SELECT 1 FROM team_meta WHERE key='seed_tiered_dev_v4'"
                    ).fetchone())
                finally:
                    conn.close()

                if not customized:
                    triage['prompt'] = self.roles['2-2']['prompt']
                self.assertEqual(json.loads(first['spec_json']), legacy)
                self.assertEqual(first['updated_at'] == 1, customized)

    def test_protocol_seed_migrations_only_upgrade_previous_factory_prompts(self):
        cases = (
            ('seed_tiered_dev_v5', '2-2', teams.tiered_dev_preset, teams._TIERED_DEV_V4_FACTORY_TRIAGE_PROMPT),
            ('seed_tiered_dev_v6', '2-2', teams.tiered_dev_preset, teams._TIERED_DEV_V5_FACTORY_TRIAGE_PROMPT),
            ('seed_tiered_dev_v6', '3-1', teams.tiered_dev_preset, teams._TIERED_DEV_V5_FACTORY_ARCHITECT_PROMPT),
            ('seed_tiered_dev_v7', '2-2', teams.tiered_dev_preset, teams._TIERED_DEV_V6_FACTORY_TRIAGE_PROMPT),
            ('seed_tiered_dev_v7', '3-1', teams.tiered_dev_preset, teams._TIERED_DEV_V6_FACTORY_ARCHITECT_PROMPT),
            ('seed_tiered_dev_v8', '2-2', teams.tiered_dev_preset, teams._TIERED_DEV_V7_FACTORY_TRIAGE_PROMPT),
            ('seed_tiered_dev_v8', '3-1', teams.tiered_dev_preset, teams._TIERED_DEV_V7_FACTORY_ARCHITECT_PROMPT),
            ('seed_daily_dev_v8', 'lead', teams.daily_dev_preset, teams._DAILY_DEV_V7_FACTORY_LEAD_PROMPT),
        )
        teams.reset_seed_catalog()
        conn = teams._open_db(write=True)
        try:
            for marker, rid, factory, previous in cases:
                for variant in ('factory', 'customized', 'deleted'):
                    with self.subTest(marker=marker, variant=variant):
                        preset = teams.validate_team_config(factory())
                        preset['max_hops'] = 23
                        role = next(r for r in preset['roles'] if r['id'] == rid)
                        latest = role['prompt']
                        saved = '  ' + previous.replace('\n', '\n\n')
                        if variant == 'customized':
                            saved += ' 保留我的附加规则'
                        role['prompt'] = saved
                        with conn:
                            self.assertIsNotNone(conn.execute('SELECT 1 FROM team_meta WHERE key=?', (marker,)).fetchone())
                            conn.execute('DELETE FROM team_meta WHERE key=?', (marker,))
                            conn.execute('DELETE FROM team_presets WHERE preset_id=?', (preset['id'],))
                            if variant != 'deleted':
                                conn.execute('INSERT INTO team_presets VALUES(?,?,?,?)',
                                             (preset['id'], json.dumps(preset), 8, 1))
                        teams.ensure_seeded()
                        row = conn.execute('SELECT * FROM team_presets WHERE preset_id=?', (preset['id'],)).fetchone()
                        self.assertIsNotNone(conn.execute('SELECT 1 FROM team_meta WHERE key=?', (marker,)).fetchone())
                        if variant == 'deleted':
                            self.assertIsNone(row)
                        else:
                            role['prompt'] = latest if variant == 'factory' else saved
                            self.assertEqual(json.loads(row['spec_json']), preset)
                            self.assertEqual(row['updated_at'] == 1, variant == 'customized')
                            teams.ensure_seeded()
                            self.assertEqual(
                                conn.execute('SELECT * FROM team_presets WHERE preset_id=?', (preset['id'],)).fetchone(),
                                row,
                            )
        finally:
            conn.close()

    def test_tiered_v6_migrates_both_factory_roles_and_legacy_sessions_selectively(self):
        teams.reset_seed_catalog()
        for custom_triage, custom_arch in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(custom_triage=custom_triage, custom_arch=custom_arch):
                v5_preset = teams.validate_team_config(self.cfg)
                triage = next(r for r in v5_preset['roles'] if r['id'] == '2-2')
                arch = next(r for r in v5_preset['roles'] if r['id'] == '3-1')
                triage['prompt'] = teams._TIERED_DEV_V5_FACTORY_TRIAGE_PROMPT + (' 自定义首接' if custom_triage else '')
                arch['prompt'] = teams._TIERED_DEV_V5_FACTORY_ARCHITECT_PROMPT + (' 自定义总控' if custom_arch else '')
                saved_triage, saved_arch = triage['prompt'], arch['prompt']

                conn = teams._open_db(write=True)
                try:
                    with conn:
                        conn.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_v6'")
                        conn.execute("UPDATE team_presets SET spec_json=?, updated_at=1 WHERE preset_id='tiered-dev'",
                                     (json.dumps(v5_preset),))
                    teams.ensure_seeded()
                    row = conn.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
                    teams.ensure_seeded()
                    self.assertEqual(
                        conn.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone(), row,
                    )
                    self.assertIsNotNone(conn.execute("SELECT 1 FROM team_meta WHERE key='seed_tiered_dev_v6'").fetchone())
                finally:
                    conn.close()

                migrated = {r['id']: r['prompt'] for r in json.loads(row['spec_json'])['roles']}
                self.assertEqual(migrated['2-2'], saved_triage if custom_triage else self.roles['2-2']['prompt'])
                self.assertEqual(migrated['3-1'], saved_arch if custom_arch else self.roles['3-1']['prompt'])
                self.assertEqual(row['updated_at'] == 1, custom_triage and custom_arch)

        # Legacy session snapshots saved at v5 adopt v6 baseline unless individually customized.
        teams.reset_seed_catalog()
        for custom_triage, custom_arch in ((False, False), (True, False), (False, True)):
            with self.subTest(session_custom=(custom_triage, custom_arch)):
                legacy = teams.validate_team_config(self.cfg)
                triage = next(r for r in legacy['roles'] if r['id'] == '2-2')
                arch = next(r for r in legacy['roles'] if r['id'] == '3-1')
                triage['prompt'] = teams._TIERED_DEV_V5_FACTORY_TRIAGE_PROMPT + (' 会话首接' if custom_triage else '')
                arch['prompt'] = teams._TIERED_DEV_V5_FACTORY_ARCHITECT_PROMPT + (' 会话总控' if custom_arch else '')
                self._store_legacy_config(legacy)
                resolved = {r['id']: r['prompt'] for r in teams.get_team_session(self.sid)['config']['roles']}
        self.assertEqual(resolved['2-2'], triage['prompt'] if custom_triage else self.roles['2-2']['prompt'])
        self.assertEqual(resolved['3-1'], arch['prompt'] if custom_arch else self.roles['3-1']['prompt'])

    def test_tiered_v7_migrates_both_factory_roles_and_legacy_sessions_selectively(self):
        teams.reset_seed_catalog()
        for custom_triage, custom_arch in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(custom_triage=custom_triage, custom_arch=custom_arch):
                v6_preset = teams.validate_team_config(self.cfg)
                triage = next(r for r in v6_preset['roles'] if r['id'] == '2-2')
                arch = next(r for r in v6_preset['roles'] if r['id'] == '3-1')
                triage['prompt'] = teams._TIERED_DEV_V6_FACTORY_TRIAGE_PROMPT + (' 自定义四象限首接' if custom_triage else '')
                arch['prompt'] = teams._TIERED_DEV_V6_FACTORY_ARCHITECT_PROMPT + (' 自定义总控v6' if custom_arch else '')
                saved_triage, saved_arch = triage['prompt'], arch['prompt']

                conn = teams._open_db(write=True)
                try:
                    with conn:
                        conn.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_v7'")
                        conn.execute("UPDATE team_presets SET spec_json=?, updated_at=1 WHERE preset_id='tiered-dev'",
                                     (json.dumps(v6_preset),))
                    teams.ensure_seeded()
                    row = conn.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
                    teams.ensure_seeded()
                    self.assertEqual(
                        conn.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone(), row,
                    )
                    self.assertIsNotNone(conn.execute("SELECT 1 FROM team_meta WHERE key='seed_tiered_dev_v7'").fetchone())
                finally:
                    conn.close()

                migrated = {r['id']: r['prompt'] for r in json.loads(row['spec_json'])['roles']}
                self.assertEqual(migrated['2-2'], saved_triage if custom_triage else self.roles['2-2']['prompt'])
                self.assertEqual(migrated['3-1'], saved_arch if custom_arch else self.roles['3-1']['prompt'])
                self.assertEqual(row['updated_at'] == 1, custom_triage and custom_arch)

        teams.reset_seed_catalog()
        for custom_triage, custom_arch in ((False, False), (True, False), (False, True)):
            with self.subTest(session_custom=(custom_triage, custom_arch)):
                legacy = teams.validate_team_config(self.cfg)
                triage = next(r for r in legacy['roles'] if r['id'] == '2-2')
                arch = next(r for r in legacy['roles'] if r['id'] == '3-1')
                triage['prompt'] = teams._TIERED_DEV_V6_FACTORY_TRIAGE_PROMPT + (' 会话首接v6' if custom_triage else '')
                arch['prompt'] = teams._TIERED_DEV_V6_FACTORY_ARCHITECT_PROMPT + (' 会话总控v6' if custom_arch else '')
                self._store_legacy_config(legacy)
                resolved = {r['id']: r['prompt'] for r in teams.get_team_session(self.sid)['config']['roles']}
                self.assertEqual(resolved['2-2'], triage['prompt'] if custom_triage else self.roles['2-2']['prompt'])
                self.assertEqual(resolved['3-1'], arch['prompt'] if custom_arch else self.roles['3-1']['prompt'])

    def test_tiered_dev_frontline_routing_prompts(self):
        # The legacy delegation protocol remains available with independent entry disabled.
        self.cfg = dict(self.cfg, single_agent_default_entry=False)
        teams.reset_seed_catalog()
        conn = teams._open_db()
        try:
            marker = conn.execute("SELECT value FROM team_meta WHERE key='seed_tiered_dev_v7'").fetchone()
        finally:
            conn.close()
        self.assertEqual(marker['value'], '1')

        triage = self.roles['2-2']
        p_first, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, triage, '按任务结构评估分流', allow_delegation=True, is_coordinator=True,
        )
        first_line = p_first.split('一线首接协议：', 1)[1].split('\n\n', 1)[0]
        for phrase in (
            '快通道闭环',
            '方案与大改必升 @3-1',
        ):
            self.assertIn(phrase, first_line)
            self.assertEqual(p_first.count(phrase), 1)
        self.assertNotIn('四象限', p_first)

        p_arch, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, self.roles['3-1'], '接管并行重构', allow_delegation=True, is_coordinator=True,
        )
        self.assertEqual(p_arch.count('mode="research" 仅静态只读（待证问题/停止条件/锚点）'), 1)

    def test_architect_spec_prompt_aligns_structured_contract_without_expanding_compact_rules(self):
        role = self.roles['3-1']
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, role, '接管并行重构', allow_delegation=True, is_coordinator=True,
        )
        self.assertIn('多文件先写 <tower-spec>（含文件边界、验收命令，优先用 JSON 或明确分段列出）', prompt)
        self.assertIn('可选 verify_cmd="验收命令"，多条用 ;; 分隔', prompt)
        self.assertEqual(teams.OUTER_COMPACT_RULES_CHAR_BUDGET, 750)
        self.assertEqual(teams.COMPACT_PROMPT_RULES_VERSION, '8')
        for injected in (True, False):
            rules = teams.compact_static_rules_for_role(role, rules_injected=injected, is_coordinator=True)
            self.assertLessEqual(sum(map(len, rules)), 750)
            if not injected:
                self.assertEqual(rules, [])

    def test_coordinator_prompt_compactness_and_auto_chain_contract(self):
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, self.roles['2-2'], '', allow_delegation=True, is_coordinator=True,
        )
        self.assertLessEqual(len(prompt), 3736)
        self.assertIn('独立首接：', prompt)
        self.assertIn('常规单线查证→改码→自测→收口', prompt)
        self.assertIn('escalate="true"', prompt)
        self.assertNotIn('一线首接协议：', prompt)
        self.assertNotIn('禁止主控代跑终验取证', prompt)
        # The legacy delegation protocol remains available with independent entry disabled.
        self.cfg = dict(self.cfg, single_agent_default_entry=False)
        # Explicit Aiden model prefixes (+36) and cross-session dispatch hint (+91 on tatai-v1).
        for rid, max_len in (('2-2', 3736), ('3-1', 3636)):
            with self.subTest(role=rid):
                prompt, _ = teams.build_worker_prompt_with_delta(
                    self.sid, self.cfg, self.roles[rid], '', allow_delegation=True, is_coordinator=True,
                )
                self.assertLessEqual(len(prompt), max_len)
                self.assertIn('除非用户明确要求代码审查，否则结单前无需派发同步审查', prompt)
                self.assertIn('系统自动触发非阻塞后台异构 diff 审查', prompt)
                self.assertIn('单片 ≤2–3 大核源码' if rid == '3-1' else '单片禁塞 >2–3 大核源码', prompt)
                self.assertIn('禁止主控代跑终验取证', prompt)
                self.assertNotIn('四象限', prompt)
                self.assertEqual(prompt.count('主控拆解与委派协议'), 1)

    def test_tiered_coordinator_prompts_remove_long_duplicate_protocols(self):
        # The legacy delegation protocol remains available with independent entry disabled.
        self.cfg = dict(self.cfg, single_agent_default_entry=False)
        for rid, title, minimum_reduction in (
            ('2-2', '一线首接协议', 900), ('3-1', '架构总控协议', 550),
        ):
            with self.subTest(role=rid):
                role = self.roles[rid]
                previous = dict(role, prompt=teams._TIERED_DEV_PRE_V9_FACTORY_PROMPTS[rid][-1])
                options = {'allow_delegation': True, 'is_coordinator': True}
                before, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, previous, '统筹任务', **options)
                after, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, '统筹任务', **options)
                self.assertGreaterEqual(len(before) - len(after), minimum_reduction)
                block = after.split(f'{title}：', 1)[1].split('\n\n', 1)[0]
                overlap = SequenceMatcher(None, role['prompt'], block, autojunk=False).find_longest_match()
                self.assertLess(overlap.size, 50)

    def test_role_ladder_prompt_delegates_research_heavy_operations_and_slice_review(self):
        # The legacy delegation protocol remains available with independent entry disabled.
        self.cfg = dict(self.cfg, single_agent_default_entry=False)
        triage = self.roles['2-2']
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, triage, '审查外部会话的部署日志', allow_delegation=True, is_coordinator=True,
        )
        first_line = prompt.split('一线首接协议：', 1)[1].split('\n\n', 1)[0]
        for rule in (
            '已知事实/1–2 条只读轻查直接答零派单',
            '长日志/外部会话/跨仓查证派 @1-2（mode="research" 只读或 mode="ops" 取证，可并发）',
            '派 @2-1 单路编码',
        ):
            self.assertIn(rule, first_line)
        self.assertIn('禁止主控代跑终验取证', prompt)
        self.assertIn('禁 1 对 1 拆冷审', prompt)
        daily_lead = next(r for r in teams.daily_dev_preset()['roles'] if r['id'] == 'lead')
        for rule in ('本机安装、服务重启、打包构建部署与并发合龙构建', '独立原始回执',
                     '仅派 1–2 张合并独立只读审查单（mode="review"）', '差异与关联测试',
                     '各自热步内回归回执已全绿且对应代码未变'):
            self.assertIn(rule, daily_lead['prompt'])
        reviewer_prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, triage, '审查所分配的后端切片', action_mode='review',
        )
        self.assertIn('切片审查只检查工单所列 scope 的差异与关联测试', reviewer_prompt)
        self.assertIn('同波全绿回归的原始回执', reviewer_prompt)
        self.assertIn('只读 git diff 与 scope 改动文件及直接关联测试', reviewer_prompt)
        self.assertIn('PASS 用 3–5 行收口，REVISE 只列阻塞缺陷与最小改点', reviewer_prompt)
        self.assertNotIn('一线首接协议', reviewer_prompt)

    def test_first_line_prompt_requires_escalation_for_multi_stage_work(self):
        # The legacy delegation protocol remains available with independent entry disabled.
        self.cfg = dict(self.cfg, single_agent_default_entry=False)
        triage = self.roles['2-2']
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, triage, '规划配置校验模块', allow_delegation=True, is_coordinator=True,
        )
        protocol = prompt.split('一线首接协议：', 1)[1].split('\n\n', 1)[0]
        for rule in (
            '零派单', '纯文档/样式/文案/纯单测',
            '根因唯一、单模块 ≤2–3 源码文件的局部小修', '单片禁塞 >2–3 大核源码', '省略 effort 默认 medium', 'effort_reason',
            '新方案、机制/状态机/策略/协议/高敏核心变更', '跨模块或需 ≥2 路并行编码',
            '复盘定治理路线、终验暴露系统性缺陷', '最多 1 步只读摸底',
            '禁止自行出 <tower-spec>、抛改造方案选项或启动超限编码',
            '<tower-delegate to="3-1" escalate="true">',
            '事实/路径/边界', 'confirm_design="true"',
        ):
            self.assertIn(rule, protocol)
        self.assertNotIn('多文件编码先出 <tower-spec>', prompt)
        self.assertNotIn('附 <tower-design-confirm/>', prompt)

    def test_architect_prompt_flattens_waves_and_differentiates_tiers(self):
        architect = self.roles['3-1']
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, architect, '接管跨模块重构', allow_delegation=True, is_coordinator=True,
        )
        protocol = prompt.split('架构总控协议：', 1)[1].split('\n\n', 1)[0]
        for rule in (
            '复用证据禁重扫',
            '按授权负责独立实现与自测；高阶亲看必要一手源码定盘，不转包主方案',
            '单片 ≤2–3 大核源码',
            '测试/UI微调/单模块小改与常规 ops 交 @1-2（mode="code"/"ops"，medium）',
            '禁将常规 ops 派 @2-1',
            '默认 medium、同批轻重一致',
            '首段写本质、不变量与根治机制或例外取舍',
            '事实直答，单点直修，禁套话',
            teams.ARCHITECT_ANTI_PATCH_REDLINES,
        ):
            self.assertIn(rule, protocol)
        self.assertNotIn('@2-2（mode="plan"）', prompt)
        self.assertIn('除非用户明确要求代码审查，否则结单前无需派发同步审查', prompt)
        self.assertIn('系统自动触发非阻塞后台异构 diff 审查', prompt)

    def test_level_mention_matches_only_full_token(self):
        light = self.roles['1-2']
        arch = self.roles['3-1']
        patterns = teams._role_match_patterns(self.cfg['roles'])
        self.assertEqual(teams._match_roles_in_text('请 @1-2 处理', patterns), [light])
        self.assertEqual(teams._match_roles_in_text('请看 @3-1-2 或 1-2-extra', patterns), [])
        self.assertEqual(teams.parse_user_mention('@1-2，请调研', self.cfg['roles']), (light, '请调研'))

        # Inline / later-paragraph @mention of a single role routes to that role and preserves full text
        multi_para = '图1 这里有几个问题...\n图2 还有其他问题...\n@3-1 上述问题请你从第一性原理统一修复'
        self.assertEqual(teams.parse_user_mention(multi_para, self.cfg['roles']), (arch, multi_para))
        repeated = '先看下问题，@3-1 帮忙分析，@3-1 统一给出方案'
        self.assertEqual(teams.parse_user_mention(repeated, self.cfg['roles']), (arch, repeated))

        # Multiple distinct roles -> do not force single-role routing
        multi_roles = '先让 @3-1 定方案，再让 @2-2 实现'
        self.assertEqual(teams.parse_user_mention(multi_roles, self.cfg['roles']), (None, multi_roles))

        # Ignore code blocks, inline code, emails, and partial tokens
        for ignored in (
            '参考 `@3-1` 的写法',
            '```\n@3-1 测试代码\n```\n请帮忙看下',
            '联系邮箱 user@3-1.com 处理',
            '请看 @3-1-2 的说明',
        ):
            self.assertEqual(teams.parse_user_mention(ignored, self.cfg['roles']), (None, ignored.strip()), ignored)

    def test_v4_adds_routing_without_changing_legacy_tuples(self):
        text = (
            '<tower-delegate to="@1-2" level=" L2-1 " mode=" Research " effort="low" fresh="yes" '
            'verify="none" slice="调研" scope="docs/a.md" parallel="false">读仓</tower-delegate>'
            '<tower-delegate to="2-2" action=" REVIEW " mode="PLAN">规划</tower-delegate>'
            '<tower-delegate to="2-2" action=" REVIEW " level="bad">审查</tower-delegate>'
        )
        v4 = teams.parse_delegations_v4(text, self.cfg['roles'])
        self.assertEqual([item[7] for item in v4], [
            {'level': '2-1', 'action_mode': 'research'},
            {'level': '', 'action_mode': 'plan'},
            {'level': '', 'action_mode': 'review'},
        ])
        for size, parse in ((4, teams.parse_delegations), (5, teams.parse_delegations_extended),
                            (6, teams.parse_delegations_v2), (7, teams.parse_delegations_v3)):
            self.assertEqual(parse(text, self.cfg['roles']), [item[:size] for item in v4])
            self.assertEqual(orchestrator._normalize_delegation_tuple(v4[0][:size], include_routing=True)[7], {})
        self.assertEqual(orchestrator._serialize_delegation_item(v4[0])['routing_meta'], v4[0][7])

    def test_delegate_verify_command_attributes_preserve_complete_commands(self):
        for attribute in ('verify_cmd', 'verify_command'):
            for raw, expected in (
                ('  make test-py T=tests.test_team_levels  ', ['make test-py T=tests.test_team_levels']),
                (' python -m unittest tests.test_a,tests.test_b ', ['python -m unittest tests.test_a,tests.test_b']),
                (' echo ready; git diff --check ', ['echo ready; git diff --check']),
                (' make test-py T=tests.test_team_levels ;; git diff --check ;; '
                 'make test-py T=tests.test_team_levels ;;;; ',
                 ['make test-py T=tests.test_team_levels', 'git diff --check']),
                ('  ;;  ;; ', []),
            ):
                with self.subTest(attribute=attribute, raw=raw):
                    text = f'<tower-delegate to="1-2" {attribute}="{raw}">实现并自测</tower-delegate>'
                    parsed, diagnostics = teams.parse_delegations_with_diagnostics(
                        text, self.cfg['roles'], include_fresh=True, include_verify=True, include_parallel=True,
                    )
                    self.assertEqual(diagnostics, [])
                    item, = parsed
                    self.assertEqual(item[6], {'verify_commands': expected} if expected else {})
                    self.assertEqual(teams.parse_delegations_v3(text, self.cfg['roles']), parsed)
                    self.assertEqual(teams.parse_delegations(text, self.cfg['roles']), [item[:4]])
        command = 'make test-py T="tests.test_team_levels tests.test_team_manual_only"'
        text = f"<tower-delegate to='1-2' verify_cmd='{command}'>实现并自测</tower-delegate>"
        item, = teams.parse_delegations_v4(text, self.cfg['roles'])
        self.assertEqual(item[6], {'verify_commands': [command]})
        item, = teams.parse_delegations_v3('<tower-delegate to="1-2">实现并自测</tower-delegate>',
                                         self.cfg['roles'])
        self.assertEqual(item[6], {})

    def test_escalate_attribute_is_boolean_and_round_trips(self):
        for value in ('1', ' TRUE ', 'yes', '0', 'false', 'other'):
            with self.subTest(value=value):
                raw = f'<tower-delegate to="3-1" escalate="{value}">复杂契约</tower-delegate>'
                item, = teams.parse_delegations_v4(raw, self.cfg['roles'])
                expected = {'escalate': True} if value in ('1', ' TRUE ', 'yes') else {}
                self.assertEqual(orchestrator._serialize_delegation_item(item).get('routing_meta', {}), expected)
                self.assertEqual(teams.parse_delegations_v3(raw, self.cfg['roles']), [item[:7]])

    def test_route_modes_and_effort(self):
        route = orchestrator._apply_level_and_mode_routing
        light, dev, reviewer = (self.roles[key] for key in ('1-2', '2-1', '2-2'))
        research = route(light, action_mode='research', team_cfg=self.cfg)
        self.assertEqual(research, dict(light, effective_level='1-2', action_mode='research',
                                        permission_mode='read_only', archive_mode='read_only',
                                        session_policy='reuse_within_turn', phase_label='只读调研'))
        custom_cfg = dict(self.cfg, research_route={
            'mode': 'custom', 'host': 'antigravity', 'harness': 'auto',
            'model': 'gemini-4-neon-medium', 'effort': 'medium',
        })
        custom_research = route(light, action_mode='research', team_cfg=custom_cfg)
        self.assertEqual(custom_research, dict(light, effective_level='1-2', action_mode='research', host='antigravity',
                                               harness='auto', model='gemini-4-neon-medium', effort='medium',
                                               permission_mode='read_only', archive_mode='read_only',
                                               session_policy='reuse_within_turn',
                                               phase_label='只读调研', worker_binding_role_id='1-2#research',
                                               research_route_applied=custom_cfg['research_route']))
        research = route(light, action_mode='research')
        # Research keeps the configured host/model/effort and reuses the persistent role slot unless custom routing changes host/model.
        self.assertEqual(research, dict(light, effective_level='1-2', action_mode='research',
                                        permission_mode='read_only', archive_mode='read_only',
                                        session_policy='reuse_within_turn', phase_label='只读调研'))
        self.assertEqual((research['host'], research['model']), (light['host'], light['model']))
        reviewer_research = route(reviewer, action_mode='research')
        self.assertEqual((reviewer_research['host'], reviewer_research['model']), (reviewer['host'], reviewer['model']))
        read_only_role = dict(light, id='scout', permission_mode='read_only')
        self.assertNotIn('worker_binding_role_id', route(read_only_role, action_mode='research'))
        down = route(dev, level_override='1-2', action_mode='code')
        self.assertEqual((down['effort'], down['effective_level'], down['phase_label']), ('medium', '1-2', '轻量修改'))
        self.assertEqual(route(light, level_override='2-1')['effort'], 'medium')
        self.assertEqual(route(reviewer, level_override='1-2')['model'], 'gemini-4-neon-medium')
        effort = route(dev, level_override='1-2', effort_override='xhigh')
        self.assertEqual(orchestrator.apply_step_effort_override(effort, 'xhigh')['effort'], 'xhigh')
        self.assertEqual(effort['effort'], 'medium')
        self.assertEqual(route(dev, action_mode='plan')['permission_mode'], 'read_only')
        self.assertEqual(route(dev, action_mode='ops')['permission_mode'], 'standard')
        self.assertEqual(route(dict(reviewer, permission_mode='read_only'), action_mode='code')['permission_mode'], 'read_only')
        review = route(dev, action_mode='review')
        self.assertEqual((review['permission_mode'], review['session_policy'], review['review_gate'], review['phase_label']),
                         ('read_only', 'reuse_within_turn', True, '代码审查'))

    def test_level_override_resolves_effort_in_both_directions(self):
        route = orchestrator._apply_level_and_mode_routing
        dev = self.roles['2-1']
        self.assertEqual(route(dev, level_override='3-1')['effort'], 'xhigh')
        for level, expected_effort in (('2-1', 'medium'), ('2-2', 'high')):
            for effort in ('minimal', 'low', 'medium', 'xhigh', 'max'):
                with self.subTest(level=level, effort=effort):
                    self.assertEqual(route(dict(dev, effort=effort), level_override=level)['effort'], expected_effort)
        for effort in ('high', 'xhigh', 'max'):
            with self.subTest(effort=effort):
                self.assertEqual(route(dict(dev, effort=effort), level_override='1-2')['effort'], 'medium')
        self.assertEqual(route(dict(dev, effort='low'), level_override='1-2')['effort'], 'low')

    def test_level_only_model_override_reaches_reused_antigravity_app_worker(self):
        board, _ = self._flow_fixture()
        worker_sid = 'antigravity-app-worker'
        board.sessions[worker_sid] = {'endpoint': 'antigravity_app'}
        reviewer = dict(self.roles['2-2'], harness='app', session_policy='reuse')
        teams.bind_worker_session(self.sid, reviewer['id'], worker_sid, 'antigravity', worker_sid)
        self.assertIsNone(teams.get_team_session(self.sid)['workers'][reviewer['id']]['app_model'])

        for level, effort in (('3-1', 'xhigh'), ('1-2', 'medium')):
            with self.subTest(level=level), \
                 patch.object(orchestrator, 'check_native_harness_ready', return_value=(True, 'ready', {'sidecar': True, 'sidecar_send_model': True})), \
                 patch.object(orchestrator, '_launch_or_resume_antigravity_worker', return_value=(worker_sid, 0, 'app')) as launch, \
                 patch.object(orchestrator, '_notify_role_delegation'), \
                 patch.object(orchestrator, '_await_worker_reply', return_value='完成'):
                step_role = orchestrator._apply_level_and_mode_routing(reviewer, level_override=level)
                self.assertEqual(step_role['model'], f'gemini-4-neon-{effort}')
                orchestrator._execute_role_step(board, self.sid, self.cfg, step_role, '核验')
                self.assertEqual(launch.call_args.args[7]['worker_session_id'], worker_sid)
                self.assertTrue(launch.call_args.kwargs['override_app_model'])
                # Routing still requests the level's effort; a hot App session must not
                # discard its prefix by downgrading after the preceding xhigh step.
                self.assertEqual(launch.call_args.args[2]['model'], 'gemini-4-neon-xhigh')

    def test_prompt_injects_discipline_and_coordinator_protocol(self):
        for level, role_id in (('1-2', 'qa'), ('2-1', '2-1'), ('2-2', '2-2'), ('3-1', '3-1')):
            prompt, _ = teams.build_worker_prompt_with_delta(
                self.sid, self.cfg, self.roles[role_id], '任务',
                allow_delegation=(level == '3-1'), is_coordinator=(level == '3-1'),
            )
            self.assertIn(f'职级纪律（{level}）', prompt)
            self.assertEqual('mode="research|plan|code|ops|review"' in prompt, level == '3-1')
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, self.roles['2-1'], '部署回测', effective_level='1-2', action_mode='ops',
        )
        self.assertIn('职级纪律（1-2）', prompt)
        self.assertIn('严禁修改业务源码', prompt)

    def test_prompt_uses_code_review_fallback_without_repeating_redundant(self):
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, self.roles['3-1'], '修复小问题', allow_delegation=True, is_coordinator=True,
        )
        self.assertIn('跳冗余调研/审查', prompt)
        self.assertNotIn('与冗余的 冗余代码审查', prompt)

    def _flow_fixture(self):
        repo = self.data.parent / 'repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        self.cfg['proposal_review'] = {'enabled': False}
        self.cfg['final_gate']['enabled'] = False
        teams.enable_team_session(self.sid, self.cfg, virtual_root=True)
        board = Mock(lock=threading.RLock(), sessions={self.sid: {'cwd': str(repo), 'provider': 'antigravity'}},
                     followups={}, data_dir=self.data, _feishu_service=None, worktree_dispatch_lock=None,
                     worktree_store=None, _hook_policy_diagnostics=())
        return board, repo

    def _start_turn(self, board, worker, *, expected_error=None, **options):
        # Run the orchestration inline while its worker pool still uses real threads.
        thread_api = Mock(wraps=threading)
        thread_api.Thread.side_effect = lambda *, target, **_: Mock(start=target)
        with patch.object(orchestrator, 'threading', thread_api), \
             patch.object(orchestrator, '_ensure_native_resume_watcher'), \
             patch.object(orchestrator, '_dispatch_next_team_followup'), \
             patch.object(orchestrator, 'persist_observed'):
            orchestrator.start_team_turn(board, self.sid, worker_executor=worker, **options)
        self.assertEqual(board.followups[self.sid]['error'], expected_error)

    def test_each_turn_defaults_to_first_line_and_architect_can_be_addressed_directly(self):
        self.cfg['single_agent_default_entry'] = False
        board, repo = self._flow_fixture()
        self.cfg['final_gate']['enabled'] = True
        teams.update_team_session_config(self.sid, self.cfg)
        calls = []

        def worker(role, prompt, instruction):
            calls.append((role['id'], instruction))
            self.assertTrue(teams.get_team_session(self.sid)['state']['active_role_is_coordinator'])
            self.assertIn('"archive_mode":"coordinator_write"', prompt)
            if role['id'] == '2-2':
                self.assertIn('一线首接协议', prompt)
                self.assertIn('to="3-1" escalate="true"', prompt)
                self.assertNotIn('Fast-Track', prompt)
            else:
                self.assertIn('架构总控协议', prompt)
            if instruction == '修复局部参数':
                (repo / 'params.py').write_text('value = 1\n')
                return '已修复参数，定向单测通过。', None
            return '直接回答。', None

        with patch.object(orchestrator.final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '已独立核验', 'hard_issues': [], 'item_updates': [],
        }) as gate:
            self._start_turn(board, worker, prompt='参数是什么？')
            gate.assert_not_called()
            self._start_turn(board, worker, prompt='@3-1 请解释接口')
            gate.assert_not_called()
            self._start_turn(board, worker, prompt='@2-2 修复局部参数')
            gate.assert_called_once()
            self.assertEqual(gate.call_args.args[0]['host'], 'codex')

        self.assertEqual(
            [(rid, text.splitlines()[0]) for rid, text in calls],
            [('2-2', '参数是什么？'), ('3-1', '请解释接口'), ('2-2', '修复局部参数')],
        )
        self.assertIn('【轻问答快查】', calls[0][1])
        entries = teams.list_ledger_entries(self.sid)
        self.assertFalse(any(e['entry_kind'] == 'handoff' for e in entries))
        replies = [e for e in entries if e['entry_kind'] == 'role_reply']
        self.assertTrue(all(not e['meta']['is_intermediate'] for e in replies))
        self.assertEqual(replies[-1]['meta']['changed_files'], ['params.py'])

    def test_discussion_escalation_does_not_trigger_final_gate_with_pending_acceptance(self):
        self.cfg['single_agent_default_entry'] = False
        board, _ = self._flow_fixture()
        self.cfg['final_gate']['enabled'] = True
        teams.update_team_session_config(self.sid, self.cfg)
        criterion = '必须补齐配置校验的独立测试'
        teams.upsert_acceptance_items(self.sid, [criterion])

        def worker(role, prompt, instruction):
            if role['id'] == '2-2':
                return '<tower-delegate to="3-1" escalate="true">解释两种接口边界的取舍</tower-delegate>', None
            self.assertEqual(role['id'], '3-1')
            return '方案 A 集中维护规则，方案 B 便于各组件独立演进。', None

        with patch.object(orchestrator.final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '核对结束', 'hard_issues': [], 'item_updates': [],
        }) as gate:
            self._start_turn(board, worker, prompt='请解释两种接口边界各自有什么优缺点？')
        gate.assert_not_called()
        replies = [e for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'role_reply']
        self.assertEqual([(e['role_id'], e['meta']['is_coordinator']) for e in replies], [('2-2', True), ('3-1', True)])
        item = next(it for it in teams.list_acceptance_items(self.sid) if it['text'] == criterion)
        self.assertEqual(item['status'], 'pending')

    def test_independent_entry_discussion_escalation_keeps_acceptance_pending(self):
        self.cfg['single_agent_default_entry'] = True
        board, _ = self._flow_fixture()
        self.cfg['final_gate']['enabled'] = True
        teams.update_team_session_config(self.sid, self.cfg)
        criterion = '必须补齐配置校验的独立测试'
        teams.upsert_acceptance_items(self.sid, [criterion])

        def worker(role, prompt, instruction):
            if role['id'] == '2-2':
                return '<tower-delegate to="3-1" escalate="true">解释两种接口边界的取舍</tower-delegate>', None
            self.assertEqual(role['id'], '3-1')
            return '方案 A 集中维护规则，方案 B 便于各组件独立演进。', None

        with patch.object(orchestrator.final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '核对结束', 'hard_issues': [], 'item_updates': [],
        }) as gate:
            self._start_turn(board, worker, prompt='请解释两种接口边界各自有什么优缺点？')
        gate.assert_not_called()
        replies = [e for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'role_reply']
        self.assertEqual([(e['role_id'], e['meta']['is_coordinator']) for e in replies], [('2-2', True), ('3-1', True)])
        item = next(it for it in teams.list_acceptance_items(self.sid) if it['text'] == criterion)
        self.assertEqual(item['status'], 'pending')

    def test_closing_turn_recovers_historical_worker_receipts_without_coordinator_plans(self):
        board, _ = self._flow_fixture()
        self.cfg['final_gate']['enabled'] = True
        teams.update_team_session_config(self.sid, self.cfg)
        teams.upsert_acceptance_items(self.sid, ['必须完成接口审查'])
        for role_id, reply, meta in (
            ('3-1', '旧版升级接管后的派单', {'delegated_to': ['2-1']}),
            ('3-1', '新版前任主控的规划说明', {'is_coordinator': True}),
            ('2-2', '旧版首接角色的规划说明', {}),
            ('2-2', '旧版单路审查回执', {'action_mode': ' Review '}),
            ('2-2', '旧版并行审查回执', {'slot_id': '2-2#1', 'is_coordinator': None}),
        ):
            teams.append_ledger_entry(self.sid, 'role_reply', reply, role_id=role_id, meta=meta)

        with patch.object(orchestrator.final_gate, 'evaluate', return_value={
            'verdict': 'PASS', 'summary': '已核对历史审查回执', 'hard_issues': [], 'item_updates': [],
        }) as gate:
            self._start_turn(board, lambda *_: ('已核对接口审查结果。', None), prompt='请按已有回执结单。')

        gate.assert_called_once()
        receipts = gate.call_args.kwargs['receipts']
        self.assertEqual([r['reply'] for r in receipts], ['旧版单路审查回执', '旧版并行审查回执'])

    def test_implicit_upgrade_discards_sibling_orders_and_entry_remains_read_only_as_child(self):
        self.cfg['single_agent_default_entry'] = False
        self.cfg['sync_auto_review'] = True
        board, _ = self._flow_fixture()
        roles_called = []

        def worker(role, prompt, instruction):
            roles_called.append(role['id'])
            state = teams.get_team_session(self.sid)['state']
            if len(roles_called) == 1:
                return ('发现双端契约冲突。'
                        '<tower-delegate to="1-2" mode="research">同批调研</tower-delegate>'
                        '<tower-delegate to="3-1">双端需要重定契约</tower-delegate>'), None
            if len(roles_called) == 2:
                self.assertIn('发现双端契约冲突', instruction)
                self.assertIn('双端需要重定契约', instruction)
                self.assertEqual(state['active_roles'][0]['action_mode'], 'escalate')
                return (
                    '<tower-delegate to="2-2" escalate="true">拒绝反向升级</tower-delegate>'
                    '<tower-delegate to="2-2" mode="review">独立审查契约</tower-delegate>', None,
                )
            if len(roles_called) == 3:
                self.assertEqual((role['permission_mode'], role['worker_binding_role_id']), ('read_only', '2-2#review'))
                self.assertIn('"archive_mode":"read_only"', prompt)
                self.assertFalse(state['active_role_is_coordinator'])
                teams.update_team_state(self.sid, active_worker_sid='live-reviewer')
                with patch.object(orchestrator, 'read_raw_host_transcript', return_value={
                    'messages': [{'role': 'assistant', 'text': '审查中'}],
                }):
                    live = orchestrator.read_team_transcript(board, self.sid)['messages'][-1]['team_meta']
                self.assertTrue(live['is_intermediate'])
                self.assertEqual(live['action_mode'], 'review')
                return '审查完成 <tower-verdict status="PASS">通过</tower-verdict>', None
            if len(roles_called) == 4:
                self.assertIn('审查完成', instruction)
                return '架构交付完成 <tower-delegate to="2-2" escalate="true">再次尝试反向升级</tower-delegate>', None
            self.assertIn('交棒草稿已拦截', instruction)
            return '架构交付完成', None

        self._start_turn(board, worker, prompt='请实现统一双端契约')
        self.assertEqual(roles_called, ['2-2', '3-1', '2-2', '3-1', '3-1'])
        entries = teams.list_ledger_entries(self.sid)
        upgrade, = [e for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('escalated')]
        self.assertEqual(
            tuple(upgrade['meta'][key] for key in ('from_mention', 'to_mention', 'action_mode', 'phase_label')),
            ('2-2', '3-1', 'escalate', '升级总控'),
        )
        replies = [entry for entry in entries if entry['entry_kind'] == 'role_reply']
        self.assertFalse(any('再次尝试反向升级' in entry['text'] for entry in replies))
        guard, = [entry for entry in entries if entry['meta'].get('blocked_escalation_guard')]
        self.assertEqual((guard['role_id'], guard['meta']['bounce_count']), ('3-1', 1))
        self.assertEqual(replies[0]['meta']['delegated_to'], ['3-1'])
        self.assertEqual([entry['meta']['is_intermediate'] for entry in replies], [True, True, True, False])
        self.assertEqual([entry['meta']['is_coordinator'] for entry in replies], [True, True, False, True])
        self.assertEqual(teams.public_session_info(self.sid)['hop_count'], 2)
        final = orchestrator.read_team_transcript(board, self.sid)['messages'][-1]
        self.assertEqual(final['text'], '架构交付完成')
        self.assertNotIn('delegated_to', final['team_meta'])

    def test_first_line_coordination_and_upgrade_do_not_stall_later_plan_and_review(self):
        self.cfg['single_agent_default_entry'] = False
        self.cfg['sync_auto_review'] = True
        board, _ = self._flow_fixture()
        self.assertEqual(self.cfg['max_role_cycles'], 3)
        triage_orders = iter((
            '<tower-delegate to="operator">核对桌面现状</tower-delegate>',
            '<tower-delegate to="qa">核对手机现状</tower-delegate>',
            '<tower-delegate to="3-1" escalate="true">需要统一双端契约</tower-delegate>',
        ))
        calls = []

        def worker(role, prompt, instruction):
            rid, mode = role['id'], role.get('action_mode')
            calls.append((rid, mode))
            if rid == '2-2':
                if not mode:
                    return next(triage_orders), None
                self.assertEqual(role['permission_mode'], 'read_only')
                if mode == 'review':
                    return '<tower-verdict status="PASS">审查通过</tower-verdict>', None
                return '方案已梳理', None
            if rid == '3-1' and mode == 'escalate':
                return (
                    '<tower-delegate to="2-2" mode="plan" parallel="false">规划双端契约</tower-delegate>'
                    '<tower-delegate to="2-2" mode="review">独立审查契约</tower-delegate>', None,
                )
            return '已核对并回报', None

        self._start_turn(board, worker, prompt='请实现统一双端契约')
        self.assertEqual(calls, [
            ('2-2', None), ('operator', None), ('2-2', None), ('qa', None), ('2-2', None),
            ('3-1', 'escalate'), ('2-2', 'plan'), ('2-2', 'review'), ('3-1', None),
        ])
        self.assertEqual(teams.public_session_info(self.sid)['status'], 'idle')
        self.assertFalse(any(entry['entry_kind'] == 'checkpoint' for entry in teams.list_ledger_entries(self.sid)))

    def _check_upgrade_with_coder(self, *, pause_child):
        self.cfg['single_agent_default_entry'] = False
        board, _ = self._flow_fixture()
        calls = []

        def worker(role, prompt, instruction):
            calls.append(role['id'])
            if role['id'] == '2-2':
                return '<tower-delegate to="3-1" escalate="true">修改跨端契约</tower-delegate>', None
            if role['id'] == '2-1':
                if pause_child and calls.count('2-1') == 1:
                    raise orchestrator._HarnessUnavailablePause(role=role, host=role['host'], reason='待宿主恢复')
                return '契约修改完成', None
            if calls.count('3-1') == 1:
                return '<tower-delegate to="2-1" mode="code">实现跨端契约</tower-delegate>', None
            self.assertIn('契约修改完成', instruction)
            return '架构交付完成', None

        self._start_turn(board, worker, prompt='请实现统一双端契约')
        if pause_child:
            checkpoint = teams.public_session_info(self.sid)['checkpoint']
            self.assertEqual(checkpoint['dynamic_coordinator_role_id'], '3-1')
            self.assertEqual(checkpoint['dynamic_resume_role_id'], '2-1')
            self.assertTrue(checkpoint['escalated_to_coordinator'])
            self.assertIs(checkpoint['pending_escalation_takeover'], False)
            self._start_turn(board, worker, resume_checkpoint=True, record_user_entry=False)

        child_calls = ['2-1', '2-1'] if pause_child else ['2-1']
        self.assertEqual(calls, ['2-2', '3-1', *child_calls, '3-1'])
        entries = teams.list_ledger_entries(self.sid)
        upgrade, delegated, returned = [entry['meta'] for entry in entries if entry['entry_kind'] == 'handoff']
        self.assertEqual((upgrade['from_mention'], upgrade['to_mention']), ('2-2', '3-1'))
        self.assertTrue(upgrade['escalated'])
        self.assertEqual((delegated['from_mention'], delegated['to_mention']), ('3-1', '2-1'))
        self.assertEqual(delegated['action_mode'], 'code')
        self.assertEqual((returned['from_mention'], returned['to_mention']), ('2-1', '3-1'))
        takeover, final = [
            entry['meta'] for entry in entries if entry['entry_kind'] == 'role_reply' and entry['role_id'] == '3-1'
        ]
        self.assertTrue(takeover['is_intermediate'])
        self.assertFalse(final['is_intermediate'])
        for meta in (upgrade, takeover):
            self.assertEqual((meta['action_mode'], meta['phase_label']), ('escalate', '升级总控'))
        for meta in (returned, final):
            self.assertNotIn('action_mode', meta)
            self.assertNotEqual(meta.get('phase_label'), '升级总控')
        self.assertNotIn('from_action_mode', delegated)
        self.assertNotIn('from_phase_label', delegated)

    def test_upgrade_label_only_marks_the_handoff_and_takeover_reply(self):
        self._check_upgrade_with_coder(pause_child=False)

    def test_resuming_a_delegated_role_does_not_restore_the_upgrade_label(self):
        self._check_upgrade_with_coder(pause_child=True)

    def test_upgrade_resumes_architect_and_restores_first_line_writer_history(self):
        self.cfg['single_agent_default_entry'] = False
        self.cfg['sync_auto_review'] = True
        board, repo = self._flow_fixture()

        def paused_worker(role, prompt, instruction):
            if role['id'] == '2-2':
                (repo / 'api.py').write_text('value = 1\n')
                return '<tower-delegate to="3-1" escalate="true">接口需重新设计</tower-delegate>', None
            raise orchestrator._HarnessUnavailablePause(role=role, host=role['host'], reason='待宿主恢复')

        self._start_turn(board, paused_worker, prompt='修复接口')
        checkpoint = teams.public_session_info(self.sid)['checkpoint']
        self.assertTrue(checkpoint['escalated_to_coordinator'])
        self.assertIs(checkpoint['pending_escalation_takeover'], True)
        self.assertEqual((checkpoint['dynamic_resume_role_id'], checkpoint['dynamic_hops']), ('3-1', 1))
        self.assertEqual(checkpoint['phase_label'], '升级总控')
        calls = []

        def resumed_worker(role, prompt, instruction):
            calls.append(role['id'])
            if len(calls) == 1:
                self.assertEqual((role['action_mode'], role['phase_label']), ('escalate', '升级总控'))
                self.assertIn('接口需重新设计', instruction)
                return '<tower-delegate to="2-2" mode="review">审查接口改动</tower-delegate>', None
            self.assertNotIn('action_mode', role)
            self.assertNotIn('phase_label', role)
            self.assertIn('已阻止 @2-2 审查自己在本轮的改动', instruction)
            return '已交付', None

        self._start_turn(board, resumed_worker, resume_checkpoint=True, record_user_entry=False)
        self.assertEqual(calls, ['3-1', '3-1'])
        entries = teams.list_ledger_entries(self.sid)
        self.assertEqual(sum(bool(e['meta'].get('escalated')) for e in entries), 1)
        self.assertTrue(any(e['meta'].get('self_review_blocked') for e in entries))

    def test_same_turn_retry_keeps_architect_even_when_upgrade_used_last_hop(self):
        self.cfg['single_agent_default_entry'] = False
        board, _ = self._flow_fixture()
        self.cfg['max_hops'] = 1
        teams.update_team_session_config(self.sid, self.cfg)

        def interrupted_worker(role, prompt, instruction):
            if role['id'] == '2-2':
                return '<tower-delegate to="3-1" escalate="true">接手复杂需求</tower-delegate>', None
            raise InterruptedError('本轮停止')

        self._start_turn(board, interrupted_worker, prompt='复杂需求', expected_error='本轮停止')
        self.assertEqual(teams.public_session_info(self.sid)['status'], 'stopped')
        calls = []

        def retry_worker(role, prompt, instruction):
            calls.append(role['id'])
            self.assertEqual(role['action_mode'], 'escalate')
            self.assertIn('"is_coordinator":true', prompt)
            self.assertIn('接手复杂需求', instruction)
            return '接手并完成', None

        self._start_turn(board, retry_worker, prompt='复杂需求', record_user_entry=False)
        self.assertEqual(calls, ['3-1'])
        entries = teams.list_ledger_entries(self.sid)
        self.assertEqual(sum(bool(e['meta'].get('escalated')) for e in entries), 1)
        self.assertFalse(entries[-1]['meta']['is_intermediate'])

    def test_same_turn_retry_does_not_repeat_a_completed_takeover(self):
        self.cfg['single_agent_default_entry'] = False
        board, _ = self._flow_fixture()

        def interrupted_worker(role, prompt, instruction):
            if role['id'] == '2-2':
                return '<tower-delegate to="3-1" escalate="true">接手复杂需求</tower-delegate>', None
            if role['id'] == '3-1':
                return '<tower-delegate to="2-1" mode="code">实现架构方案</tower-delegate>', None
            raise InterruptedError('子任务停止')

        self._start_turn(board, interrupted_worker, prompt='请实施这个复杂需求', expected_error='子任务停止')

        def retry_worker(role, prompt, instruction):
            self.assertEqual(role['id'], '3-1')
            self.assertIn('接手复杂需求', instruction)
            self.assertNotIn('action_mode', role)
            self.assertNotIn('phase_label', role)
            return '恢复并交付', None

        self._start_turn(board, retry_worker, prompt='请实施这个复杂需求', record_user_entry=False)
        replies = [entry['meta'] for entry in teams.list_ledger_entries(self.sid)
                   if entry['entry_kind'] == 'role_reply' and entry['role_id'] == '3-1']
        self.assertEqual([meta.get('action_mode') for meta in replies], ['escalate', None])
        self.assertEqual([meta['phase_label'] for meta in replies], ['升级总控', ''])

    def test_dynamic_research_preserves_execution_binding_and_exposes_metadata(self):
        board, _ = self._flow_fixture()
        teams.bind_worker_session(self.sid, '1-2', 'codex-worker', 'codex', 'codex-worker')
        observed = {}

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                if observed:
                    return '已汇总', None
                return '<tower-delegate to="1-2" mode="research" level="2-1">调研</tower-delegate>', None
            observed.update(teams.public_session_info(self.sid))
            self.assertIn('职级纪律（2-1）', prompt)
            return '调研完成', 'research-worker'

        custom_cfg = dict(self.cfg, research_route={
            'mode': 'custom', 'host': 'antigravity', 'harness': 'auto',
            'model': 'gemini-4-neon-medium', 'effort': 'medium',
        })
        outcome = orchestrator._run_dynamic_flow(board, self.sid, custom_cfg, self.roles['3-1'], '调研', worker_executor=worker)
        self.assertEqual(outcome, 'completed')
        workers = teams.get_team_session(self.sid)['workers']
        self.assertEqual(workers['1-2']['worker_session_id'], 'codex-worker')
        self.assertEqual(workers['1-2#research']['worker_session_id'], 'research-worker')
        self.assertEqual(observed['active_role_host'], 'antigravity')
        ledger = teams.list_ledger_entries(self.sid)
        handoff = next(entry for entry in ledger if entry['entry_kind'] == 'handoff')
        reply = next(entry for entry in ledger if entry['entry_kind'] == 'role_reply' and entry['role_id'] == '1-2')
        for meta in (observed['active_roles'][0], handoff['meta'], reply['meta']):
            self.assertEqual({key: meta[key] for key in ('role_level', 'effective_level', 'action_mode', 'phase_label')},
                             {'role_level': '1-2', 'effective_level': '2-1', 'action_mode': 'research', 'phase_label': '只读调研'})
        self.assertEqual(handoff['meta']['to_host'], 'antigravity')
        self.assertEqual(handoff['meta']['research_route_applied'], custom_cfg['research_route'])

    def test_self_review_blocked_after_actual_write_and_independent_review_allowed(self):
        self.cfg['sync_auto_review'] = True
        board, repo = self._flow_fixture()
        replies = iter((
            '<tower-delegate to="2-1" mode="code">实现</tower-delegate>'
            '<tower-delegate to="1-2" mode="code">自检</tower-delegate>'
            '<tower-delegate to="2-2" mode="review">独立审查</tower-delegate>'
            '<tower-delegate to="2-1" mode="review">自审</tower-delegate>'
            '<tower-delegate to="1-2" mode="review">审查已有代码</tower-delegate>',
            '收口',
        ))
        reviewed_by = []

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                if not instruction.startswith('实现并审查'):
                    self.assertIn('已阻止 @2-1 审查自己在本轮的改动', instruction)
                return next(replies), None
            if role['id'] == '2-1' and role['action_mode'] == 'code':
                (repo / 'app.py').write_text('value = 1\n')
            if role['action_mode'] == 'review':
                reviewed_by.append(role['id'])
                self.assertIn('评审门禁协议', prompt)
                self.assertEqual(role['permission_mode'], 'read_only')
                return '<tower-verdict status="PASS">通过</tower-verdict>', None
            return '执行完成', None

        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '实现并审查', worker_executor=worker,
        ), 'completed')
        self.assertCountEqual(reviewed_by, ['2-2', '1-2'])
        blocked = [entry for entry in teams.list_ledger_entries(self.sid) if entry['meta'].get('self_review_blocked')]
        self.assertEqual([entry['meta']['to_mention'] for entry in blocked], ['2-1'])
        self.assertEqual(blocked[0]['meta']['action_mode'], 'review')

    def test_self_review_is_blocked_before_exhausted_budget_can_pause(self):
        self.cfg['sync_auto_review'] = True
        board, repo = self._flow_fixture()
        self.cfg['max_hops'] = 1
        teams.update_team_session_config(self.sid, self.cfg)
        calls = []

        def worker(role, prompt, instruction):
            rid, mode = role['id'], role.get('action_mode')
            calls.append((rid, mode))
            if rid == '2-1':
                self.assertEqual(mode, 'code')
                (repo / 'app.py').write_text('value = 1\n')
                return '改动完成，但单测失败', None
            if '执行反馈' in instruction:
                self.assertIn('已阻止 @2-1 审查自己在本轮的改动', instruction)
                return '已记录独立审查待办', None
            return (
                '<tower-delegate to="2-1" mode="code">实现</tower-delegate>'
                '<tower-delegate to="2-1" mode="review">自审</tower-delegate>', None,
            )

        self._start_turn(board, worker, prompt='@3-1 实现并评审')
        self.assertEqual(calls, [('3-1', None), ('2-1', 'code'), ('3-1', None)])
        session = teams.public_session_info(self.sid)
        self.assertEqual((session['status'], session['hop_count']), ('idle', 1))
        blocked, = [e for e in teams.list_ledger_entries(self.sid) if e['meta'].get('self_review_blocked')]
        self.assertEqual(blocked['meta']['to_mention'], '2-1')
        self.assertEqual(session['budget_hop_count'], 1)

    def _run_parallel_review(self, light_changed_path=None):
        self.cfg['sync_auto_review'] = True
        board, repo = self._flow_fixture()
        started = threading.Barrier(2)
        changed = threading.Event()
        calls = []

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                if instruction.startswith('并行处理'):
                    return (
                        '<tower-delegate to="2-1" mode="code" scope="a.py">修改</tower-delegate>'
                        '<tower-delegate to="1-2" mode="code" scope="b.py">检查</tower-delegate>'
                        '<tower-delegate to="1-2" mode="review">审查</tower-delegate>'
                        '<tower-delegate to="2-1" mode="review">自审</tower-delegate>', None,
                    )
                return '完成', None
            if role['action_mode'] == 'review':
                calls.append(role['id'])
                return '<tower-verdict status="PASS">通过</tower-verdict>', None
            started.wait(timeout=3)
            if role['id'] == '2-1':
                (repo / 'a.py').write_text('value = 1\n')
                changed.set()
            else:
                self.assertTrue(changed.wait(timeout=3))
                if light_changed_path:
                    (repo / light_changed_path).write_text('value = 2\n')
            return '完成', None

        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '并行处理', worker_executor=worker,
        ), 'completed')
        entries = teams.list_ledger_entries(self.sid)
        attributed = {
            entry['role_id']: entry['meta']['scoped_changed_files']
            for entry in entries if entry['entry_kind'] == 'role_reply' and entry['meta'].get('parallel_batch_id')
        }
        blocked = [entry['meta']['to_mention'] for entry in entries if entry['meta'].get('self_review_blocked')]
        return calls, attributed, blocked

    def test_parallel_review_guard_attributes_changes_to_the_declared_scope(self):
        calls, attributed, blocked = self._run_parallel_review()
        self.assertEqual(calls, ['1-2'])
        self.assertEqual(attributed, {'2-1': ['a.py'], '1-2': []})
        self.assertEqual(blocked, ['2-1'])

    def test_parallel_review_guard_attributes_unclaimed_changes(self):
        calls, attributed, blocked = self._run_parallel_review('out_of_scope.py')
        self.assertEqual(calls, [])
        self.assertEqual(attributed, {'2-1': ['a.py'], '1-2': ['out_of_scope.py']})
        self.assertEqual(blocked, ['1-2', '2-1'])

    def test_ops_writer_cannot_review_in_the_same_delegation_batch(self):
        self.cfg['sync_auto_review'] = True
        board, repo = self._flow_fixture()
        reviewed_by = []

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                if instruction.startswith('排障并审查'):
                    return (
                        '<tower-delegate to="2-1" mode="ops" effort="high">排障</tower-delegate>'
                        '<tower-delegate to="2-1" mode="review">自审</tower-delegate>'
                        '<tower-delegate to="2-2" mode="review">独立审查</tower-delegate>', None,
                    )
                self.assertIn('已阻止 @2-1 审查自己在本轮的改动', instruction)
                return '完成', None
            if role['action_mode'] == 'ops':
                self.assertEqual(role['permission_mode'], 'standard')
                (repo / 'a.py').write_text('value = 1\n')
                return '完成排障', None
            reviewed_by.append(role['id'])
            return '<tower-verdict status="PASS">通过</tower-verdict>', None

        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '排障并审查', worker_executor=worker,
        ), 'completed')
        self.assertEqual(reviewed_by, ['2-2'])

    def test_resume_recovers_unclaimed_changes_in_older_parallel_replies(self):
        board, _ = self._flow_fixture()
        turn_start_seq = teams.append_ledger_entry(self.sid, 'user', '并行修改')
        for scope in ('a.py', 'b.py'):
            teams.append_ledger_entry(self.sid, 'handoff', '处理', role_id='3-1',
                                      meta={'parallel_batch_id': 'old-batch', 'scope_paths': [scope]})
        for role_id, scope, changed_files in (
            ('2-1', 'a.py', ['b.py']),
            ('1-2', 'b.py', ['out_of_scope.py']),
        ):
            teams.append_ledger_entry(self.sid, 'role_reply', '处理完成', role_id=role_id, meta={
                'parallel_batch_id': 'old-batch', 'scope_paths': [scope], 'permission_mode': 'write',
                'changed_files': changed_files, 'scoped_changed_files': [],
            })
        reviewed_by = []

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                self.assertIn('已阻止 @1-2 审查自己在本轮的改动', instruction)
                return '完成', None
            reviewed_by.append(role['id'])
            return '<tower-verdict status="PASS">通过</tower-verdict>', None

        frame = {
            'blocked_role': self.roles['1-2'],
            'blocked_routing_meta': {'action_mode': 'review'},
            'remaining_delegations': [(self.roles['2-1'], '独立审查', False, None, False, None, {}, {'action_mode': 'review'})],
        }
        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '继续', turn_start_seq=turn_start_seq,
            resume_frame=frame, worker_executor=worker,
        ), 'completed')
        self.assertEqual(reviewed_by, ['2-1'])

    def test_paused_research_keeps_routing_and_writer_history_when_resumed(self):
        self.cfg['sync_auto_review'] = True
        board, repo = self._flow_fixture()
        turn_start_seq = teams.append_ledger_entry(self.sid, 'user', '实现并验证')

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                return (
                    '<tower-delegate to="2-1" mode="ops" effort="high" parallel="false">排障</tower-delegate>'
                    '<tower-delegate to="1-2" mode="research" level="2-1">调研</tower-delegate>'
                    '<tower-delegate to="2-1" mode="review">自审</tower-delegate>', None,
                )
            if role['action_mode'] == 'ops':
                self.assertEqual(role['permission_mode'], 'standard')
                (repo / 'a.py').write_text('value = 1\n')
                return '完成排障', None
            raise orchestrator._HarnessUnavailablePause(role=role, host=role['host'], reason='待宿主恢复')

        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '实现并验证', turn_start_seq=turn_start_seq,
            worker_executor=worker,
        ), 'paused_checkpoint')
        checkpoint = teams.public_session_info(self.sid)['checkpoint']
        self.assertEqual(checkpoint['routing_meta'], {'level': '2-1', 'action_mode': 'research'})
        remaining = checkpoint['dynamic_remaining_delegations']
        self.assertEqual(remaining[0]['routing_meta'], {'action_mode': 'review'})

        def resumed_worker(role, prompt, instruction):
            if role['id'] == '3-1':
                self.assertIn('已阻止 @2-1 审查自己在本轮的改动', instruction)
                return '完成', None
            self.assertEqual((role['host'], role['effective_level'], role['action_mode']),
                             ('codex', '2-1', 'research'))
            self.assertNotIn('worker_binding_role_id', role)
            return '完成调研', 'research-worker'

        remaining_item = remaining[0]
        frame = {
            'blocked_role': self.roles['1-2'],
            'blocked_brief': checkpoint['pending_instruction'],
            'blocked_routing_meta': checkpoint['routing_meta'],
            'remaining_delegations': [(
                self.roles[remaining_item['role_id']], remaining_item['brief'], False, None,
                False, None, {}, remaining_item['routing_meta'],
            )],
            'hops': checkpoint['dynamic_hops'],
            'handoff_logged': True,
        }
        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '继续', turn_start_seq=turn_start_seq,
            resume_frame=frame, worker_executor=resumed_worker,
        ), 'completed')

    def test_pipeline_handoffs_include_upstream_level_in_both_directions(self):
        board, _ = self._flow_fixture()
        pipeline = dict(self.cfg, mode='pipeline', max_revisions=1, roles=[
            self.roles['2-1'], dict(self.roles['2-2'], review_gate=True),
        ])
        verdicts = iter(('REVISE', 'PASS'))

        def worker(role, prompt, instruction):
            if role['id'] == '2-2':
                return f'<tower-verdict status="{next(verdicts)}">审查结论</tower-verdict>', None
            return '完成实现', None

        self.assertEqual(orchestrator._run_pipeline_flow(
            board, self.sid, pipeline, '实现并审查', worker_executor=worker,
        ), 'completed')
        handoffs = [entry['meta'] for entry in teams.list_ledger_entries(self.sid) if entry['entry_kind'] == 'handoff']
        self.assertEqual([(meta['from_role_level'], meta['role_level']) for meta in handoffs],
                         [('2-1', '2-2'), ('2-2', '2-1'), ('2-1', '2-2')])

    def test_is_acceptance_query_status_example_and_diagnostic_cases(self):
        positive_queries = (
            '当前llm_wiki 2.5版本是否已经生效了',
            '还是没懂，你给我举个实例',
            '你给我举个例子',
            '你再看看这个会话显示待人工裁决，但是我没看到弹窗之类的让我裁决',
        )
        action_requests = (
            '帮我部署并确认是否已经生效',
            '看下这个 bug 并修复掉',
            '你给我举个例子并把代码改好',
            '新建个md文档，写入到文档里',
        )
        for prompt in positive_queries:
            self.assertTrue(teams.is_acceptance_query(prompt), prompt)
            self.assertEqual(teams.extract_user_acceptance_items(prompt), [], prompt)
        for prompt in action_requests:
            self.assertFalse(teams.is_acceptance_query(prompt), prompt)

    def test_goal_items_survive_closed_gate_boundaries(self):
        teams.upsert_acceptance_items(self.sid, ['必须覆盖基础回归'], turn_start_seq=3)
        item, = teams.list_acceptance_items(self.sid)
        teams.apply_gate_acceptance_updates(self.sid, [{
            'item_key': item['item_key'], 'status': 'passed', 'evidence': 'test_ok',
        }], verified_tree_sha='tree', verified_seq=4)
        teams.upsert_acceptance_items(self.sid, [item['text']], turn_start_seq=12)
        updated, = teams.list_acceptance_items(self.sid)
        self.assertEqual((updated['item_key'], updated['status'], updated['evidence']),
                         (item['item_key'], 'passed', 'test_ok'))
        self.assertEqual((updated['verified_tree_sha'], updated['verified_seq']), ('tree', 4))

        # 2) last_closed_gate_boundary detects both PASS and ACCEPTED, and honors before_seq
        self.assertEqual(teams.last_closed_gate_boundary(self.sid), (0, 0.0))
        teams.append_ledger_entry(self.sid, 'gate', 'REJECT', meta={'gate_verdict': 'REJECT'})
        self.assertEqual(teams.last_closed_gate_boundary(self.sid), (0, 0.0))
        pass_seq = teams.append_ledger_entry(self.sid, 'gate', 'PASS', meta={'gate_verdict': 'PASS'})
        b_seq, b_ts = teams.last_closed_gate_boundary(self.sid)
        self.assertEqual(b_seq, pass_seq)
        self.assertGreater(b_ts, 0.0)
        accept_seq = teams.append_ledger_entry(self.sid, 'gate', 'ACCEPTED', meta={'gate_verdict': 'ACCEPTED'})
        self.assertEqual(teams.last_closed_gate_boundary(self.sid)[0], accept_seq)
        self.assertEqual(teams.last_closed_gate_boundary(self.sid, before_seq=accept_seq)[0], pass_seq)

        # 3) Pure helper filter_active_turn_acceptance_items + format_acceptance_block(active_items=...)
        sample_items = [
            {'id': 1, 'item_key': 'k1', 'text': '历史已关闭项', 'source': 'user', 'required': True,
             'status': 'pending', 'origin_turn_seq': 4, 'created_at': 100.0},
            {'id': 2, 'item_key': 'k2', 'text': '重提延续项', 'source': 'user', 'required': True,
             'status': 'pending', 'origin_turn_seq': 12, 'created_at': 105.0},
            {'id': 3, 'item_key': 'k3', 'text': '时间戳兜底旧项', 'source': 'user', 'required': True,
             'status': 'failed', 'origin_turn_seq': 0, 'created_at': 150.0},
            {'id': 4, 'item_key': 'k4', 'text': '本轮新增项', 'source': 'user', 'required': True,
             'status': 'pending', 'origin_turn_seq': 15, 'created_at': 300.0},
        ]
        # Gate bypass does not change the active goals
        self.assertEqual(
            [it['item_key'] for it in teams.filter_active_turn_acceptance_items(
                sample_items, turn_start_seq=15, turn_started_at=250.0, pure_query=True,
                last_closed_seq=10, last_closed_at=200.0,
            )],
            ['k1', 'k2', 'k3', 'k4'],
        )
        # New user turns preserve earlier unverified goals
        self.assertEqual(
            [it['item_key'] for it in teams.filter_active_turn_acceptance_items(
                sample_items, turn_start_seq=15, turn_started_at=250.0, substantive_new_goal=True,
                last_closed_seq=10, last_closed_at=200.0,
            )],
            ['k1', 'k2', 'k3', 'k4'],
        )
        # Unclosed / continuation keeps all items
        self.assertEqual(
            [it['item_key'] for it in teams.filter_active_turn_acceptance_items(
                sample_items, turn_start_seq=15, turn_started_at=250.0, substantive_new_goal=False,
                last_closed_seq=10, last_closed_at=200.0,
            )],
            ['k1', 'k2', 'k3', 'k4'],
        )
        self.assertEqual(teams.format_acceptance_block(self.sid, active_items=[]), '')
        block = teams.format_acceptance_block(self.sid, active_items=[updated])
        self.assertIn(updated['text'], block)
        self.assertNotIn('历史已关闭项', block)

    def test_tiered_v8_migrates_both_factory_roles_and_legacy_sessions_selectively(self):
        teams.reset_seed_catalog()
        for custom_triage, custom_arch in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(custom_triage=custom_triage, custom_arch=custom_arch):
                v7_preset = teams.validate_team_config(self.cfg)
                triage = next(r for r in v7_preset['roles'] if r['id'] == '2-2')
                arch = next(r for r in v7_preset['roles'] if r['id'] == '3-1')
                triage['prompt'] = teams._TIERED_DEV_V7_FACTORY_TRIAGE_PROMPT + (' 自定义首接v7' if custom_triage else '')
                arch['prompt'] = teams._TIERED_DEV_V7_FACTORY_ARCHITECT_PROMPT + (' 自定义总控v7' if custom_arch else '')
                saved_triage, saved_arch = triage['prompt'], arch['prompt']

                conn = teams._open_db(write=True)
                try:
                    with conn:
                        conn.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_v8'")
                        conn.execute("UPDATE team_presets SET spec_json=?, updated_at=1 WHERE preset_id='tiered-dev'",
                                     (json.dumps(v7_preset),))
                    teams.ensure_seeded()
                    row = conn.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
                    teams.ensure_seeded()
                    self.assertEqual(
                        conn.execute("SELECT * FROM team_presets WHERE preset_id='tiered-dev'").fetchone(), row,
                    )
                    self.assertIsNotNone(conn.execute("SELECT 1 FROM team_meta WHERE key='seed_tiered_dev_v8'").fetchone())
                finally:
                    conn.close()

                migrated = {r['id']: r['prompt'] for r in json.loads(row['spec_json'])['roles']}
                self.assertEqual(migrated['2-2'], saved_triage if custom_triage else self.roles['2-2']['prompt'])
                self.assertEqual(migrated['3-1'], saved_arch if custom_arch else self.roles['3-1']['prompt'])
                self.assertEqual(row['updated_at'] == 1, custom_triage and custom_arch)

        teams.reset_seed_catalog()
        for custom_triage, custom_arch in ((False, False), (True, False), (False, True)):
            with self.subTest(session_custom=(custom_triage, custom_arch)):
                legacy = teams.validate_team_config(self.cfg)
                triage = next(r for r in legacy['roles'] if r['id'] == '2-2')
                arch = next(r for r in legacy['roles'] if r['id'] == '3-1')
                triage['prompt'] = teams._TIERED_DEV_V7_FACTORY_TRIAGE_PROMPT + (' 会话首接v7' if custom_triage else '')
                arch['prompt'] = teams._TIERED_DEV_V7_FACTORY_ARCHITECT_PROMPT + (' 会话总控v7' if custom_arch else '')
                self._store_legacy_config(legacy)
                resolved = {r['id']: r['prompt'] for r in teams.get_team_session(self.sid)['config']['roles']}
                self.assertEqual(resolved['2-2'], triage['prompt'] if custom_triage else self.roles['2-2']['prompt'])
                self.assertEqual(resolved['3-1'], arch['prompt'] if custom_arch else self.roles['3-1']['prompt'])

    def test_tiered_v9_migrates_factory_prompts_and_only_fills_missing_route(self):
        teams.reset_seed_catalog()
        marker = 'seed_tiered_dev_v9'
        custom_route = {'mode': 'custom', 'host': 'codex', 'harness': 'cli', 'model': 'custom-model', 'effort': ''}
        for version, custom in ((6, False), (7, False), (8, False), (8, True)):
            with self.subTest(version=version, custom=custom):
                legacy = teams.validate_team_config(self.cfg)
                legacy.pop('research_route')
                if custom:
                    legacy['research_route'] = custom_route
                expected_prompts = {}
                for role in legacy['roles']:
                    rid = role['id']
                    previous = teams._TIERED_DEV_PRE_V9_FACTORY_PROMPTS.get(rid)
                    if not previous:
                        continue
                    role['prompt'] = previous[0 if rid == 'qa' else version - 6]
                    if custom:
                        role['prompt'] += ' 用户自定义'
                    expected_prompts[rid] = role['prompt'] if custom else self.roles[rid]['prompt']
                self._store_preset_before_migration(legacy, (marker,))
                self._store_legacy_config(legacy)
                stored = teams.load_catalog()['presets'][0]
                resolved = teams.get_team_session(self.sid)['config']
                for config in (stored, resolved):
                    self.assertEqual(config['research_route'], custom_route if custom else self.cfg['research_route'])
                    self.assertEqual(
                        {role['id']: role['prompt'] for role in config['roles'] if role['id'] in expected_prompts},
                        expected_prompts,
                    )
                self.assertEqual(teams.load_catalog()['presets'][0], stored)
        self.assertNotIn('<tower-spec>', teams._TIERED_DEV_V8_FACTORY_ARCHITECT_PROMPT)

    def test_tiered_v10_upgrades_factory_roles_without_replacing_custom_roles(self):
        teams.reset_seed_catalog()
        legacy = teams.validate_team_config(self.cfg)
        legacy_prompts = teams._TIERED_DEV_V9_FACTORY_PROMPTS
        prompts = {'2-2': legacy_prompts['2-2'], '3-1': legacy_prompts['3-1'] + ' 自定义职责'}
        for role in legacy['roles']:
            if role['id'] in prompts:
                role['prompt'] = prompts[role['id']]
        self._store_preset_before_migration(legacy, ('seed_tiered_dev_v10',))
        self._store_legacy_config(legacy)
        for config in (teams.load_catalog()['presets'][0], teams.get_team_session(self.sid)['config']):
            updated = {role['id']: role['prompt'] for role in config['roles']}
            self.assertEqual(updated['2-2'], self.roles['2-2']['prompt'])
            self.assertEqual(updated['3-1'], prompts['3-1'])

    def test_tiered_research_role_migration_upgrades_legacy_default_and_preserves_custom(self):
        teams.reset_seed_catalog()
        marker = 'seed_tiered_dev_research_role_v1'
        custom_route = {'mode': 'custom', 'host': 'codex', 'harness': 'cli', 'model': 'custom-model', 'effort': 'high'}
        for custom in (False, True):
            with self.subTest(custom=custom):
                legacy = teams.validate_team_config(self.cfg)
                legacy['research_route'] = custom_route if custom else dict(teams._LEGACY_TIERED_DEV_RESEARCH_ROUTE)
                self._store_preset_before_migration(legacy, (marker,))
                self._store_legacy_config(legacy)
                stored = teams.load_catalog()['presets'][0]
                resolved = teams.get_team_session(self.sid)['config']
                expected_route = custom_route if custom else teams.TIERED_DEV_DEFAULT_RESEARCH_ROUTE
                self.assertEqual(stored['research_route'], expected_route)
                self.assertEqual(resolved['research_route'], expected_route)
                # Idempotent on second ensure_seeded call.
                teams.ensure_seeded()
                self.assertEqual(teams.load_catalog()['presets'][0]['research_route'], expected_route)

    def test_extract_and_strip_spec_and_control_tag_stripping(self):
        self.assertEqual(teams.extract_and_strip_spec(None), ('', ''))
        self.assertEqual(teams.extract_and_strip_spec(''), ('', ''))
        self.assertEqual(teams.extract_and_strip_spec('普通正文\n\n\n保留原文'), ('', '普通正文\n\n\n保留原文'))

        raw = (
            '开场分析\n\n'
            '<TOWER-SPEC scope="a">\n旧契约\n</tower-spec>\n\n\n'
            '<tower-spec>\n最终边界：tatai/core/teams.py\n红线：保持幂等\n</tower-spec>\n\n'
            '<tower-spec>   </tower-spec>\n\n\n'
            '收口结论'
        )
        spec, cleaned = teams.extract_and_strip_spec(raw)
        self.assertEqual(spec, '最终边界：tatai/core/teams.py\n红线：保持幂等')
        self.assertEqual(cleaned, '开场分析\n\n收口结论')

        long_body = 'x' * (teams._SPEC_LIMIT + 50)
        long_spec, long_cleaned = teams.extract_and_strip_spec(f'前文\n<tower-spec>{long_body}</tower-spec>\n后文')
        self.assertEqual(len(long_spec), teams._SPEC_LIMIT)
        self.assertTrue(long_spec.endswith('…'))
        self.assertEqual(long_cleaned, '前文\n\n后文')

        mixed = (
            '正文<tower-acceptance><item key="k1">验收</item></tower-acceptance>'
            '<tower-spec>契约块</tower-spec>尾部'
        )
        self.assertEqual(teams.strip_acceptance_tags(mixed), '正文尾部')
        self.assertEqual(teams.clean_display_reply(mixed), '正文尾部')

    def test_oversized_json_spec_retains_all_wave_contract_structure(self):
        payload = dict(essence='说明' * 3000,
                       slices=[dict(scope=['src/a.py'], verify_cmd='test first'),
                               dict(scope=['src/b.py'], verify_cmd='test second')],
                       remaining_waves=['second'], return_to_coordinator=True)
        spec, cleaned = teams.extract_and_strip_spec('前文<tower-spec>' + json.dumps(payload) + '</tower-spec>后文')
        result = json.loads(spec)
        for key in ('slices', 'remaining_waves', 'return_to_coordinator'):
            self.assertEqual(result[key], payload[key])
        self.assertLessEqual(len(spec), teams._SPEC_LIMIT)
        self.assertNotIn('tower-spec', cleaned)
        text, _ = teams.extract_and_strip_spec('<tower-spec>' + 'x' * 4500 + '</tower-spec>')
        self.assertEqual(len(text), teams._SPEC_LIMIT)
        self.assertTrue(text.endswith('…'))

    def test_latest_turn_spec_scoping_and_delta_skips_spec(self):
        self.assertEqual(teams.latest_turn_spec('missing-session'), '')
        teams.enable_team_session(self.sid, self.cfg)
        self.assertEqual(teams.latest_turn_spec(self.sid), '')

        s1 = teams.append_ledger_entry(self.sid, 'spec', '  契约一  ')
        u1 = teams.append_ledger_entry(self.sid, 'user', '用户需求一')
        s2 = teams.append_ledger_entry(self.sid, 'spec', '\n契约二\n')
        r1 = teams.append_ledger_entry(self.sid, 'role_reply', '编码回执', role_id='2-1')

        self.assertEqual(teams.latest_turn_spec(self.sid), '契约二')
        self.assertEqual(teams.latest_turn_spec(self.sid, after_seq=0), '契约二')
        self.assertEqual(teams.latest_turn_spec(self.sid, after_seq=s1), '契约二')
        self.assertEqual(teams.latest_turn_spec(self.sid, after_seq=s2), '契约二')
        self.assertEqual(teams.latest_turn_spec(self.sid, after_seq=r1), '')
        self.assertGreater(u1, s1)

        entries = teams.list_ledger_entries(self.sid)
        delta = teams._summarize_delta_entries(entries)
        self.assertIn('用户需求一', delta)
        self.assertIn('编码回执', delta)
        self.assertNotIn('契约一', delta)
        self.assertNotIn('契约二', delta)

    def test_top_level_architect_enforces_delegate_only_guardrail(self):
        import cli_turn_runner

        board, repo = self._flow_fixture()
        seen = []

        # Default independent entry and rollback entry both retain direct write capability
        self._start_turn(board, lambda role, fp, _ins: (seen.append((role['id'], bool(role.get('coordinator_delegate_only')))) or ('小修完成', 'w-22')), prompt='修一下文案')
        self.assertEqual(seen, [('2-2', False)])
        seen.clear()
        self.cfg['single_agent_default_entry'] = False
        teams.update_team_session_config(self.sid, self.cfg)
        self._start_turn(board, lambda role, fp, _ins: (seen.append((role['id'], bool(role.get('coordinator_delegate_only')))) or ('小修完成', 'w-22')), prompt='修一下文案')
        self.assertEqual(seen, [('2-2', False)])

        seen.clear()

        def worker(role, full_prompt, _instruction):
            seen.append((role['id'], role.get('permission_mode'), bool(role.get('coordinator_delegate_only')), full_prompt))
            if role['id'] == '3-1' and sum(1 for item in seen if item[0] == '3-1') == 1:
                return ('<tower-delegate to="2-1" mode="code">实现修复</tower-delegate>', 'w-31')
            return ('已完成', f"w-{role['id']}")

        self._start_turn(board, worker, prompt='@3-1 你来完成这个任务')
        self.assertEqual([(r, pm, d) for r, pm, d, _ in seen], [
            ('3-1', 'write', True),
            ('2-1', 'write', False),
            ('3-1', 'write', True),
        ])
        self.assertIn('严禁亲自修改源码', seen[0][3])

        # CliTurnRunner physically denies Write/Edit/git commit/ssh for delegate-only coordinator
        responses = []
        runner = cli_turn_runner.CliTurnRunner(
            'claude',
            root_session_id='w-31',
            cwd=str(repo),
            command=['/bin/claude'],
            env={},
            target_native_id='n-31',
            clean_prompt='@3-1 你来完成这个任务',
            read_only=True,
            read_only_shell=True,
            read_only_shell_denied_message=cli_turn_runner.COORDINATOR_DELEGATE_ONLY_DENIED,
        )
        runner._send_control_response = lambda req_id, body: responses.append((req_id, body))
        for idx, (tool, inp) in enumerate([
            ('Read', {'file_path': 'a.py'}),
            ('Bash', {'command': 'git status'}),
            ('Write', {'file_path': 'a.py', 'content': 'x'}),
            ('Edit', {'file_path': 'a.py', 'old_string': 'a', 'new_string': 'b'}),
            ('Bash', {'command': 'git commit -m test'}),
            ('Bash', {'command': 'ssh prod ls'}),
        ]):
            runner._handle_can_use_tool(f'r{idx}', {'tool_name': tool, 'input': inp})
        self.assertEqual(responses[0][1]['behavior'], 'allow')
        self.assertEqual(responses[1][1]['behavior'], 'allow')
        for denied_idx in (2, 3, 4, 5):
            self.assertEqual(responses[denied_idx][1]['behavior'], 'deny')
            self.assertEqual(responses[denied_idx][1]['message'], cli_turn_runner.COORDINATOR_DELEGATE_ONLY_DENIED)


class QuotaPoolDelegationTests(unittest.TestCase):
    def test_generic_code_quota_routing_preserves_entry_review_and_steward(self):
        scarce = dict(id='custom-scarce', mention='custom-scarce', name='Scarce', level='2-2',
                      host='antigravity', model='gemini-4-neon', permission_mode='write', enabled=True)
        junior = dict(id='custom-junior', mention='custom-junior', name='Junior', level='1-2',
                      host='codex', model='aiden_gw/aiu-gpt-6.1-sol', permission_mode='write', enabled=True)
        senior = dict(junior, id='custom-senior', mention='custom-senior', level='2-1')
        cfg = dict(mode='dynamic', roles=[scarce, junior, senior], entry_role='custom-scarce')
        with patch.object(teams, '_company_delegation_allowed', return_value=True):
            def route(action, **routing):
                item = (scarce, '实现模块', False, None, False, None, {}, dict(action_mode=action, **routing))
                return orchestrator._route_dynamic_delegation(item, 'lead', scarce['id'], team_cfg=cfg)
            routed = route('code')
            self.assertEqual(routed['id'], senior['id'])
            self.assertEqual(routed['quota_routed_from'], scarce['id'])
            self.assertEqual(route('review')['id'], scarce['id'])
            self.assertEqual(route('code', handoff_steward=True)['id'], scarce['id'])
            self.assertEqual(route('code', escalate=True)['id'], scarce['id'])
            self.assertEqual(teams.entry_role_id(cfg), scarce['id'])
            self.assertEqual(orchestrator._route_dynamic_delegation(
                (scarce, '实现', False, None, False, None, {}, dict(action_mode='code')),
                scarce['id'], scarce['id'], team_cfg=cfg)['id'], scarce['id'])
            with patch.object(teams, '_company_delegation_allowed', return_value=False):
                self.assertEqual(route('code')['id'], scarce['id'])


if __name__ == '__main__':
    unittest.main()
