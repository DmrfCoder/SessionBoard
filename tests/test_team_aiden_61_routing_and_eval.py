"""Unit tests for Plan A Aiden 6.1 routing, worker fallback, session rotation, and health eval."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import app_server_bridge
import confirmation_gate
import eval_team_health
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import async_code_review, board as core_board
from tatai.core import final_gate, team_orchestrator, teams
from tatai.web import handler as web_handler


class _IsolatedAidenTestCase(unittest.TestCase):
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
        with team_orchestrator._quota_lock:
            team_orchestrator._quota_exhausted_until.clear()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self):
        self.board.server_close()
        app_server_bridge.clear_aiden_model_cooldowns()
        with team_orchestrator._quota_lock:
            team_orchestrator._quota_exhausted_until.clear()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()


class AidenBoundaryRecoveryTests(_IsolatedAidenTestCase):
    SOL = 'aiden_gw/gpt-6.1-sol'
    TERRA = 'aiden_gw/gpt-6.1-terra'

    def seed(self, *, models=None, channel='aiden_codex', reason='aiden_gw_unavailable'):
        sid = 'boundary-recovery'
        teams.enable_team_session(sid, teams.tiered_dev_preset(), virtual_root=True)
        teams.update_team_state(sid, aiden_degraded_channels=[channel],
            aiden_degraded_models=list(models if models is not None else [self.SOL]),
            aiden_degraded_channel_at={channel: 100.0},
            aiden_degraded_model_at={m: 100.0 for m in (models if models is not None else [self.SOL])},
            aiden_degraded_reason=reason)
        return sid

    def state(self, sid):
        return teams.get_team_session(sid)['state']

    def test_sticky_skip_preserves_original_failure_and_timestamps(self):
        sid = self.seed()
        team_orchestrator._mark_session_aiden_degraded(sid, channel='aiden_codex',
            model=self.SOL, reason='session_degraded', at=200.0)
        st = self.state(sid)
        self.assertEqual(st['aiden_degraded_channel_at'], {'aiden_codex': 100.0})
        self.assertEqual(st['aiden_degraded_model_at'], {self.SOL: 100.0})
        self.assertEqual(st['aiden_degraded_reason'], 'aiden_gw_unavailable')
        targets = [dict(model=self.SOL), dict(model='gpt-6.2-sol')]
        with patch.object(app_server_bridge, 'resolve_aiden_model_availability',
                          return_value=dict(available=True, reason='available')), \
             patch.object(team_orchestrator, '_mark_session_aiden_degraded') as mark:
            role, index, reason = team_orchestrator._resolve_explicit_aiden_role(
                sid, dict(id='1-2', mention='1-2'), targets)
            mark.assert_not_called()
        self.assertEqual((index, reason), (1, 'session_degraded'))
        self.assertEqual(role['aiden_fallback_from'], self.SOL)
        self.assertEqual(role['aiden_route_tier'], 'official')
        with patch.object(teams, 'append_ledger_entry') as ledger:
            team_orchestrator._record_explicit_aiden_fallback(self.board, sid, role, self.SOL, reason)
        self.assertIn('本轮已降级', ledger.call_args.args[2])
        self.assertNotIn('网关暂不可用', ledger.call_args.args[2])
        self.assertEqual(ledger.call_args.kwargs['meta']['kind'], 'aiden_model_fallback')

    def test_restart_without_peer_evidence_probes_and_records_recovery(self):
        sid = self.seed()
        with patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=0.0), \
             patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
             patch.object(app_server_bridge, 'resolve_aiden_model_availability', return_value={'available': True}) as probe, \
             patch.object(app_server_bridge, 'record_aiden_recovery') as record:
            result = team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(sid)
        self.assertEqual(result, dict(unlocked_channels=['aiden_codex'], unlocked_models=[self.SOL]))
        probe.assert_called_once_with(self.SOL, ensure_running=False)
        record.assert_any_call(model=self.SOL, reason='probe')
        record.assert_any_call(channel='aiden_codex', reason='probe')
        self.assertIsNone(self.state(sid)['aiden_degraded_reason'])

    def test_unavailable_quota_policy_and_cooldown_never_probe_unlock(self):
        for reason, cooldown, available, should_probe in (
            ('aiden_gw_unavailable', False, False, True), ('low_quota', False, False, True),
            ('offline', True, True, False), ('409 Conflict 隐私合规', False, True, False),
            ('privacy rejection', False, True, False), ('compliance', False, True, False),
        ):
            with self.subTest(reason=reason, cooldown=cooldown):
                sid = self.seed(reason=reason)
                with patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=0.0), \
                     patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
                     patch.object(app_server_bridge, 'is_aiden_model_in_cooldown', return_value=cooldown), \
                     patch.object(app_server_bridge, 'resolve_aiden_model_availability',
                                  return_value={'available': available, 'reason': reason}) as probe, \
                     patch.object(app_server_bridge, 'record_aiden_recovery') as record:
                    result = team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(sid)
                self.assertEqual(result, dict(unlocked_channels=[], unlocked_models=[]))
                self.assertEqual(probe.called, should_probe)
                record.assert_not_called()
                self.assertEqual(self.state(sid)['aiden_degraded_models'], [self.SOL])

    def test_recovered_model_unlocks_channel_without_unlocking_cooling_peer(self):
        sid = self.seed(models=[self.SOL, self.TERRA])
        with patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=0.0), \
             patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
             patch.object(app_server_bridge, 'is_aiden_model_in_cooldown', side_effect=lambda m: m == self.TERRA), \
             patch.object(app_server_bridge, 'resolve_aiden_model_availability', return_value={'available': True}) as probe, \
             patch.object(app_server_bridge, 'record_aiden_recovery'):
            result = team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(sid)
        self.assertEqual(result['unlocked_channels'], ['aiden_codex'])
        self.assertEqual(result['unlocked_models'], [self.SOL])
        probe.assert_called_once_with(self.SOL, ensure_running=False)
        self.assertEqual(self.state(sid)['aiden_degraded_models'], [self.TERRA])
        self.assertEqual(self.state(sid)['aiden_degraded_model_at'], {self.TERRA: 100.0})

    def test_excluded_model_fallback_keeps_recovered_channel_and_original_failure(self):
        sid = self.seed(models=[self.SOL, self.TERRA])
        with patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=0.0), \
             patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
             patch.object(app_server_bridge, 'is_aiden_model_in_cooldown', side_effect=lambda m: m == self.TERRA), \
             patch.object(app_server_bridge, 'resolve_aiden_model_availability', return_value={'available': True}), \
             patch.object(app_server_bridge, 'record_aiden_recovery'):
            team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(sid)
        before = self.state(sid)
        targets = [dict(model=self.TERRA), dict(model='gpt-6.1-terra')]
        with patch.object(app_server_bridge, 'resolve_aiden_model_availability',
                          return_value=dict(available=False, reason='excluded')) as probe, \
             patch.object(team_orchestrator, '_mark_session_aiden_degraded',
                          wraps=team_orchestrator._mark_session_aiden_degraded) as mark:
            role, index, reason = team_orchestrator._resolve_explicit_aiden_role(
                sid, dict(id='operator', mention='operator'), targets)
            probe.assert_called_once_with(self.TERRA, exclude_models={self.TERRA})
            mark.assert_not_called()
        self.assertEqual((index, reason), (1, 'excluded'))
        self.assertEqual(role['aiden_fallback_from'], self.TERRA)
        self.assertEqual(role['aiden_route_tier'], 'official')
        after = self.state(sid)
        for key in ('aiden_degraded_channels', 'aiden_degraded_models',
                    'aiden_degraded_channel_at', 'aiden_degraded_model_at', 'aiden_degraded_reason'):
            self.assertEqual(after[key], before[key])
        with patch.object(teams, 'append_ledger_entry') as ledger:
            team_orchestrator._record_explicit_aiden_fallback(self.board, sid, role, self.TERRA, reason)
        self.assertIn('本轮已降级', ledger.call_args.args[2])
        self.assertNotIn('网关暂不可用', ledger.call_args.args[2])
        self.assertEqual(ledger.call_args.kwargs['meta']['reason'], 'excluded')
        with patch.object(app_server_bridge, 'resolve_aiden_model_availability',
                          return_value=dict(available=True, reason='available', model=self.SOL)):
            healthy, index, reason = team_orchestrator._resolve_explicit_aiden_role(
                sid, dict(id='2-1'), [dict(model=self.SOL), dict(model='gpt-6.2-sol')])
        self.assertEqual(index, 0)
        self.assertEqual(healthy['aiden_route_tier'], 'aiden_primary')

    def test_excluded_mark_does_not_refresh_locked_items_or_failure(self):
        sid = self.seed(models=[self.TERRA])
        team_orchestrator._mark_session_aiden_degraded(sid, channel='aiden_codex',
            model=self.TERRA, reason='excluded', at=200.0)
        st = self.state(sid)
        self.assertEqual(st['aiden_degraded_channel_at'], {'aiden_codex': 100.0})
        self.assertEqual(st['aiden_degraded_model_at'], {self.TERRA: 100.0})
        self.assertEqual(st['aiden_degraded_reason'], 'aiden_gw_unavailable')

    def test_channel_recovery_probes_healthy_config_peer_when_only_locked_model_is_cooling(self):
        for available, cooldown in ((True, False), (False, False), (True, True)):
            with self.subTest(available=available, peer_cooldown=cooldown):
                sid = self.seed(models=[self.TERRA])
                cfg = teams.get_team_session(sid)['config']
                cfg['roles'][0].update(model=self.SOL, model_provider='aiden_gw')
                cfg['roles'][1].update(model='', model_provider='aiden_gw')
                teams.update_team_session_config(sid, cfg)
                with patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=0.0), \
                     patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
                     patch.object(app_server_bridge, 'is_aiden_model_in_cooldown',
                                  side_effect=lambda m: m == self.TERRA or cooldown), \
                     patch.object(app_server_bridge, 'resolve_aiden_model_availability',
                                  return_value={'available': available}) as probe, \
                     patch.object(app_server_bridge, 'resolve_aiden_61_route') as default_probe, \
                     patch.object(app_server_bridge, 'record_aiden_recovery') as record:
                    result = team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(sid)
                default_probe.assert_not_called()
                if cooldown:
                    probe.assert_not_called()
                else:
                    probe.assert_called_once_with(self.SOL, ensure_running=False)
                self.assertEqual(result['unlocked_models'], [])
                self.assertEqual(self.state(sid)['aiden_degraded_models'], [self.TERRA])
                self.assertEqual(self.state(sid)['aiden_degraded_model_at'], {self.TERRA: 100.0})
                if available and not cooldown:
                    self.assertEqual(result['unlocked_channels'], ['aiden_codex'])
                    record.assert_any_call(model=self.SOL, reason='probe')
                    record.assert_any_call(channel='aiden_codex', reason='probe')
                else:
                    self.assertEqual(result['unlocked_channels'], [])
                    record.assert_not_called()

    def test_unconfigured_gateway_does_not_probe(self):
        sid = self.seed()
        with patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=0.0), \
             patch.object(app_server_bridge, 'resolve_aiden_model_availability') as probe:
            result = team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(sid)
        probe.assert_not_called()
        self.assertFalse(result['unlocked_channels'])

    def test_pure_codex_channel_uses_explicit_model_or_default_route(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                sid = self.seed(models=[])
                cfg = teams.get_team_session(sid)['config']
                if explicit:
                    cfg['roles'][0]['model'] = self.TERRA
                    teams.update_team_session_config(sid, cfg)
                with patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=0.0), \
                     patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
                     patch.object(app_server_bridge, 'resolve_aiden_model_availability', return_value={'available': True}) as model_probe, \
                     patch.object(app_server_bridge, 'resolve_aiden_61_route', return_value={'provider': 'aiden_gw'}) as route_probe, \
                     patch.object(app_server_bridge, 'record_aiden_recovery'):
                    result = team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(sid)
                self.assertEqual(result['unlocked_channels'], ['aiden_codex'])
                if explicit:
                    model_probe.assert_called_once_with(self.TERRA, ensure_running=False)
                    route_probe.assert_not_called()
                else:
                    route_probe.assert_called_once_with(ensure_running=False)

    def test_gemini_channel_probe_respects_cooldown_and_liveness(self):
        for cooldown, available in ((False, True), (True, True), (False, False)):
            with self.subTest(cooldown=cooldown, available=available):
                sid = self.seed(models=[], channel='aiden_gemini')
                with patch.object(app_server_bridge, 'get_aiden_last_recovery_at', return_value=0.0), \
                     patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
                     patch.object(app_server_bridge, 'is_aiden_model_in_cooldown', return_value=cooldown), \
                     patch.object(app_server_bridge, 'resolve_aiden_gemini_route', return_value={'available': available}) as probe, \
                     patch.object(app_server_bridge, 'record_aiden_recovery'):
                    result = team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(sid)
                self.assertEqual(bool(result['unlocked_channels']), available and not cooldown)
                if cooldown:
                    probe.assert_not_called()
                else:
                    probe.assert_called_once_with(ensure_running=False)


class PlanADynamicRoutingTests(_IsolatedAidenTestCase):
    def test_no_aiden_gateway_leaves_all_roles_untouched(self):
        cfg = teams.tiered_dev_preset()
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None):
            for role_id, action, brief, is_rev in (
                ('1-2', 'ops', '跑全量单测并回报结果', False),
                ('1-2', 'code', '修改一个小文案', False),
                ('1-2', 'code', '按 review 修改', True),
                ('qa', 'ops', '执行端到端验证', False),
                ('2-1', 'code', '实现核心架构模块', False),
            ):
                item = (roles[role_id], brief, False, None, False, None, {}, {'action_mode': action})
                routed = team_orchestrator._route_dynamic_delegation(
                    item, '3-1', '2-2', team_cfg=cfg, is_revision=is_rev,
                )
                self.assertEqual(routed['model'], 'gpt-6.2-sol')
                self.assertNotIn('aiden_route_tier', routed)
                self.assertNotIn('aiden_fallback_from', routed)
                self.assertNotIn('aiden_61_rework_escalated', routed)

    def test_aiden_gateway_healthy_routes_1_2_and_qa_preserves_ops_low_and_never_touches_2_1_or_custom(self):
        cfg = teams.tiered_dev_preset()
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value=frozenset({'gpt-6.1-sol', 'team-gpt-6.1'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0):
            # 1-2:ops routine keeps effort='low' AND routes to aiden_gw/gpt-6.1-sol
            routed_ops = team_orchestrator._route_dynamic_delegation(
                (roles['1-2'], '跑全量单测并回报结果', False, None, False, None, {}, {'action_mode': 'ops'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=False,
            )
            self.assertEqual(routed_ops['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(routed_ops['effort'], 'low')
            self.assertEqual(routed_ops.get('ops_effort_optimized'), 'low')
            self.assertEqual(routed_ops.get('aiden_route_tier'), 'aiden_primary')

            # 1-2:code first round routes to aiden_gw/gpt-6.1-sol
            routed_code = team_orchestrator._route_dynamic_delegation(
                (roles['1-2'], '补充单元测试', False, None, False, None, {}, {'action_mode': 'code'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=False,
            )
            self.assertEqual(routed_code['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(routed_code.get('aiden_route_tier'), 'aiden_primary')

            # @qa routes to aiden_gw/gpt-6.1-sol
            routed_qa = team_orchestrator._route_dynamic_delegation(
                (roles['qa'], '验收真机页面与接口', False, None, False, None, {}, {'action_mode': 'ops'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=False,
            )
            self.assertEqual(routed_qa['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(routed_qa.get('aiden_route_tier'), 'aiden_primary')

            # Rework escalation safety valve: 1-2:code with explicit is_rework=True stays on gpt-6.2-sol
            routed_rework = team_orchestrator._route_dynamic_delegation(
                (roles['1-2'], '按 Review 意见返修', False, None, False, None, {}, {'action_mode': 'code'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=True, is_rework=True,
            )
            self.assertEqual(routed_rework['model'], 'gpt-6.2-sol')
            self.assertTrue(routed_rework.get('aiden_61_rework_escalated'))
            self.assertNotIn('aiden_route_tier', routed_rework)

            # Plan A narrowing: prior ops or another independent slice (is_revision=True, is_rework=False)
            # MUST stay on aiden_gw/gpt-6.1-sol instead of falsely escalating to gpt-6.2-sol
            routed_new_slice = team_orchestrator._route_dynamic_delegation(
                (roles['1-2'], '实现 Slice F 离线契约测试', False, None, False, None, {}, {'action_mode': 'code'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=True, is_rework=False,
            )
            self.assertEqual(routed_new_slice['model'], 'aiden_gw/gpt-6.1-sol')
            self.assertEqual(routed_new_slice.get('aiden_route_tier'), 'aiden_primary')
            self.assertFalse(routed_new_slice.get('aiden_61_rework_escalated'))

            # _has_active_review_revise tracks unresolved REVISE vs PASS cleanly
            self.assertFalse(team_orchestrator._has_active_review_revise({}))
            self.assertFalse(team_orchestrator._has_active_review_revise({'s1': {'verdict': 'PASS'}}))
            self.assertTrue(team_orchestrator._has_active_review_revise({
                's1': {'verdict': 'PASS'},
                's2': {'verdict': 'REVISE'},
            }))

            # 2-1:code NEVER routed to Aiden 6.1 (stays gpt-6.2-sol, default effort=medium)
            routed_21 = team_orchestrator._route_dynamic_delegation(
                (roles['2-1'], '实现后端调度模块', False, None, False, None, {}, {'action_mode': 'code'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=False,
            )
            self.assertEqual(routed_21['id'], '2-1')
            self.assertEqual(routed_21['model'], 'gpt-6.2-sol')
            self.assertEqual(routed_21['effort'], 'medium')
            self.assertNotIn('aiden_route_tier', routed_21)

            # 2-1:code with explicit effort_reason or rework stays on gpt-6.2-sol at effort=high
            routed_21_high = team_orchestrator._route_dynamic_delegation(
                (roles['2-1'], '实现并发状态机核心模块', False, 'high', False, None, {}, {
                    'action_mode': 'code', 'effort_reason': '核心并发状态机防死锁',
                }),
                '3-1', '2-2', team_cfg=cfg, is_revision=False,
            )
            self.assertEqual(routed_21_high['id'], '2-1')
            self.assertEqual(routed_21_high['model'], 'gpt-6.2-sol')
            self.assertEqual(routed_21_high['effort'], 'high')
            self.assertNotIn('effort_clamped_from', routed_21_high)
            self.assertNotIn('aiden_route_tier', routed_21_high)

            # User-customized model on 1-2 is NEVER overridden
            custom_role = dict(roles['1-2'], model='gpt-6.2-mini')
            routed_custom = team_orchestrator._route_dynamic_delegation(
                (custom_role, '跑单测', False, None, False, None, {}, {'action_mode': 'ops'}),
                '3-1', '2-2', team_cfg=cfg, is_revision=False,
            )
            self.assertEqual(routed_custom['model'], 'gpt-6.2-mini')
            self.assertNotIn('aiden_route_tier', routed_custom)

    def test_role_routing_metadata_persists_aiden_fields(self):
        meta = team_orchestrator._role_routing_metadata({
            'level': '1-2',
            'action_mode': 'code',
            'aiden_route_tier': 'aiden_fallback',
            'aiden_fallback_from': 'aiden_gw/gpt-6.1-sol',
            'aiden_61_rework_escalated': True,
        })
        self.assertEqual(meta['aiden_route_tier'], 'aiden_fallback')
        self.assertEqual(meta['aiden_fallback_from'], 'aiden_gw/gpt-6.1-sol')
        self.assertTrue(meta['aiden_61_rework_escalated'])


class CodexModelNormalizationAndLaunchTests(_IsolatedAidenTestCase):
    def test_normalize_codex_model_effort_preserves_aiden_gw_models(self):
        with patch.object(
            self.board, 'available_models',
            return_value=[{'id': 'gpt-6.2-sol', 'efforts': ['low', 'medium', 'high'], 'default_effort': 'medium'}],
        ):
            m1, e1 = team_orchestrator._normalize_codex_model_effort(self.board, 'aiden_gw/gpt-6.1-sol', 'low')
            self.assertEqual((m1, e1), ('aiden_gw/gpt-6.1-sol', 'low'))

            m2, e2 = team_orchestrator._normalize_codex_model_effort(self.board, 'aiden_gw/team-gpt-6.1', 'high')
            self.assertEqual((m2, e2), ('aiden_gw/team-gpt-6.1', 'high'))

            m3, e3 = team_orchestrator._normalize_codex_model_effort(self.board, 'aiden_gw/gpt-6.1-sol', 'invalid')
            self.assertEqual((m3, e3), ('aiden_gw/gpt-6.1-sol', 'medium'))

            m4, e4 = team_orchestrator._normalize_codex_model_effort(self.board, 'aiden_gw/gpt-6.1-sol', None)
            self.assertEqual((m4, e4), ('aiden_gw/gpt-6.1-sol', 'medium'))

            # Non-aiden unknown model still normalized to None
            m5, _ = team_orchestrator._normalize_codex_model_effort(self.board, 'nonexistent-model', 'high')
            self.assertIsNone(m5)

    def test_launch_codex_worker_forces_cli_and_records_app_model(self):
        root_sid = 'aiden-launch-cli'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        role = dict(
            next(r for r in teams.active_roles(cfg) if r['id'] == '1-2'),
            model='aiden_gw/gpt-6.1-sol',
            effort='low',
            harness='app',
        )
        fake_bridge = MagicMock()
        fake_bridge.thread_ready.wait.return_value = True
        fake_bridge.start_error = None
        fake_bridge.task_id = 'codex-aiden-thread-1'

        with patch.object(self.board, 'available_models', return_value=[{'id': 'gpt-6.2-sol', 'efforts': ['low', 'medium', 'high']}]), \
             patch.object(team_orchestrator, 'codex_project_for', return_value=None), \
             patch.object(team_orchestrator, 'AppServerBridge', return_value=fake_bridge) as mock_bridge_cls, \
             patch.object(team_orchestrator, 'check_native_harness_ready') as mock_native:
            worker_sid, _, actual_harness = team_orchestrator._launch_or_resume_codex_worker(
                self.board, root_sid, role, str(self.workspace), '执行任务', '执行任务', [], None,
            )
        self.assertEqual(worker_sid, 'codex-aiden-thread-1')
        self.assertEqual(actual_harness, 'cli')
        mock_native.assert_not_called()
        self.assertEqual(mock_bridge_cls.call_args.kwargs['model'], 'aiden_gw/gpt-6.1-sol')
        bound = teams.get_team_session(root_sid)['workers']['1-2']
        self.assertEqual(bound['app_model'], 'aiden_gw/gpt-6.1-sol')


class AidenWorkerRuntimeFallbackTests(_IsolatedAidenTestCase):
    def test_primary_fails_with_429_retries_team_61_without_marking_codex_exhausted(self):
        root_sid = 'aiden-fb-1'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        teams.append_ledger_entry(root_sid, 'user', '测试网关降级')
        role = dict(
            next(r for r in teams.active_roles(cfg) if r['id'] == '1-2'),
            model='aiden_gw/gpt-6.1-sol',
            effort='medium',
            action_mode='ops',
            aiden_route_tier='aiden_primary',
        )
        seen_models = []

        def fake_once(_board, _rsid, _cfg, step_role, _instr, **_opts):
            seen_models.append(step_role.get('model'))
            if step_role.get('model') == 'aiden_gw/gpt-6.1-sol':
                raise RuntimeError('HTTP 429: upstream queue full')
            return {'reply_meta': {'model': step_role.get('model')}, 'clean_reply': 'ok'}

        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value=frozenset({'gpt-6.1-sol', 'team-gpt-6.1'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0), \
             patch.object(team_orchestrator, '_execute_role_step_once', side_effect=fake_once):
            res = team_orchestrator._execute_role_step(
                self.board, root_sid, cfg, role, '跑测试', stop_event=Event(),
            )
        self.assertEqual(seen_models, ['aiden_gw/gpt-6.1-sol', 'aiden_gw/team-gpt-6.1'])
        self.assertEqual(res['reply_meta']['model'], 'aiden_gw/team-gpt-6.1')
        self.assertFalse(team_orchestrator.host_quota_exhausted('codex'))
        self.assertTrue(app_server_bridge.is_aiden_model_in_cooldown('aiden_gw/gpt-6.1-sol'))
        sys_entries = [e for e in teams.list_ledger_entries(root_sid) if e['entry_kind'] == 'system']
        self.assertTrue(any((e.get('meta') or {}).get('kind') == 'aiden_model_fallback' for e in sys_entries))

    def test_both_aiden_models_fail_degrades_to_official_62_sol_without_marking_codex_exhausted(self):
        root_sid = 'aiden-fb-2'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        teams.append_ledger_entry(root_sid, 'user', '测试双模型降级')
        role = dict(
            next(r for r in teams.active_roles(cfg) if r['id'] == 'qa'),
            model='aiden_gw/gpt-6.1-sol',
            effort='medium',
            action_mode='ops',
            aiden_route_tier='aiden_primary',
        )
        seen_models = []

        def fake_once(_board, _rsid, _cfg, step_role, _instr, **_opts):
            seen_models.append(step_role.get('model'))
            if str(step_role.get('model') or '').startswith('aiden_gw/'):
                raise RuntimeError('gateway rate limit exceeded (429)')
            return {'reply_meta': {'model': step_role.get('model')}, 'clean_reply': 'ok'}

        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value=frozenset({'gpt-6.1-sol', 'team-gpt-6.1'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0), \
             patch.object(team_orchestrator, '_execute_role_step_once', side_effect=fake_once):
            res = team_orchestrator._execute_role_step(
                self.board, root_sid, cfg, role, '验收', stop_event=Event(),
            )
        self.assertEqual(seen_models, ['aiden_gw/gpt-6.1-sol', 'aiden_gw/team-gpt-6.1', 'gpt-6.2-sol'])
        self.assertEqual(res['reply_meta']['model'], 'gpt-6.2-sol')
        self.assertFalse(team_orchestrator.host_quota_exhausted('codex'))

    def test_local_codex_concurrency_slot_timeout_does_not_cooldown_or_degrade_aiden(self):
        root_sid = 'aiden-fb-local-slot'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        teams.append_ledger_entry(root_sid, 'user', '本机并发满不误判Aiden')
        role = dict(
            next(r for r in teams.active_roles(cfg) if r['id'] == '1-2'),
            model='aiden_gw/gpt-6.1-sol',
            effort='medium',
            action_mode='ops',
            aiden_route_tier='aiden_primary',
        )
        seen_models = []

        def fake_once(_board, _rsid, _cfg, step_role, _instr, **_opts):
            seen_models.append(step_role.get('model'))
            raise RuntimeError('Codex 并发已满，排队等待超过 120 秒')

        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value=frozenset({'gpt-6.1-sol'})), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0), \
             patch.object(team_orchestrator, '_execute_role_step_once', side_effect=fake_once):
            with self.assertRaisesRegex(RuntimeError, 'Codex 并发已满'):
                team_orchestrator._execute_role_step(
                    self.board, root_sid, cfg, role, '跑测试', stop_event=Event(),
                )
        self.assertEqual(seen_models, ['aiden_gw/gpt-6.1-sol'])
        self.assertFalse(app_server_bridge.is_aiden_model_in_cooldown('aiden_gw/gpt-6.1-sol'))
        degraded_channels, degraded_models = team_orchestrator._get_session_aiden_degradation(root_sid)
        self.assertFalse(degraded_channels)
        self.assertFalse(degraded_models)
        sys_entries = [e for e in teams.list_ledger_entries(root_sid) if e['entry_kind'] == 'system']
        self.assertFalse(any((e.get('meta') or {}).get('kind') == 'aiden_model_fallback' for e in sys_entries))

    def test_aiden_403_model_unavailable_runtime_or_bridge_error_falls_back_to_official(self):
        for exc_cls, suffix in (
            (RuntimeError, 'rt'),
            (app_server_bridge.BridgeError, 'br'),
        ):
            with self.subTest(exc_cls=exc_cls.__name__):
                app_server_bridge.clear_aiden_model_cooldowns()
                root_sid = f'aiden-fb-403-{suffix}'
                cfg = teams.validate_team_config(teams.tiered_dev_preset())
                teams.enable_team_session(root_sid, cfg, virtual_root=True)
                self.board.sessions[root_sid] = {
                    'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
                }
                teams.append_ledger_entry(root_sid, 'user', '测试 403 模型不可用降级')
                role = dict(
                    next(r for r in teams.active_roles(cfg) if r['id'] == '1-2'),
                    model='aiden_gw/gpt-6.1-sol',
                    effort='medium',
                    action_mode='ops',
                    aiden_route_tier='aiden_primary',
                )
                seen_models = []

                def fake_once(_board, _rsid, _cfg, step_role, _instr, **_opts):
                    seen_models.append(step_role.get('model'))
                    if step_role.get('model') == 'aiden_gw/gpt-6.1-sol':
                        raise exc_cls(
                            'Codex 执行失败：unexpected status 403 Forbidden: '
                            'The requested model is currently unavailable for your account. Please try another model.'
                        )
                    return {'reply_meta': {'model': step_role.get('model')}, 'clean_reply': 'ok'}

                with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
                     patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value=frozenset({'gpt-6.1-sol'})), \
                     patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=44.38), \
                     patch.object(team_orchestrator, '_execute_role_step_once', side_effect=fake_once):
                    res = team_orchestrator._execute_role_step(
                        self.board, root_sid, cfg, role, '核查任务状态', stop_event=Event(),
                    )
                self.assertEqual(seen_models, ['aiden_gw/gpt-6.1-sol', 'gpt-6.2-sol'])
                self.assertEqual(res['reply_meta']['model'], 'gpt-6.2-sol')
                self.assertTrue(app_server_bridge.is_aiden_model_in_cooldown('aiden_gw/gpt-6.1-sol'))
                self.assertFalse(team_orchestrator.host_quota_exhausted('codex'))


class CodexSessionProviderRotationTests(_IsolatedAidenTestCase):
    def _run_step_with_prev_model(self, root_sid: str, prev_model: str | None, next_model: str, new_wsid: str):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        role = dict(
            next(r for r in teams.active_roles(cfg) if r['id'] == '1-2'),
            model=next_model,
            effort='medium',
            action_mode='code',
        )
        now = time.time()
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        self.board.sessions['old-codex-w'] = {
            'session_id': 'old-codex-w', 'provider': 'codex', 'cwd': str(self.workspace),
            'status': 'completed', 'context_tokens': 5_000, 'context_window': 200_000,
            'total_tokens': 10_000, 'compaction_count': 0, 'last_activity_at': now, 'updated_at': now,
        }
        teams.bind_worker_session(root_sid, '1-2', 'old-codex-w', 'codex', 'old-codex-w', app_model=prev_model)
        turn_seq = teams.append_ledger_entry(root_sid, 'user', '测试会话切换')
        teams.advance_worker_cursor(root_sid, '1-2', turn_seq + 1)

        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'):
            return team_orchestrator._execute_role_attempt(
                self.board, root_sid, cfg, role, '修改测试',
                turn_start_seq=turn_seq,
                worker_executor=lambda _r, _p, _i: ('完成', new_wsid),
                stop_event=Event(),
            )

    def test_rotates_on_official_to_aiden_and_aiden_primary_to_fallback_and_reuses_same_aiden(self):
        # P7: Official (1-2) -> Aiden (1-2#aiden) uses an independent warm bucket without evicting 1-2.
        res1 = self._run_step_with_prev_model('rot-1', 'gpt-6.2-sol', 'aiden_gw/gpt-6.1-sol', 'new-w-1')
        self.assertEqual(res1['worker_sid'], 'new-w-1')
        self.assertEqual(res1['worker_binding_role_id'], '1-2#aiden')
        self.assertFalse(res1['reply_meta'].get('session_rotated'))
        workers_rot1 = teams.get_team_session('rot-1')['workers']
        self.assertEqual(workers_rot1['1-2']['worker_session_id'], 'old-codex-w')
        self.assertEqual(workers_rot1['1-2#aiden']['worker_session_id'], 'new-w-1')

        # Within Aiden bucket: primary -> fallback rotates with model_provider_switch.
        res2 = self._run_step_with_prev_model('rot-2', 'aiden_gw/gpt-6.1-sol', 'aiden_gw/team-gpt-6.1', 'new-w-2')
        self.assertEqual(res2['worker_sid'], 'new-w-2')
        self.assertTrue(res2['reply_meta'].get('session_rotated'))
        self.assertEqual(res2['reply_meta'].get('rotation_reason'), 'model_provider_switch')

        # Same Aiden model reuses existing worker seamlessly.
        res3 = self._run_step_with_prev_model('rot-3', 'aiden_gw/gpt-6.1-sol', 'aiden_gw/gpt-6.1-sol', 'old-codex-w')
        self.assertEqual(res3['worker_sid'], 'old-codex-w')
        self.assertFalse(res3['reply_meta'].get('session_rotated'))
        self.assertIsNone(res3['reply_meta'].get('rotation_reason'))

    def test_session_sticky_aiden_codex_degradation_never_bounces_back(self):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        degraded_sid = 'sticky-aiden-codex-1'
        fresh_sid = 'sticky-aiden-codex-2'
        for sid in (degraded_sid, fresh_sid):
            teams.enable_team_session(sid, cfg, virtual_root=True)
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
            }
        role_12 = next(r for r in teams.active_roles(cfg) if r['id'] == '1-2')
        role_qa = dict(next(r for r in teams.active_roles(cfg) if r['id'] == 'qa'), model='aiden_gw/gpt-6.1-sol')

        def fake_step_once(_board, _root, _cfg, step_role, _instr, **_kw):
            if step_role['model'].startswith('aiden_gw/'):
                raise RuntimeError('429 quota exceeded')
            return {'clean_reply': 'ok', 'reply_meta': {'model': step_role['model']}, 'changed_files': []}

        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value={'gpt-6.1-sol', 'team-gpt-6.1'}), \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=80.0), \
             patch.object(team_orchestrator, '_is_codex_cli_available', return_value=True), \
             patch.object(team_orchestrator, '_execute_role_step_once', side_effect=fake_step_once):
            res = team_orchestrator._execute_role_step(
                self.board, degraded_sid, cfg, role_qa, '验收', stop_event=Event(),
            )
            self.assertEqual(res['reply_meta']['model'], 'gpt-6.2-sol')

            # Clear global cooldowns (simulating recovery) -> degraded_sid MUST NOT bounce back to Aiden!
            app_server_bridge.clear_aiden_model_cooldowns()
            routed_same = team_orchestrator._apply_aiden_61_dynamic_route(
                dict(role_12), action='ops', root_sid=degraded_sid,
            )
            self.assertEqual(routed_same['model'], 'gpt-6.2-sol')

            # Brand-new session still routes to Aiden primary normally.
            routed_fresh = team_orchestrator._apply_aiden_61_dynamic_route(
                dict(role_12), action='ops', root_sid=fresh_sid,
            )
            self.assertEqual(routed_fresh['model'], 'aiden_gw/gpt-6.1-sol')

            # Passive recovery on Aiden Codex (e.g. peer session succeeds on aiden_gw/gpt-6.1-sol)
            # keeps degraded_sid stable mid-turn, then unlocks workers + final_gate + async review on next turn!
            app_server_bridge.record_aiden_recovery(
                channel='aiden_codex', model='aiden_gw/gpt-6.1-sol', reason='success', at=time.time() + 10,
            )
            # Still locked before turn-boundary reconcile:
            routed_mid = team_orchestrator._apply_aiden_61_dynamic_route(
                dict(role_12), action='ops', root_sid=degraded_sid,
            )
            self.assertEqual(routed_mid['model'], 'gpt-6.2-sol')

            # Turn-boundary reconcile unlocks aiden_codex + aiden_gw/gpt-6.1-sol:
            unlocked = team_orchestrator._reconcile_session_aiden_recovery_for_new_turn(degraded_sid)
            self.assertIn('aiden_codex', unlocked['unlocked_channels'])
            self.assertIn('aiden_gw/gpt-6.1-sol', unlocked['unlocked_models'])
            routed_next = team_orchestrator._apply_aiden_61_dynamic_route(
                dict(role_12), action='ops', root_sid=degraded_sid,
            )
            self.assertEqual(routed_next['model'], 'aiden_gw/gpt-6.1-sol')

            # Final gate and async review also see session_aiden_degraded=False after unlock:
            deg_ch, deg_models = team_orchestrator._get_session_aiden_degradation(degraded_sid)
            self.assertNotIn('aiden_codex', deg_ch)
            self.assertNotIn('aiden_gw/gpt-6.1-sol', deg_models)
            gate_target = final_gate.resolve_gate_target(
                cfg, str(self.workspace),
                coordinator_host='antigravity', gate_mode='full', allow_aiden_full=True,
                session_aiden_degraded='aiden_codex' in deg_ch, exclude_aiden_models=deg_models,
            )
            self.assertEqual(gate_target['model'], 'aiden_gw/gpt-6.1-sol')
            review_target = async_code_review.resolve_async_review_target(
                cfg, str(self.workspace), writer_models=['gemini-4-neon-high'],
                session_aiden_degraded='aiden_codex' in deg_ch, exclude_aiden_models=deg_models,
            )
            self.assertEqual(review_target['model'], 'aiden_gw/gpt-6.1-sol')


class EvalTeamHealthModelComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'teams.sqlite3')

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_model_comparison_aggregation_and_markdown_rendering(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-07 10:00:00')
        assert base_ts is not None

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            'CREATE TABLE team_sessions (root_session_id TEXT PRIMARY KEY, config_json TEXT NOT NULL, '
            'state_json TEXT NOT NULL, updated_at REAL NOT NULL)'
        )
        conn.execute(
            'CREATE TABLE team_ledger (seq INTEGER PRIMARY KEY AUTOINCREMENT, root_session_id TEXT NOT NULL, '
            'entry_kind TEXT NOT NULL, role_id TEXT, text TEXT NOT NULL, meta_json TEXT, created_at REAL NOT NULL)'
        )
        conn.execute(
            'INSERT INTO team_sessions VALUES (?, ?, ?, ?)',
            ('s1', json.dumps({'id': 'tiered-dev'}), json.dumps({'status': 'idle'}), base_ts),
        )

        def add(kind: str, *, role_id: str | None = None, text: str = '', meta: dict | None = None, offset: float = 0.0) -> None:
            conn.execute(
                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                ('s1', kind, role_id, text, json.dumps(meta) if meta is not None else None, base_ts + offset),
            )

        # Turn 1: 1-2:code on aiden_gw/gpt-6.1-sol -> REVISE -> rework escalated 1-2:code on gpt-6.2-sol -> PASS
        #         plus 1-2:ops on aiden_gw/team-gpt-6.1 (fallback), qa on gpt-6.1-sol, and light gates
        add('user', text='实现并测试模块', offset=0)
        add('role_reply', role_id='1-2', meta={
            'host': 'codex', 'action_mode': 'code', 'model': 'aiden_gw/gpt-6.1-sol',
            'changed_files': ['a.py'], 'turn_metrics': {'duration_ms': 40_000, 'input_tokens': 1000, 'output_tokens': 200},
        }, offset=40)
        add('role_reply', role_id='2-2', meta={
            'host': 'antigravity', 'action_mode': 'review', 'verdict': 'REVISE',
            'turn_metrics': {'duration_ms': 20_000, 'input_tokens': 500, 'output_tokens': 100},
        }, offset=60)
        add('role_reply', role_id='1-2', meta={
            'host': 'codex', 'action_mode': 'code', 'model': 'gpt-6.2-sol', 'aiden_61_rework_escalated': True,
            'changed_files': ['a.py'], 'turn_metrics': {'duration_ms': 50_000, 'input_tokens': 1200, 'output_tokens': 300},
        }, offset=110)
        add('role_reply', role_id='2-2', meta={
            'host': 'antigravity', 'action_mode': 'review', 'verdict': 'PASS',
            'turn_metrics': {'duration_ms': 15_000, 'input_tokens': 400, 'output_tokens': 80},
        }, offset=125)
        add('system', role_id='1-2', text='fallback', meta={'kind': 'aiden_model_fallback'}, offset=126)
        add('role_reply', role_id='1-2', meta={
            'host': 'codex', 'action_mode': 'ops', 'model': 'aiden_gw/team-gpt-6.1',
            'aiden_fallback_from': 'aiden_gw/gpt-6.1-sol',
            'turn_metrics': {'duration_ms': 30_000, 'input_tokens': 300, 'output_tokens': 50},
        }, offset=156)
        add('role_reply', role_id='qa', meta={
            'host': 'codex', 'action_mode': 'ops', 'model': 'aiden_gw/gpt-6.1-sol',
            'turn_metrics': {'duration_ms': 45_000, 'input_tokens': 500, 'output_tokens': 100},
        }, offset=201)
        add('gate', meta={'gate_tier': 'light', 'gate_verdict': 'PASS', 'model': 'gpt-6.1-sol'}, offset=210)
        add('gate', meta={'gate_tier': 'light', 'gate_verdict': 'REJECT', 'model': 'gpt-6.2-sol'}, offset=220)
        add('gate', meta={
            'gate_tier': 'light', 'gate_verdict': 'ERROR', 'model': 'team-gpt-6.1',
            'aiden_fallback_from': 'aiden_gw/gpt-6.1-sol',
        }, offset=230)
        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-07 09:50:00',
            current_end_str='2026-12-07 10:30:00',
            baseline_hours=0.0,
        )
        mc = report['current']['model_comparison']
        b61 = mc['buckets']['gpt-6.1-sol']
        bt61 = mc['buckets']['team-gpt-6.1']
        b62 = mc['buckets']['gpt-6.2-sol']

        self.assertEqual(b61['code_1_2_steps'], 1)
        self.assertEqual(b61['code_1_2_revise_steps'], 1)
        self.assertAlmostEqual(b61['code_1_2_revise_rate'], 1.0)
        self.assertEqual(b61['qa_steps'], 1)
        self.assertAlmostEqual(b61['qa_median_duration_sec'], 45.0)
        self.assertEqual(b61['light_gate_total'], 1)
        self.assertEqual(b61['light_gate_pass'], 1)

        self.assertEqual(bt61['ops_1_2_steps'], 1)
        self.assertAlmostEqual(bt61['ops_1_2_median_duration_sec'], 30.0)
        self.assertEqual(bt61['light_gate_total'], 1)
        self.assertEqual(bt61['light_gate_error'], 1)

        self.assertEqual(b62['code_1_2_steps'], 1)
        self.assertEqual(b62['code_1_2_revise_steps'], 0)
        self.assertAlmostEqual(b62['code_1_2_revise_rate'], 0.0)
        self.assertEqual(b62['light_gate_total'], 1)
        self.assertEqual(b62['light_gate_reject'], 1)

        self.assertEqual(mc['aiden_61_rework_escalated_count'], 1)
        self.assertEqual(mc['aiden_fallback_count'], 2)

        md = eval_team_health.render_markdown(report)
        self.assertIn('## 模型分层对照（6.1-sol vs 6.2-sol）', md)
        self.assertIn('| gpt-6.1-sol | 1 (100.0%) | 0 (-) | 1 (45.0s) | 1 (1/0/0) |', md)
        self.assertIn('| team-gpt-6.1 | 0 (-) | 1 (30.0s) | 0 (-) | 1 (0/0/1) |', md)
        self.assertIn('| gpt-6.2-sol | 1 (0.0%) | 0 (-) | 0 (-) | 1 (0/1/0) |', md)
        self.assertIn('返工自动升阶至 6.2 (`aiden_61_rework_escalated`) 1 次', md)
        self.assertIn('网关模型降级 (`aiden_fallback`) 2 次', md)


class EvalTeamHealthThreePoolAndChoreographyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'teams.sqlite3')

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_classify_quota_pool_and_model_family(self) -> None:
        self.assertEqual(eval_team_health.classify_quota_pool('aiden_gw/gpt-6.1-sol', 'codex'), 'aiden_abundant')
        self.assertEqual(eval_team_health.classify_quota_pool('AIDEN_GW/gemini-4-neon', 'codex'), 'aiden_abundant')
        self.assertEqual(eval_team_health.classify_quota_pool('gemini-4-neon-high', 'antigravity'), 'gemini_scarce')
        self.assertEqual(eval_team_health.classify_quota_pool('neon-medium', None), 'gemini_scarce')
        self.assertEqual(eval_team_health.classify_quota_pool(None, 'antigravity'), 'gemini_scarce')
        self.assertEqual(eval_team_health.classify_quota_pool('gpt-6.2-sol', 'codex'), 'codex_official')
        self.assertEqual(eval_team_health.classify_quota_pool('o3-mini', None), 'codex_official')
        self.assertEqual(eval_team_health.classify_quota_pool('codex-mini', None), 'codex_official')
        self.assertEqual(eval_team_health.classify_quota_pool(None, 'codex'), 'codex_official')
        self.assertEqual(eval_team_health.classify_quota_pool('claude-opus-4', 'claude'), 'claude_other')
        self.assertEqual(eval_team_health.classify_quota_pool(None, None), 'claude_other')

        self.assertEqual(eval_team_health._model_family('aiden_gw/gemini-4-neon', 'codex'), 'gemini')
        self.assertEqual(eval_team_health._model_family('aiden_gw/gpt-6.1-sol', 'codex'), 'gpt')
        self.assertEqual(eval_team_health._model_family('aiden_gw/team-gpt-6.1', None), 'gpt')
        self.assertEqual(eval_team_health._model_family('neon-medium', None), 'gemini')
        self.assertEqual(eval_team_health._model_family('claude-sonnet-4', 'claude'), 'claude')
        self.assertEqual(eval_team_health._model_family('', 'antigravity'), 'gemini')
        self.assertEqual(eval_team_health._model_family('', 'codex'), 'gpt')
        self.assertEqual(eval_team_health._model_family('llama-3', 'local'), 'other')

    def test_three_pool_quota_choreography_and_markdown_comparison(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-08 10:00:00')
        cur_ts = eval_team_health.parse_timestamp('2026-12-09 10:00:00')
        assert base_ts is not None and cur_ts is not None

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            'CREATE TABLE team_sessions (root_session_id TEXT PRIMARY KEY, config_json TEXT NOT NULL, '
            'state_json TEXT NOT NULL, updated_at REAL NOT NULL)'
        )
        conn.execute(
            'CREATE TABLE team_ledger (seq INTEGER PRIMARY KEY AUTOINCREMENT, root_session_id TEXT NOT NULL, '
            'entry_kind TEXT NOT NULL, role_id TEXT, text TEXT NOT NULL, meta_json TEXT, created_at REAL NOT NULL)'
        )
        conn.execute(
            'INSERT INTO team_sessions VALUES (?, ?, ?, ?)',
            ('s_pool', json.dumps({'id': 'tiered-dev'}), json.dumps({'status': 'idle'}), cur_ts),
        )

        def add(kind: str, *, role_id: str | None = None, text: str = '', meta: dict | None = None, ts: float = 0.0) -> None:
            conn.execute(
                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                ('s_pool', kind, role_id, text, json.dumps(meta) if meta is not None else None, ts),
            )

        # Baseline turn (Tier B): Gemini research + 2-1 code + same-family GPT review (not heterogeneous)
        add('user', text='修复路由问题', ts=base_ts)
        add('role_reply', role_id='1-2', meta={
            'host': 'antigravity', 'action_mode': 'research', 'model': 'gemini-4-neon-high',
            'turn_metrics': {'duration_ms': 120_000, 'input_tokens': 80_000, 'output_tokens': 2_000},
        }, ts=base_ts + 120)
        add('role_reply', role_id='2-1', meta={
            'host': 'codex', 'action_mode': 'code', 'model': 'gpt-6.2-sol', 'changed_files': ['app.py'],
            'turn_metrics': {'duration_ms': 60_000, 'input_tokens': 40_000, 'output_tokens': 5_000},
        }, ts=base_ts + 180)
        add('role_reply', role_id='2-2', meta={
            'host': 'codex', 'action_mode': 'review', 'review_tier': 'standard', 'verdict': 'PASS',
            'model': 'gpt-6.2-sol', 'changed_files': ['app.py'],
            'turn_metrics': {'duration_ms': 60_000, 'input_tokens': 90_000, 'output_tokens': 2_000},
        }, ts=base_ts + 240)

        # Current Turn 1 (Tier A - low-risk docs + light review on Aiden + aiden_unavailable entry)
        add('user', text='更新文档与测试', ts=cur_ts)
        add('role_reply', role_id='2-2', meta={
            'host': 'antigravity', 'is_coordinator': True, 'delegated_to': ['1-2'],
            'model': 'gemini-4-neon-medium',
            'turn_metrics': {'duration_ms': 10_000, 'input_tokens': 4_000, 'output_tokens': 500},
        }, ts=cur_ts + 10)
        add('role_reply', role_id='1-2', meta={
            'host': 'codex', 'action_mode': 'code', 'model': 'aiden_gw/gpt-6.1-sol',
            'changed_files': ['README.md', 'tests/test_doc.py'],
            'turn_metrics': {'duration_ms': 20_000, 'input_tokens': 10_000, 'output_tokens': 1_000},
        }, ts=cur_ts + 30)
        add('role_reply', role_id='2-2', meta={
            'host': 'codex', 'action_mode': 'review', 'review_tier': 'light', 'verdict': 'PASS',
            'model': 'aiden_gw/gpt-6.1-sol', 'changed_files': ['README.md', 'tests/test_doc.py'],
            'turn_metrics': {'duration_ms': 15_000, 'input_tokens': 8_000, 'output_tokens': 500},
        }, ts=cur_ts + 45)
        add('gate', meta={
            'gate_tier': 'light', 'gate_verdict': 'PASS',
            'model': 'aiden_gw/gpt-6.1-sol', 'host': 'codex',
            'duration_ms': 12_000,
        }, ts=cur_ts + 60)

        # Current Turn 2 (Tier B - Aiden research + 2-1 code + heterogeneous neon-medium review + qa)
        t2 = cur_ts + 300
        add('user', text='实现过滤逻辑', ts=t2)
        add('role_reply', role_id='1-2', meta={
            'host': 'codex', 'action_mode': 'research', 'model': 'aiden_gw/gpt-6.1-sol',
            'turn_metrics': {'duration_ms': 40_000, 'input_tokens': 20_000, 'output_tokens': 2_000},
        }, ts=t2 + 40)
        add('role_reply', role_id='2-1', meta={
            'host': 'codex', 'action_mode': 'code', 'model': 'gpt-6.2-sol', 'changed_files': ['core/filter.py'],
            'turn_metrics': {'duration_ms': 90_000, 'input_tokens': 45_000, 'output_tokens': 5_000},
        }, ts=t2 + 130)
        add('role_reply', role_id='2-2', meta={
            'host': 'codex', 'action_mode': 'review', 'review_tier': 'standard', 'verdict': 'PASS',
            'model': 'aiden_gw/gemini-4-neon', 'changed_files': ['core/filter.py'],
            'turn_metrics': {'duration_ms': 35_000, 'input_tokens': 30_000, 'output_tokens': 2_000},
        }, ts=t2 + 165)
        add('role_reply', role_id='qa', meta={
            'host': 'codex', 'action_mode': 'ops', 'model': 'aiden_gw/gpt-6.1-sol',
            'aiden_unavailable_reason': 'degraded_recovered',
            'turn_metrics': {'duration_ms': 25_000, 'input_tokens': 12_000, 'output_tokens': 1_000},
        }, ts=t2 + 190)

        # Current Turn 3 (Tier C - escalated to 3-1 + deep neon-high heterogeneous review)
        t3 = cur_ts + 900
        add('user', text='重构核心门禁', ts=t3)
        add('handoff', role_id='3-1', meta={'escalated': True, 'action_mode': 'code'}, ts=t3 + 5)
        add('role_reply', role_id='3-1', meta={
            'host': 'claude', 'is_coordinator': True, 'model': 'claude-opus-4',
            'turn_metrics': {'duration_ms': 30_000, 'input_tokens': 15_000, 'output_tokens': 1_500},
        }, ts=t3 + 35)
        add('role_reply', role_id='2-1', meta={
            'host': 'codex', 'action_mode': 'code', 'model': 'gpt-6.2-sol', 'changed_files': ['tatai/core/final_gate.py'],
            'turn_metrics': {'duration_ms': 120_000, 'input_tokens': 80_000, 'output_tokens': 10_000},
        }, ts=t3 + 155)
        add('role_reply', role_id='2-2', meta={
            'host': 'antigravity', 'action_mode': 'review', 'review_tier': 'deep', 'verdict': 'PASS',
            'model': 'gemini-4-neon-high', 'changed_files': ['tatai/core/final_gate.py'],
            'turn_metrics': {'duration_ms': 180_000, 'input_tokens': 95_000, 'output_tokens': 5_000},
        }, ts=t3 + 335)
        add('gate', meta={
            'gate_tier': 'full', 'gate_verdict': 'PASS', 'model': 'gpt-6.2-sol', 'host': 'codex',
            'duration_ms': 50_000,
        }, ts=t3 + 385)

        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-09 09:50:00',
            current_end_str='2026-12-09 10:30:00',
            baseline_start_str='2026-12-08 09:50:00',
            baseline_end_str='2026-12-08 10:30:00',
        )
        cur = report['current']
        tpq = cur['three_pool_quota']
        ch = cur['choreography_health']

        # Pools & sub-pools
        self.assertGreater(tpq['pools']['aiden_abundant']['steps'], 0)
        self.assertEqual(tpq['aiden_sub_pools']['aiden_gemini']['steps'], 1)
        self.assertEqual(tpq['aiden_sub_pools']['aiden_gemini']['uncached_tokens'], 32_000.0)
        self.assertEqual(tpq['aiden_sub_pools']['aiden_gpt']['steps'], 5)
        self.assertEqual(tpq['aiden_unavailable_count'], 1)
        # Eligible: Turn1 (light review + light gate) + Turn2 (research + qa) + Turn3 (full gate) = 5
        self.assertEqual(tpq['aiden_offload_eligible_steps'], 5)
        self.assertEqual(tpq['aiden_offload_steps'], 4)
        self.assertAlmostEqual(tpq['aiden_offload_rate'], 0.8)

        # Choreography health
        self.assertEqual(ch['coordinator_calls'], 2)
        self.assertAlmostEqual(ch['coordinator_calls_per_turn'], 2 / 3)
        # Prod reviews in current: Turn 2 (standard, aiden_gw/gemini-4-neon vs gpt) + Turn 3 (deep, gemini vs gpt)
        self.assertEqual(ch['prod_review_total'], 2)
        self.assertEqual(ch['prod_review_heterogeneous'], 2)
        self.assertAlmostEqual(ch['prod_review_heterogeneous_rate'], 1.0)
        # Baseline had same-family review -> 0% heterogeneous
        self.assertEqual(report['baseline']['choreography_health']['prod_review_total'], 1)
        self.assertEqual(report['baseline']['choreography_health']['prod_review_heterogeneous'], 0)
        self.assertAlmostEqual(report['baseline']['choreography_health']['prod_review_heterogeneous_rate'], 0.0)

        # Review tier distribution & research pool split
        self.assertEqual(ch['review_tier_distribution']['light']['steps'], 1)
        self.assertEqual(ch['review_tier_distribution']['standard']['steps'], 1)
        self.assertEqual(ch['review_tier_distribution']['deep']['steps'], 1)
        self.assertEqual(ch['research_pool_distribution']['aiden_abundant']['steps'], 1)
        self.assertEqual(ch['research_pool_distribution']['gemini_scarce']['steps'], 0)

        # Tier A / B / C breakdown
        self.assertEqual(ch['tier_breakdown']['A']['turns'], 1)
        self.assertEqual(ch['tier_breakdown']['B']['turns'], 1)
        self.assertEqual(ch['tier_breakdown']['C']['turns'], 1)
        self.assertGreater(ch['tier_breakdown']['C']['gemini_scarce_uncached_tokens'], 0.0)

        # Markdown rendering contains 3-pool & choreography section with baseline comparison
        md = eval_team_health.render_markdown(report)
        self.assertIn('## 三池额度与编排健康度 (3-Pool Quota & Choreography)', md)
        self.assertIn('Gemini 稀缺池 (`gemini_scarce`)', md)
        self.assertIn('Codex 官方池 (`codex_official`)', md)
        self.assertIn('Aiden 充裕池 (`aiden_abundant`)', md)
        self.assertIn('`review/code` 非缓存Token比', md)
        self.assertIn('生产 Review 异构率 **100.0%** (基线 0.0%)', md)
        self.assertIn('Research 池分布:', md)
        self.assertIn('| Tier A |', md)
        self.assertIn('| Tier B |', md)
        self.assertIn('| Tier C |', md)

    def test_speed_health_critical_path_metrics_and_markdown(self) -> None:
        base_ts = eval_team_health.parse_timestamp('2026-12-08 10:00:00')
        cur_ts = eval_team_health.parse_timestamp('2026-12-09 10:00:00')
        assert base_ts is not None and cur_ts is not None

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            'CREATE TABLE team_sessions (root_session_id TEXT PRIMARY KEY, config_json TEXT NOT NULL, '
            'state_json TEXT NOT NULL, updated_at REAL NOT NULL)'
        )
        conn.execute(
            'CREATE TABLE team_ledger (seq INTEGER PRIMARY KEY AUTOINCREMENT, root_session_id TEXT NOT NULL, '
            'entry_kind TEXT NOT NULL, role_id TEXT, text TEXT NOT NULL, meta_json TEXT, created_at REAL NOT NULL)'
        )
        conn.execute(
            'INSERT INTO team_sessions VALUES (?, ?, ?, ?)',
            ('s_speed', json.dumps({'id': 'tiered-dev'}), json.dumps({'status': 'idle'}), cur_ts),
        )

        def add(kind: str, *, role_id: str | None = None, text: str = '', meta: dict | None = None, ts: float = 0.0) -> None:
            conn.execute(
                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                ('s_speed', kind, role_id, text, json.dumps(meta) if meta is not None else None, ts),
            )

        # Baseline turn: 2-2 coordinator (30s) -> escalate handoff -> 3-1 escalate (90s)
        # + sequential code (90s) -> 2 consecutive unchanged ops retries -> 1 review (30s)
        # Total active = 240s (4.0m), coord = 120s (2.0m, 50%), wall = 240s (4.0m), overhead = 120s (2.0m, 50%)
        add('user', text='基线关键路径', ts=base_ts)
        add('role_reply', role_id='2-2', meta={
            'is_coordinator': True, 'turn_metrics': {'duration_ms': 30_000, 'input_tokens': 1000},
        }, ts=base_ts + 30)
        add('handoff', role_id='2-2', meta={'escalated': True, 'to_mention': '3-1'}, ts=base_ts + 31)
        add('role_reply', role_id='3-1', meta={
            'action_mode': 'escalate', 'turn_metrics': {'duration_ms': 90_000, 'input_tokens': 2000},
        }, ts=base_ts + 120)
        add('role_reply', role_id='2-1', meta={
            'action_mode': 'code', 'changed_files': ['a.py'],
            'turn_metrics': {'duration_ms': 90_000, 'input_tokens': 3000},
        }, ts=base_ts + 210)
        add('role_reply', role_id='1-2', meta={
            'action_mode': 'ops', 'step_status': 'failed', 'turn_metrics': {'duration_ms': 10_000, 'input_tokens': 500},
        }, ts=base_ts + 220)
        add('role_reply', role_id='1-2', meta={
            'action_mode': 'ops', 'step_status': 'failed', 'turn_metrics': {'duration_ms': 10_000, 'input_tokens': 500},
        }, ts=base_ts + 230)
        add('role_reply', role_id='2-2', meta={
            'action_mode': 'review', 'verdict': 'PASS',
            'turn_metrics': {'duration_ms': 30_000, 'input_tokens': 1000},
        }, ts=base_ts + 240)

        # Current Turn 1 (escalated):
        # - Earlier 2-2 triage reply (15s) before 1-2:research, then last 2-2 reply (30s) right before escalate handoff
        # - 3-1 first plan/escalate reply (60s), later 3-1 wrap-up reply (15s) -> overhead = 30s + 60s = 90s (1.5m)
        # - Parallel wave #1 via parallel_batch_id='pb-1': 30s and 90s (>2s apart, same batch) -> straggler 3.0
        # - Parallel wave #2 via <=2s finish gap (no batch_id): 0.5s (clamped to 1.0s) and 2.0s -> straggler 2.0
        # - Sequential code reply (40s) + ops (no files) -> code (changed_files=['x.py']) -> ops (no files) -> 0 retries!
        # - 2 ops replies with no files separated by coordinator & handoff -> 1 consecutive_unchanged_ops_retries
        # - 1 redundant_ops_retry_blocked handoff (and 1 False distractor)
        add('user', text='当前关键路径任务', ts=cur_ts)
        add('role_reply', role_id='2-2', meta={
            'is_coordinator': True, 'turn_metrics': {'duration_ms': 15_000, 'input_tokens': 500},
        }, ts=cur_ts + 15)
        add('role_reply', role_id='1-2', meta={
            'action_mode': 'research', 'turn_metrics': {'duration_ms': 20_000, 'input_tokens': 500},
        }, ts=cur_ts + 35)
        add('role_reply', role_id='2-2', meta={
            'is_coordinator': True, 'turn_metrics': {'duration_ms': 30_000, 'input_tokens': 800},
        }, ts=cur_ts + 65)
        add('handoff', role_id='2-2', meta={'escalated': True, 'to_mention': '3-1'}, ts=cur_ts + 66)
        add('role_reply', role_id='3-1', meta={
            'action_mode': 'escalate', 'turn_metrics': {'duration_ms': 60_000, 'input_tokens': 1500},
        }, ts=cur_ts + 126)
        # Parallel wave 1 (same parallel_batch_id, 60s apart)
        add('role_reply', role_id='2-1', meta={
            'action_mode': 'code', 'parallel_batch_id': 'pb-1', 'changed_files': ['w1_a.py'],
            'turn_metrics': {'duration_ms': 30_000, 'input_tokens': 1000},
        }, ts=cur_ts + 156)
        add('role_reply', role_id='1-2', meta={
            'action_mode': 'code', 'parallel_batch_id': 'pb-1', 'changed_files': ['w1_b.py'],
            'turn_metrics': {'duration_ms': 90_000, 'input_tokens': 1000},
        }, ts=cur_ts + 216)
        # Review breaks consecutive code wave (auto-chained from code_wave)
        add('handoff', role_id='3-1', meta={'auto_chained_from': 'code_wave', 'to_mention': '2-2'}, ts=cur_ts + 216.5)
        add('role_reply', role_id='2-2', meta={
            'action_mode': 'review', 'verdict': 'PASS', 'auto_chained_from': 'code_wave',
            'turn_metrics': {'duration_ms': 25_000, 'input_tokens': 1000},
        }, ts=cur_ts + 241)
        # Parallel wave 2 (no batch_id, finishing within 2s, sub-second min clamped to 1.0s)
        add('role_reply', role_id='1-2', meta={
            'action_mode': 'code', 'changed_files': ['w2_a.py'],
            'turn_metrics': {'duration_ms': 500, 'input_tokens': 200},
        }, ts=cur_ts + 250.0)
        add('role_reply', role_id='2-1', meta={
            'action_mode': 'code', 'changed_files': ['w2_b.py'],
            'turn_metrics': {'duration_ms': 2_000, 'input_tokens': 300},
        }, ts=cur_ts + 251.5)
        # Sequential code reply 20s later (>2s gap, no batch_id -> not a parallel wave)
        add('role_reply', role_id='2-1', meta={
            'action_mode': 'code', 'changed_files': ['seq.py'],
            'turn_metrics': {'duration_ms': 20_000, 'input_tokens': 500},
        }, ts=cur_ts + 271.5)
        # Ops -> code with files -> ops (must NOT count as unchanged retry)
        add('role_reply', role_id='1-2', meta={
            'action_mode': 'ops', 'turn_metrics': {'duration_ms': 10_000, 'input_tokens': 200},
        }, ts=cur_ts + 281.5)
        add('role_reply', role_id='2-1', meta={
            'action_mode': 'code', 'changed_files': ['fix.py'],
            'turn_metrics': {'duration_ms': 15_000, 'input_tokens': 200},
        }, ts=cur_ts + 296.5)
        add('role_reply', role_id='1-2', meta={
            'action_mode': 'ops', 'turn_metrics': {'duration_ms': 10_000, 'input_tokens': 200},
        }, ts=cur_ts + 306.5)
        # Coordinator wrap-up + blocked handoff + blind retry ops -> 1 consecutive_unchanged_ops_retries
        add('role_reply', role_id='3-1', meta={
            'is_coordinator': True, 'turn_metrics': {'duration_ms': 15_000, 'input_tokens': 400},
        }, ts=cur_ts + 321.5)
        add('role_reply', role_id='1-2', meta={'action_mode': 'ops', 'step_status': 'failed'}, ts=cur_ts + 321.8)
        add('handoff', role_id='3-1', meta={'redundant_ops_retry_blocked': True, 'to_mention': '1-2'}, ts=cur_ts + 322.0)
        add('handoff', role_id='3-1', meta={'redundant_ops_retry_blocked': False, 'to_mention': '1-2'}, ts=cur_ts + 322.5)
        add('role_reply', role_id='1-2', meta={
            'action_mode': 'ops', 'turn_metrics': {'duration_ms': 10_000, 'input_tokens': 200},
        }, ts=cur_ts + 360.0)

        conn.commit()
        conn.close()

        report = eval_team_health.run_evaluation(
            db_path=self.db_path,
            preset='tiered-dev',
            current_start_str='2026-12-09 09:50:00',
            current_end_str='2026-12-09 10:30:00',
            baseline_start_str='2026-12-08 09:50:00',
            baseline_end_str='2026-12-08 10:30:00',
        )
        sh = report['current']['speed_health']
        bsh = report['baseline']['speed_health']

        # Coordinator: 2-2(15s) + 2-2(30s) + 3-1(60s) + 3-1(15s) = 120s = 2.0m (2-2 review 25s excluded)
        # Total active: 15+20+30+60+30+90+25+0.5+2+20+10+15+10+15+10 = 352.5s = 5.875m
        self.assertAlmostEqual(sh['coordinator_active_min'], 2.0, places=5)
        self.assertAlmostEqual(sh['total_active_min'], 352.5 / 60.0, places=5)
        self.assertAlmostEqual(sh['coordinator_time_share'], 120.0 / 352.5, places=6)

        # Escalation overhead: last 2-2 (30s) + first 3-1 (60s) = 90s = 1.5m; turn wall = 360s = 6.0m -> share = 0.25
        self.assertEqual(sh['escalated_turns_with_overhead'], 1)
        self.assertAlmostEqual(sh['escalation_overhead_min_median'], 1.5, places=5)
        self.assertAlmostEqual(sh['escalation_overhead_share'], 1.5 / 6.0, places=6)

        # Parallel coding waves: wave 1 ratio = 90/30 = 3.0, wave 2 ratio = 2.0/1.0 = 2.0 -> median = 2.5
        self.assertEqual(sh['parallel_coding_waves'], 2)
        self.assertAlmostEqual(sh['straggler_ratio_median'], 2.5, places=5)

        self.assertEqual(sh['redundant_ops_retry_blocked_count'], 1)
        self.assertEqual(sh['consecutive_unchanged_ops_retries'], 1)
        self.assertEqual(bsh['consecutive_unchanged_ops_retries'], 1)
        self.assertEqual(sh['auto_chained_steps'], 1)
        self.assertEqual(bsh['auto_chained_steps'], 0)

        md = eval_team_health.render_markdown(report)
        self.assertIn('## 关键路径耗时健康度 (Critical-Path Speed Health)', md)
        self.assertIn('主控耗时占比 (`3-1`/`2-2`非审)', md)
        self.assertIn('升级交接中位开销 (`2-2`+`3-1`)', md)
        self.assertIn('并行编码拖尾比中位数', md)
        self.assertIn('连续无变更空转运维重试', md)
        self.assertIn('冗余运维重试拦截', md)
        self.assertIn('自动串联步数 / 省去主控唤醒 (`auto_chained`)', md)
        self.assertIn('自动串联省去唤醒 1 次', md)
        self.assertIn('<= 25.0%', md)
        self.assertIn('<= 3.0m', md)
        self.assertIn('<= 2.00x', md)


if __name__ == '__main__':
    unittest.main()

class ExplicitAidenRoleTests(_IsolatedAidenTestCase):
    def role(self, rid):
        preset = next(p for p in teams.load_default_team_catalog()['presets'] if p['id'] == 'tiered-dev')
        role = next(r for r in preset['roles'] if r['id'] == rid)
        if rid == 'operator':
            role = dict(role, model='aiden_gw/gpt-6.1-terra', model_provider='aiden_gw',
                        fallback_channels=[dict(model='gpt-6.1-terra', model_provider='', codex_profile='', effort='medium')])
        else:
            role = dict(role, fallback_channels=[dict(model='gpt-6.2-sol', model_provider='',
                        codex_profile='', effort='medium')])
        return preset, role

    def test_preflight_all_execution_roles_and_official_harness(self):
        for rid in ('2-1', '1-2', 'operator', 'qa'):
            for reason in ('available', 'no_aiden_gw', 'cooldown', 'aiden_gw_unavailable', 'low_quota'):
                with self.subTest(rid=rid, reason=reason):
                    cfg, role = self.role(rid)
                    wire = role['model'].split('/', 1)[1]
                    route = dict(available=reason == 'available', reason=reason, model=role['model'], wire_model=wire)
                    with patch.object(app_server_bridge, 'resolve_aiden_model_availability', return_value=route), \
                         patch.object(team_orchestrator, '_get_session_aiden_degradation', return_value=([], [])), \
                         patch.object(team_orchestrator, '_mark_session_aiden_degraded'), \
                         patch.object(teams, 'append_ledger_entry') as ledger, \
                         patch.object(team_orchestrator, '_execute_role_step_once', return_value={}) as execute:
                        team_orchestrator._execute_role_step(self.board, 'explicit-'+rid, cfg, role, '任务')
                        effective = execute.call_args.args[3]
                        options = execute.call_args.kwargs
                        if reason == 'available':
                            self.assertEqual(effective['model'], role['model'])
                            self.assertEqual(effective['model_provider'], 'aiden_gw')
                            self.assertEqual(options['harness_override'], 'cli')
                        else:
                            self.assertEqual(effective['model'], 'gpt-6.1-terra' if rid == 'operator' else 'gpt-6.2-sol')
                            self.assertEqual(effective['model_provider'], '')
                            self.assertEqual(effective['codex_profile'], '')
                            self.assertIsNone(options['harness_override'])
                            if rid == 'operator':
                                self.assertEqual(effective['harness'], 'app')
                            if reason == 'no_aiden_gw':
                                ledger.assert_not_called()
                                self.assertNotIn('aiden_fallback_from', effective)
                            else:
                                self.assertEqual(effective['aiden_route_tier'], 'official')
                                ledger.assert_called_once()

    def test_runtime_failure_restores_explicit_local_model_and_native_override(self):
        for rid in ('2-1', '1-2', 'operator', 'qa'):
            cfg, role = self.role(rid)
            route = dict(available=True, reason='available', model=role['model'], wire_model=role['model'].split('/')[1])
            with patch.object(app_server_bridge, 'resolve_aiden_model_availability', return_value=route), \
                 patch.object(team_orchestrator, '_get_session_aiden_degradation', return_value=([], [])), \
                 patch.object(team_orchestrator, '_mark_session_aiden_degraded') as degraded, \
                 patch.object(teams, 'append_ledger_entry'), \
                 patch.object(team_orchestrator, '_execute_role_step_once', side_effect=[RuntimeError('429 quota exceeded'), {}]) as execute:
                team_orchestrator._execute_role_step(self.board, 'runtime-'+rid, cfg, role, '任务', harness_override='app')
                effective = execute.call_args.args[3]
                self.assertEqual(effective['model'], 'gpt-6.1-terra' if rid == 'operator' else 'gpt-6.2-sol')
                self.assertEqual(effective['model_provider'], '')
                self.assertEqual(execute.call_args.kwargs['harness_override'], 'app')
                self.assertEqual(execute.call_count, 2)
                self.assertTrue(degraded.called)
                self.assertTrue(app_server_bridge.is_aiden_model_in_cooldown(role['model']))

    def test_session_degraded_role_does_not_return_to_aiden(self):
        cfg, role = self.role('operator')
        route = dict(available=True, reason='available', model=role['model'], wire_model='gpt-6.1-terra')
        with patch.object(app_server_bridge, 'resolve_aiden_model_availability', return_value=route), \
             patch.object(team_orchestrator, '_get_session_aiden_degradation', return_value=(['aiden_codex'], [])), \
             patch.object(team_orchestrator, '_mark_session_aiden_degraded'), \
             patch.object(teams, 'append_ledger_entry'), \
             patch.object(team_orchestrator, '_execute_role_step_once', return_value={}) as execute:
            team_orchestrator._execute_role_step(self.board, 'sticky', cfg, role, '任务')
            self.assertEqual(execute.call_args.args[3]['model'], 'gpt-6.1-terra')

    def test_generic_model_availability_checks_terra_sol_and_does_not_probe_unconfigured(self):
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids') as models:
            self.assertEqual(app_server_bridge.resolve_aiden_model_availability('aiden_gw/gpt-6.1-terra')['reason'], 'no_aiden_gw')
            models.assert_not_called()
        for wire in ('gpt-6.1-terra', 'gpt-6.1-sol'):
            with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
                 patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value={wire}), \
                 patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=30):
                self.assertTrue(app_server_bridge.resolve_aiden_model_availability('aiden_gw/'+wire)['available'])
                self.assertEqual(app_server_bridge.resolve_aiden_model_availability('aiden_gw/'+wire, exclude_models=[wire])['reason'], 'excluded')

    def test_generic_model_gateway_start_cooldown_missing_and_quota(self):
        wire = 'gpt-6.1-terra'
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:23456/v1'), \
             patch.object(app_server_bridge, '_loopback_listening', return_value=False), \
             patch.object(app_server_bridge, '_ensure_aiden_gateway_singleflight', return_value=True) as start, \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value={wire}) as models, \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=None):
            self.assertTrue(app_server_bridge.resolve_aiden_model_availability(wire)['available'])
            start.assert_called_once()
            models.assert_called_once_with(force=True)
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='http://gateway.test'), \
             patch.object(app_server_bridge, 'aiden_gateway_raw_model_ids', return_value={wire}) as models, \
             patch.object(app_server_bridge, '_aiden_model_quota_available_percent', return_value=1):
            self.assertEqual(app_server_bridge.resolve_aiden_model_availability(wire)['reason'], 'low_quota')
            models.return_value = {'another-model'}
            self.assertEqual(app_server_bridge.resolve_aiden_model_availability(wire)['reason'], 'model_missing')
            models.return_value = set()
            self.assertEqual(app_server_bridge.resolve_aiden_model_availability(wire)['reason'], 'aiden_gw_unavailable')
            app_server_bridge.mark_aiden_model_cooldown('aiden_gw/'+wire)
            self.assertEqual(app_server_bridge.resolve_aiden_model_availability(wire)['reason'], 'cooldown')

    def test_explicit_contract_works_for_custom_preset_role_and_checkpoint(self):
        cfg, original = self.role('operator')
        cfg = dict(cfg, id='my-private-team', coordinator_role='custom', entry_role='custom')
        role = dict(original, id='custom', mention='custom')
        cfg['roles'] = [role]
        route = dict(available=True, reason='available', model=role['model'], wire_model='gpt-6.1-terra')
        with patch.object(app_server_bridge, 'resolve_aiden_model_availability', return_value=route), \
             patch.object(team_orchestrator, '_get_session_aiden_degradation', return_value=([], [])), \
             patch.object(team_orchestrator, '_execute_role_step_once', return_value={}) as execute:
            team_orchestrator._execute_role_step(self.board, 'custom', cfg, role, '任务')
            self.assertEqual(execute.call_args.args[3]['model'], role['model'])
            self.assertEqual(team_orchestrator._required_native_hosts_for_checkpoint(cfg, {}, root_sid='custom'), [])
            route['available'] = False
            route['reason'] = 'no_aiden_gw'
            self.assertEqual(team_orchestrator._required_native_hosts_for_checkpoint(cfg, {}, root_sid='custom'), ['codex'])


class ExplicitAiuFallbackTests(_IsolatedAidenTestCase):
    def test_aiden_internal_preflight_and_runtime_fallback_do_not_lock_whole_channel(self):
        for runtime in (False, True):
            with self.subTest(runtime=runtime):
                cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev')
                role = next(r for r in cfg['roles'] if r['id'] == '2-1')
                sid = 'aiu-fallback-' + str(runtime)
                teams.enable_team_session(sid, cfg, virtual_root=True)
                app_server_bridge.clear_aiden_model_cooldowns()
                def availability(model, **kwargs):
                    available = (runtime and model not in (kwargs.get('exclude_models') or ())) or model == 'aiden_gw/aiu-gpt-6.1-sol'
                    return dict(available=available, reason='available' if available else 'low_quota',
                                model=model, wire_model=model.removeprefix('aiden_gw/'))
                with patch.object(app_server_bridge, 'resolve_aiden_model_availability', side_effect=availability), \
                     patch.object(teams, 'append_ledger_entry'), \
                     patch.object(team_orchestrator, '_execute_role_step_once',
                        side_effect=[RuntimeError('429 quota exceeded'), 'ok'] if runtime else ['ok']) as run:
                    self.assertEqual(team_orchestrator._execute_role_step(self.board, sid, cfg, role, '任务'), 'ok')
                effective = run.call_args.args[3]
                self.assertEqual(effective['model'], 'aiden_gw/aiu-gpt-6.1-sol')
                self.assertEqual(effective['aiden_route_tier'], 'aiden_fallback')
                self.assertEqual(effective['aiden_fallback_from'], role['model'])
                channels, models = team_orchestrator._get_session_aiden_degradation(sid)
                self.assertNotIn('aiden_codex', channels)
                if runtime:
                    self.assertIn(role['model'], models)
                # Next step uses AIU rather than skipping the whole Aiden channel.
                with patch.object(app_server_bridge, 'resolve_aiden_model_availability', side_effect=availability), \
                     patch.object(teams, 'append_ledger_entry'), \
                     patch.object(team_orchestrator, '_execute_role_step_once', return_value='next') as again:
                    self.assertEqual(team_orchestrator._execute_role_step(self.board, sid, cfg, role, '下一步'), 'next')
                    self.assertEqual(again.call_args.args[3]['model'], 'aiden_gw/aiu-gpt-6.1-sol')
