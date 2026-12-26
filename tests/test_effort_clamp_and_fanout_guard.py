"""Tests for @2-1 medium default, transparent effort clamping, rework escalation,
parallel fanout balance & straggler metrics, and Aiden degradation visibility."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_server_bridge
import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, team_orchestrator, teams
from tatai.web import handler as web_handler


class _IsolatedGovernanceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.patches = [
            patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None),
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
            patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
        ]
        for p in self.patches:
            p.start()
        app_server_bridge.clear_aiden_model_cooldowns()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.cfg = teams.validate_team_config(teams.tiered_dev_preset())
        self.roles = {r['id']: r for r in teams.active_roles(self.cfg)}

    def tearDown(self):
        self.board.server_close()
        app_server_bridge.clear_aiden_model_cooldowns()
        for p in reversed(self.patches):
            p.stop()
        teams._invalidate_cache()
        self.tmp.cleanup()


class TieredDevV11MigrationTests(_IsolatedGovernanceTestCase):
    def test_v1_baseline_unchanged_and_default_catalog_matches_tiered_preset(self):
        v1 = teams._tiered_dev_v1_preset()
        v1_role = next(r for r in v1['roles'] if r['id'] == '2-1')
        self.assertEqual(v1_role['effort'], 'high')

        current = teams.validate_team_config(teams.tiered_dev_preset())
        cur_role = next(r for r in current['roles'] if r['id'] == '2-1')
        self.assertEqual(cur_role['effort'], 'medium')

        shipped = teams.load_default_team_catalog()
        # The bundled private ladder intentionally prefers Aiden for workers;
        # the migration factory remains the original official-channel baseline.
        expected = json.loads(json.dumps(current))
        for role in expected['roles']:
            if role['id'] in {'2-1', '1-2', 'operator', 'qa'}:
                local_model = 'gpt-6.1-terra' if role['id'] == 'operator' else 'gpt-6.2-sol'
                role.update(model='aiden_gw/' + ('gpt-6.1-terra' if role['id'] == 'operator' else 'gpt-6.1-sol'),
                            model_provider='aiden_gw', codex_profile='',
                            fallback_channels=[dict(model=local_model, model_provider='', codex_profile='', effort='medium')])
        operator = next(r for r in expected['roles'] if r['id'] == 'operator')
        operator.update(model='gpt-6.1-terra', model_provider='', codex_profile='',
                        fallback_channels=[dict(model='aiden_gw/gpt-6.1-terra', model_provider='aiden_gw', codex_profile='', effort='medium')])
        for role in expected['roles']:
            if role['id'] in {'2-1', '1-2'}:
                role['prompt'] += ('远程 SSH、查库或读日志须合并为 1–2 次批量脚本一次拉齐，'
                                   '严禁逐条发零散命令或用终端做时间换算。')
        self.assertEqual(shipped['presets'][0], expected)

    def test_seed_tiered_dev_v11_non_destructively_migrates_only_factory_codex_high(self):
        cases = (
            ('default_sol_high', {'host': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high',
                                  'prompt': '保留自定义职责', 'harness': 'app', 'enabled': False}, 'medium'),
            ('default_empty_model_high', {'host': 'codex', 'model': '', 'effort': 'high'}, 'medium'),
            ('custom_model_high', {'host': 'codex', 'model': 'gpt-6.2-mini', 'effort': 'high'}, 'high'),
            ('custom_host_high', {'host': 'claude', 'model': 'opus', 'effort': 'high'}, 'high'),
            ('custom_effort_xhigh', {'host': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'xhigh'}, 'xhigh'),
            ('custom_effort_low', {'host': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'low'}, 'low'),
        )
        for label, overrides, expected_effort in cases:
            with self.subTest(label=label):
                teams.reset_seed_catalog()
                preset = teams.validate_team_config(teams.tiered_dev_preset())
                role_21 = next(r for r in preset['roles'] if r['id'] == '2-1')
                role_21.update(overrides)
                expected_prompt = role_21['prompt']
                expected_harness = role_21['harness']
                expected_enabled = role_21['enabled']
                conn = teams._open_db(write=True)
                try:
                    with conn:
                        conn.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_v11'")
                        conn.execute(
                            "UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'",
                            (json.dumps(preset, ensure_ascii=False),),
                        )
                finally:
                    conn.close()
                teams._invalidate_cache()
                teams.ensure_seeded()
                migrated = next(p for p in teams.load_catalog()['presets'] if p['id'] == 'tiered-dev')
                m21 = next(r for r in migrated['roles'] if r['id'] == '2-1')
                self.assertEqual(m21['effort'], expected_effort)
                self.assertEqual(m21['prompt'], expected_prompt)
                self.assertEqual(m21['harness'], expected_harness)
                self.assertEqual(m21['enabled'], expected_enabled)

    def test_legacy_session_inherits_2_1_medium_without_falsely_recording_high_override(self):
        sid = 'legacy-21-medium-sid'
        teams.reset_seed_catalog()
        legacy = teams.validate_team_config(teams.tiered_dev_preset())
        role_21 = next(r for r in legacy['roles'] if r['id'] == '2-1')
        role_21['effort'] = 'high'
        role_21['prompt'] = '自定义 2-1 提示词'
        teams.enable_team_session(sid, legacy)
        # Strip _session_overrides to simulate pre-override legacy session row
        conn = teams._open_db(write=True)
        try:
            with conn:
                conn.execute(
                    "UPDATE team_sessions SET config_json=? WHERE root_session_id=?",
                    (json.dumps(legacy, ensure_ascii=False), sid),
                )
        finally:
            conn.close()
        teams._invalidate_cache()
        resolved = teams.get_team_session(sid)['config']
        r21 = next(r for r in resolved['roles'] if r['id'] == '2-1')
        self.assertEqual(r21['effort'], 'medium')
        self.assertEqual(r21['prompt'], '自定义 2-1 提示词')

        # Custom model + high IS preserved as user override
        legacy_custom = teams.validate_team_config(teams.tiered_dev_preset())
        c21 = next(r for r in legacy_custom['roles'] if r['id'] == '2-1')
        c21.update(model='gpt-6.2-custom', effort='high')
        conn = teams._open_db(write=True)
        try:
            with conn:
                conn.execute(
                    "UPDATE team_sessions SET config_json=? WHERE root_session_id=?",
                    (json.dumps(legacy_custom, ensure_ascii=False), sid),
                )
        finally:
            conn.close()
        teams._invalidate_cache()
        resolved_custom = teams.get_team_session(sid)['config']
        rc21 = next(r for r in resolved_custom['roles'] if r['id'] == '2-1')
        self.assertEqual((rc21['model'], rc21['effort']), ('gpt-6.2-custom', 'high'))


class DelegationProtocolEffortReasonTests(_IsolatedGovernanceTestCase):
    def test_parse_effort_reason_truncation_and_checkpoint_round_trip(self):
        long_reason = '  并发锁   ' + ('甲' * 100)
        text = (
            f'<tower-delegate to="2-1" mode="code" effort="high" effort_reason="{long_reason}" '
            'scope="src/a.py">实现核心模块</tower-delegate>'
        )
        v4 = teams.parse_delegations_v4(text, self.cfg['roles'])
        self.assertEqual(len(v4), 1)
        routing = v4[0][7]
        self.assertIn('effort_reason', routing)
        self.assertLessEqual(len(routing['effort_reason']), 80)
        self.assertTrue(routing['effort_reason'].startswith('并发锁 甲'))

        serialized = team_orchestrator._serialize_delegation_item(v4[0])
        self.assertEqual(serialized['routing_meta']['effort_reason'], routing['effort_reason'])
        norm = team_orchestrator._normalize_routing_meta(serialized['routing_meta'])
        self.assertEqual(norm['effort_reason'], routing['effort_reason'])

    def test_prompts_advertise_low_medium_high_and_fanout_balance(self):
        for rid in ('2-2', '3-1'):
            prompt, _ = teams.build_worker_prompt_with_delta(
                'sid-prompt-check', self.cfg, self.roles[rid], '任务',
                allow_delegation=True, is_coordinator=True,
            )
            self.assertIn('effort="low|medium|high"', prompt)
            self.assertIn('low≈1-2m', prompt)
            self.assertIn('effort_reason', prompt)
            self.assertIn('防木桶', prompt)

        daily = teams.validate_team_config(teams.daily_dev_preset())
        lead = next(r for r in daily['roles'] if r['id'] == 'lead')
        daily_prompt, _ = teams.build_worker_prompt_with_delta(
            'sid-daily-check', daily, lead, '任务',
            allow_delegation=True, is_coordinator=True,
        )
        self.assertIn('effort="low|medium|high"', daily_prompt)
        self.assertIn('low≈1-2m / medium≈3-4m / high≈9m', daily_prompt)
        self.assertIn('木桶', daily_prompt)


class TransparentEffortClampAndReworkEscalationTests(_IsolatedGovernanceTestCase):
    def _item(self, role_id, brief, *, effort=None, verify=None, scope=None, mode='code',
              level=None, effort_reason=None, auto_chained_from=None):
        pmeta = {'scope': list(scope)} if scope else {}
        routing = {}
        if mode:
            routing['action_mode'] = mode
        if level:
            routing['level'] = level
        if effort_reason:
            routing['effort_reason'] = effort_reason
        if auto_chained_from:
            routing['auto_chained_from'] = auto_chained_from
        return (self.roles[role_id], brief, False, effort, False, verify, pmeta, routing)

    def test_transparent_clamp_without_evidence_and_routine_ops_clamp_to_low(self):
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None):
            # 1. First-round 2-1:code with high/xhigh/max and no evidence -> clamped to medium
            for req_effort in ('high', 'xhigh', 'max'):
                with self.subTest(req_effort=req_effort):
                    routed = team_orchestrator._route_dynamic_delegation(
                        self._item('2-1', '实现普通列表排序', effort=req_effort, scope=['src/list.py']),
                        '3-1', '2-2', team_cfg=self.cfg,
                    )
                    self.assertEqual(routed['effort'], 'medium')
                    self.assertEqual(routed.get('effort_clamped_from'), req_effort)
                    self.assertEqual(routed.get('effort_clamp_reason'), 'first_round_no_escalation_evidence')
                    self.assertEqual(routed.get('effective_effort_override'), 'medium')
                    meta = team_orchestrator._role_routing_metadata(routed)
                    self.assertEqual(meta['effort_clamped_from'], req_effort)
                    self.assertEqual(meta['effort_clamp_reason'], 'first_round_no_escalation_evidence')

            # 2. Routine ops on 2-1 or 1-2 with explicit high and no evidence -> clamped to low
            for rid in ('2-1', '1-2'):
                with self.subTest(ops_role=rid):
                    routed_ops = team_orchestrator._route_dynamic_delegation(
                        self._item(rid, '跑全量单测并回报结果', effort='high', mode='ops'),
                        '3-1', '2-2', team_cfg=self.cfg,
                    )
                    self.assertEqual(routed_ops['effort'], 'low')
                    self.assertEqual(routed_ops.get('effort_clamped_from'), 'high')
                    self.assertEqual(routed_ops.get('effort_clamp_reason'), 'routine_ops_clamped')
                    self.assertEqual(routed_ops.get('effective_effort_override'), 'low')

            # 3. Non-codex Antigravity role (2-2) is NEVER clamped
            routed_agy = team_orchestrator._route_dynamic_delegation(
                self._item('2-2', '代码实现', effort='high', mode='code', scope=['src/a.py']),
                '3-1', '2-2', team_cfg=self.cfg,
            )
            self.assertNotIn('effort_clamped_from', routed_agy)

    def test_all_five_escalation_evidences_allow_high(self):
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None):
            cases = (
                ('is_rework', self._item('2-1', '修 bug', effort='high', scope=['src/a.py']),
                 {'is_rework': True}),
                ('is_revision', self._item('2-1', '二次修复', effort='high', scope=['src/a.py']),
                 {'is_revision': True, 'is_rework': False}),
                ('review_revise_chain', self._item('2-1', '打回返修', effort='high', scope=['src/a.py'],
                                                   auto_chained_from='review_revise'), {}),
                ('review_action', self._item('2-1', '深度审查', effort='high', mode='review'), {}),
                ('plan_action', self._item('2-1', '制定方案', effort='high', mode='plan'), {}),
                ('high_risk_path', self._item('2-1', '改核心编排', effort='high',
                                              scope=['tatai/core/team_orchestrator.py']), {}),
                ('sensitive_path', self._item('2-1', '改鉴权', effort='high',
                                              scope=['src/auth_token.py']), {}),
                ('wide_scope_gt5', self._item('2-1', '跨多文件重构', effort='high',
                                              scope=[f'src/m{i}.py' for i in range(6)]), {}),
                ('full_verify_code', self._item('2-1', '合龙收口', effort='high',
                                                scope=['src/a.py'], verify='full'), {}),
                ('effort_reason', self._item('2-1', '复杂状态机', effort='high',
                                             scope=['src/a.py'], effort_reason='涉及锁重入与崩溃恢复'), {}),
            )
            for label, item, kwargs in cases:
                with self.subTest(label=label):
                    routed = team_orchestrator._route_dynamic_delegation(
                        item, '3-1', '2-2', team_cfg=self.cfg, **kwargs,
                    )
                    self.assertEqual(routed['effort'], 'high')
                    self.assertNotIn('effort_clamped_from', routed)

    def test_rework_auto_escalates_2_1_code_to_high_unless_explicit_low(self):
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None):
            for req_effort in (None, 'medium'):
                with self.subTest(req_effort=req_effort):
                    routed = team_orchestrator._route_dynamic_delegation(
                        self._item('2-1', '按审查意见返修核心模块', effort=req_effort,
                                   scope=['src/a.py', 'src/b.py', 'src/c.py']),
                        '3-1', '2-2', team_cfg=self.cfg, is_rework=True,
                    )
                    self.assertEqual(routed['id'], '2-1')
                    self.assertEqual(routed['effort'], 'high')
                    self.assertTrue(routed.get('rework_effort_escalated'))
                    self.assertEqual(routed.get('effective_effort_override'), 'high')
                    self.assertTrue(team_orchestrator._role_routing_metadata(routed).get('rework_effort_escalated'))

            # auto_chained_from='review_revise' also triggers auto-escalation
            routed_chain = team_orchestrator._route_dynamic_delegation(
                self._item('2-1', '自动返修', scope=['src/a.py'], auto_chained_from='review_revise'),
                '3-1', '2-2', team_cfg=self.cfg, is_rework=False,
            )
            self.assertEqual(routed_chain['effort'], 'high')
            self.assertTrue(routed_chain.get('rework_effort_escalated'))

            # Explicit effort='low' is respected and NOT auto-escalated
            routed_low = team_orchestrator._route_dynamic_delegation(
                self._item('2-1', '小改动', effort='low', scope=['src/a.py', 'src/b.py', 'src/c.py']),
                '3-1', '2-2', team_cfg=self.cfg, is_rework=True,
            )
            self.assertFalse(routed_low.get('rework_effort_escalated'))
            self.assertNotEqual(routed_low.get('effective_effort_override'), 'high')

    def test_prepare_dynamic_step_role_uses_effective_effort_override_over_raw_override(self):
        with patch.object(self.board, 'available_models', return_value=[
            {'id': 'gpt-6.2-sol', 'efforts': ['low', 'medium', 'high', 'xhigh'], 'default_effort': 'medium'},
        ]):
            # Clamped case: raw override is 'high', effective_effort_override is 'medium'
            clamped_role = dict(
                self.roles['2-1'],
                effort='medium',
                effort_clamped_from='high',
                effort_clamp_reason='first_round_no_escalation_evidence',
                effective_effort_override='medium',
            )
            step_role, codex_opts = team_orchestrator._prepare_dynamic_step_role(
                self.board, clamped_role, 'high', None,
            )
            self.assertEqual(step_role['effort'], 'medium')
            self.assertEqual(codex_opts, ('gpt-6.2-sol', 'medium'))

            # Rework auto-escalated case: raw override is None, effective_effort_override is 'high'
            escalated_role = dict(
                self.roles['2-1'],
                effort='high',
                rework_effort_escalated=True,
                effective_effort_override='high',
            )
            step_role2, codex_opts2 = team_orchestrator._prepare_dynamic_step_role(
                self.board, escalated_role, None, lambda *_a: ('ok', None),
            )
            self.assertEqual(step_role2['effort'], 'high')
            self.assertEqual(codex_opts2, ('gpt-6.2-sol', 'high'))

    def test_format_delegation_feedback_includes_transparent_effort_notes(self):
        clamped_role = dict(
            self.roles['2-1'],
            effort='medium',
            effort_clamped_from='high',
            effort_clamp_reason='first_round_no_escalation_evidence',
            effective_effort_override='medium',
        )
        fb_clamp = team_orchestrator._format_delegation_feedback(
            clamped_role, {'clean_reply': '完成实现', 'verdict': None, 'changed_files': [], 'reply_meta': {}},
        )
        self.assertIn('[档位说明：本步按 medium 透明执行，如需深化请返工或附 effort_reason]', fb_clamp)

        fanout_role = dict(
            self.roles['2-1'],
            effort='medium',
            effort_clamped_from='high',
            effort_clamp_reason='parallel_fanout_balance',
            effective_effort_override='medium',
        )
        fb_fanout = team_orchestrator._format_delegation_feedback(
            fanout_role, {'clean_reply': '完成实现', 'verdict': None, 'changed_files': [], 'reply_meta': {}},
        )
        self.assertIn('木桶', fb_fanout)
        self.assertIn('medium', fb_fanout)

        rework_role = dict(
            self.roles['2-1'],
            effort='high',
            rework_effort_escalated=True,
            effective_effort_override='high',
        )
        fb_rework = team_orchestrator._format_delegation_feedback(
            rework_role, {'clean_reply': '返修通过', 'verdict': None, 'changed_files': [], 'reply_meta': {}},
        )
        self.assertIn('[档位说明：返工自动升档 high 兜底]', fb_rework)

    def test_end_to_end_dynamic_flow_transparently_clamps_without_rejecting_coordinator(self):
        sid = 'e2e-clamp-flow'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(sid, cfg, virtual_root=True)
        self.board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        seen = []
        coord_instructions = []

        def fake_worker(role, _prompt, instruction):
            seen.append((role['id'], role.get('effort'), role.get('effort_clamped_from')))
            if role['id'] == '3-1':
                coord_instructions.append(instruction)
                if len(coord_instructions) == 1:
                    return '<tower-delegate to="2-1" mode="code" effort="high" scope="src/simple.py">实现简单工具</tower-delegate>', 'c1'
                return '全部完成', 'c1'
            return '已完成简单工具实现', 'w21'

        with patch.object(self.board, 'available_models', return_value=[
            {'id': 'gpt-6.2-sol', 'efforts': ['low', 'medium', 'high'], 'default_effort': 'medium'},
        ]):
            status = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, self.roles['3-1'], '实现简单工具',
                user_goal='实现简单工具', turn_start_seq=0, turn_user_text='实现简单工具',
                worker_executor=fake_worker, stop_event=Event(),
            )
        self.assertEqual(status, 'completed')
        self.assertEqual(seen[1], ('2-1', 'medium', 'high'))
        self.assertIn('[档位说明：本步按 medium 透明执行，如需深化请返工或附 effort_reason]', coord_instructions[1])
        entries = teams.list_ledger_entries(sid)
        handoff = next(e for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') == '2-1')
        reply = next(e for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == '2-1')
        self.assertEqual(handoff['meta'].get('effective_effort'), 'medium')
        self.assertEqual(handoff['meta'].get('effort_clamped_from'), 'high')
        self.assertEqual(handoff['meta'].get('effort_clamp_reason'), 'first_round_no_escalation_evidence')
        self.assertEqual(reply['meta'].get('effective_effort'), 'medium')
        self.assertEqual(reply['meta'].get('effort_clamped_from'), 'high')


class ParallelFanoutBalanceAndStragglerTests(_IsolatedGovernanceTestCase):
    def _batch_pair(self, role_id, brief, *, effort=None, scope=None, mode='code',
                    effort_reason=None, verify=None, is_rework=False):
        pmeta = {'scope': list(scope)} if scope else {}
        routing = {'action_mode': mode}
        if effort_reason:
            routing['effort_reason'] = effort_reason
        item = (self.roles[role_id], brief, False, effort, False, verify, pmeta, routing)
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None):
            routed = team_orchestrator._route_dynamic_delegation(
                item, '3-1', '2-2', team_cfg=self.cfg, is_rework=is_rework,
            )
        return item, routed

    def test_rebalance_clamps_mixed_high_without_strong_evidence_and_preserves_strong_evidence(self):
        # Fast medium slice + high slice allowed only via wide scope (>5 non-high-risk files) -> clamped!
        it_fast, r_fast = self._batch_pair('2-1', '片 A', scope=['src/a.py'])
        it_wide, r_wide = self._batch_pair(
            '2-1', '片 B', effort='high', scope=[f'src/b{i}.py' for i in range(6)],
        )
        self.assertEqual(r_wide['effort'], 'high')
        out = team_orchestrator._rebalance_parallel_batch_efforts([it_fast, it_wide], [r_fast, r_wide])
        self.assertEqual(out[0]['effort'], 'medium')
        self.assertEqual(out[1]['effort'], 'medium')
        self.assertEqual(out[1]['effort_clamped_from'], 'high')
        self.assertEqual(out[1]['effort_clamp_reason'], 'parallel_fanout_balance')
        self.assertEqual(out[1]['effective_effort_override'], 'medium')

        # Strong evidence (effort_reason / high-risk file / is_rework) is preserved even in mixed batch
        for label, pair in (
            ('effort_reason', self._batch_pair(
                '2-1', '片 C', effort='high', scope=['src/c.py'], effort_reason='状态机核心并发')),
            ('high_risk_file', self._batch_pair(
                '2-1', '片 D', effort='high', scope=['tatai/core/team_orchestrator.py'])),
            ('is_rework', self._batch_pair(
                '2-1', '片 E', effort='high', scope=['src/e.py'], is_rework=True)),
        ):
            with self.subTest(strong=label):
                it_s, r_s = pair
                out_s = team_orchestrator._rebalance_parallel_batch_efforts([it_fast, it_s], [r_fast, r_s])
                self.assertEqual(out_s[1]['effort'], 'high')
                self.assertNotIn('effort_clamp_reason', out_s[1])

        # Homogeneous all-high batch is NOT clamped
        it_w2, r_w2 = self._batch_pair(
            '2-1', '片 F', effort='high', scope=[f'src/f{i}.py' for i in range(6)],
        )
        out_all_high = team_orchestrator._rebalance_parallel_batch_efforts([it_wide, it_w2], [r_wide, r_w2])
        self.assertEqual([r['effort'] for r in out_all_high], ['high', 'high'])

        # Antigravity 2-2 review at high alongside Codex 1-2 ops at low is NOT clamped
        it_rev, r_rev = self._batch_pair('2-2', '独立审查', mode='review')
        it_ops, r_ops = self._batch_pair('1-2', '跑全量单测', mode='ops')
        out_mixed_host = team_orchestrator._rebalance_parallel_batch_efforts([it_rev, it_ops], [r_rev, r_ops])
        self.assertEqual(out_mixed_host[0]['effort'], 'high')
        self.assertNotIn('effort_clamp_reason', out_mixed_host[0])

    def test_parallel_batch_settlement_records_straggler_ms_and_emits_alert_when_over_120s(self):
        sid = 'parallel-straggler-sid'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(sid, cfg, virtual_root=True)
        self.board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        coord_instructions = []
        orig_exec = team_orchestrator._execute_role_step

        def fake_worker(role, _prompt, instruction):
            if role['id'] == '3-1':
                coord_instructions.append(instruction)
                if len(coord_instructions) == 1:
                    return (
                        '<tower-delegate to="2-1" mode="code" slice="fast" scope="src/a.py">快片</tower-delegate>'
                        '<tower-delegate to="2-1" mode="code" slice="slow" scope="src/b.py">慢片</tower-delegate>',
                        'c-strag',
                    )
                return '已完成汇总', 'c-strag'
            return f'完成 {instruction}', f"w-{instruction}"

        def wrapped_exec(*args, **kwargs):
            res = orig_exec(*args, **kwargs)
            slabel = kwargs.get('slice_label')
            if slabel == 'fast':
                res['reply_meta']['turn_metrics'] = {'duration_ms': 20_000}
            elif slabel == 'slow':
                res['reply_meta']['turn_metrics'] = {'duration_ms': 170_000}
            return res

        with patch.object(team_orchestrator, '_execute_role_step', side_effect=wrapped_exec):
            status = team_orchestrator._run_dynamic_flow(
                self.board, sid, cfg, self.roles['3-1'], '并发执行两片',
                user_goal='并发执行两片', turn_start_seq=0, turn_user_text='并发执行两片',
                worker_executor=fake_worker, stop_event=Event(),
            )
        self.assertEqual(status, 'completed')
        self.assertIn('木桶等待', coord_instructions[1])
        self.assertIn('150.0s', coord_instructions[1])

        replies = [
            e['meta'] for e in teams.list_ledger_entries(sid)
            if e['entry_kind'] == 'role_reply' and e['role_id'] == '2-1'
        ]
        self.assertEqual(len(replies), 2)
        for meta in replies:
            self.assertEqual(meta.get('batch_straggler_ms'), 150_000)
            bm = meta.get('parallel_batch_metrics') or {}
            self.assertEqual(bm.get('batch_min_ms'), 20_000)
            self.assertEqual(bm.get('batch_max_ms'), 170_000)
            self.assertTrue(bm.get('batch_straggler_alert'))


class AidenRecoveryEntryTests(_IsolatedGovernanceTestCase):
    def test_checkpoint_resume_and_design_reply_reconcile_before_execution(self):
        class ReachedRecovery(Exception):
            pass
        for resume, kind in ((True, 'harness_unavailable'), (False, 'design_confirm')):
            with self.subTest(resume=resume):
                sid = 'aiden-entry-' + kind
                teams.enable_team_session(sid, self.cfg, virtual_root=True)
                teams.update_team_state(sid, status='paused_checkpoint',
                    checkpoint=dict(kind=kind, checkpoint_id='cp', design_coordinator_role_id='3-1'))
                try:
                    with patch.object(team_orchestrator, '_cancel_async_code_review'), \
                         patch.object(teams, 'classify_design_confirm_reply', return_value='approve') as classify, \
                         patch.object(team_orchestrator, '_reconcile_session_aiden_recovery_for_new_turn',
                                      side_effect=ReachedRecovery) as reconcile:
                        with self.assertRaises(ReachedRecovery):
                            team_orchestrator.start_team_turn(self.board, sid, resume_checkpoint=resume,
                                                              prompt='' if resume else '同意方案')
                        reconcile.assert_called_once_with(sid)
                        if not resume:
                            classify.assert_called_once()
                finally:
                    with team_orchestrator._active_runs_lock:
                        team_orchestrator._active_stop_events.pop(sid, None)
                        team_orchestrator._active_runs.pop(sid, None)

    def test_startup_recovers_stale_locks_and_skips_active_session(self):
        for sid in ('stale', 'active'):
            teams.enable_team_session(sid, self.cfg, virtual_root=True)
            teams.update_team_state(sid, status='idle', aiden_degraded_channels=['aiden_codex'],
                aiden_degraded_models=['aiden_gw/gpt-6.1-sol'], aiden_degraded_reason='offline',
                aiden_degraded_channel_at={'aiden_codex': 100.0},
                aiden_degraded_model_at={'aiden_gw/gpt-6.1-sol': 100.0})
        with patch.object(team_orchestrator, 'is_team_run_active', side_effect=lambda sid: sid == 'active'), \
             patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=0.0), \
             patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
             patch.object(app_server_bridge, 'resolve_aiden_model_availability', return_value={'available': True}) as probe, \
             patch.object(app_server_bridge, 'record_aiden_recovery'), \
             patch.object(team_orchestrator, 'persist_observed') as persist:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        probe.assert_called_once_with('aiden_gw/gpt-6.1-sol', ensure_running=False)
        self.assertEqual(teams.get_team_session('stale')['state']['aiden_degraded_channels'], [])
        self.assertEqual(teams.get_team_session('active')['state']['aiden_degraded_channels'], ['aiden_codex'])
        persist.assert_called_once_with(self.board)


class AidenDegradationVisibilityAndPreflightNoticeTests(_IsolatedGovernanceTestCase):
    def test_serialize_team_session_exposes_aiden_degradation_in_full_and_slim_modes(self):
        sid = 'aiden-vis-sid'
        teams.enable_team_session(sid, self.cfg, virtual_root=True)
        teams.update_team_state(
            sid,
            aiden_degraded_channels=['aiden_codex'],
            aiden_degraded_models=['aiden_gw/gpt-6.1-sol'],
            aiden_degraded_reason='gateway_quota_low',
        )
        for slim in (False, True):
            with self.subTest(slim=slim):
                pub = teams.public_session_info(sid, slim=slim)
                self.assertEqual(pub['aiden_degraded_channels'], ['aiden_codex'])
                self.assertEqual(pub['aiden_degraded_models'], ['aiden_gw/gpt-6.1-sol'])
                self.assertEqual(pub['aiden_degraded_reason'], 'gateway_quota_low')

    def test_preflight_degradation_records_reason_and_appends_one_shot_system_notice(self):
        sid = 'aiden-preflight-once-sid'
        teams.enable_team_session(sid, self.cfg, virtual_root=True)
        routed = {
            'id': '1-2',
            'aiden_unavailable_reason': 'quota_exhausted',
            'aiden_fallback_from': 'aiden_gw/gpt-6.1-sol',
            'aiden_route_tier': 'official',
        }
        # First call records state + writes exactly one system ledger entry
        team_orchestrator._record_preflight_aiden_codex_degradation(sid, routed)
        # Repeated calls must NOT spam duplicate system notices
        team_orchestrator._record_preflight_aiden_codex_degradation(sid, routed)
        team_orchestrator._record_preflight_aiden_codex_degradation(sid, routed)

        pub = teams.public_session_info(sid, slim=True)
        self.assertEqual(pub['aiden_degraded_channels'], ['aiden_codex'])
        self.assertEqual(pub['aiden_degraded_models'], ['aiden_gw/gpt-6.1-sol'])
        self.assertEqual(pub['aiden_degraded_reason'], 'quota_exhausted')

        notices = [
            e for e in teams.list_ledger_entries(sid)
            if e['entry_kind'] == 'system'
            and (e.get('meta') or {}).get('kind') == 'aiden_codex_preflight_fallback'
        ]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['meta'], {
            'kind': 'aiden_codex_preflight_fallback',
            'reason': 'quota_exhausted',
            'channel': 'aiden_codex',
        })

        # After passive recovery unlocks aiden_codex, state clears reason & flag
        with patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=time.time() + 100.0), \
             patch.object(app_server_bridge, 'is_aiden_model_in_cooldown', return_value=False):
            unlocked = team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(sid)
        self.assertIn('aiden_codex', unlocked['unlocked_channels'])
        pub_after = teams.public_session_info(sid, slim=True)
        self.assertEqual(pub_after['aiden_degraded_channels'], [])
        self.assertIsNone(pub_after['aiden_degraded_reason'])


if __name__ == '__main__':
    unittest.main()
