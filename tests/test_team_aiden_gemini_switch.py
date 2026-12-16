"""Offline regression coverage for the per-device team Gemini gateway switch."""
from copy import deepcopy
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

from tests import test_team_aiden_61_routing_and_eval as fixtures

import app_server_bridge as bridge
from tatai import storage
from tatai.core import events, final_gate, team_orchestrator as orchestrator, teams
from tatai.hosts.antigravity import state


ENDPOINT = '/api/teams/aiden-gemini'
MODEL = 'aiden_gw/gemini-4-neon'
WIRE_MODEL = 'gemini-4-neon'


class StateTests(unittest.TestCase):
    def test_default_read_does_not_create_db_or_migrate_legacy_files(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            legacy = data / 'antigravity-transport.json'
            legacy.write_text('{"mode":"cli"}', encoding='utf-8')
            self.assertFalse(state.get_team_aiden_gemini_enabled(data))
            self.assertEqual(list(data.iterdir()), [legacy])
            for invalid in (None, 0, 1, 'true', [], {}):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    state.set_team_aiden_gemini_enabled(invalid, data)
            self.assertEqual(list(data.iterdir()), [legacy])

    def test_persisted_boolean_and_cache_refresh_after_external_wal_write(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            self.assertTrue(state.set_team_aiden_gemini_enabled(True, data))
            self.assertTrue(state.get_team_aiden_gemini_enabled(data))
            with patch.object(state, '_read_kv', side_effect=AssertionError('cached read should avoid SQLite')):
                self.assertTrue(state.get_team_aiden_gemini_enabled(data))
            stored = storage.get_kv(data, state.TEAM_AIDEN_GEMINI_KV_KEY)
            self.assertIs(stored['enabled'], True)
            self.assertIsInstance(stored['updated_at'], float)
            storage.set_kv(data, state.TEAM_AIDEN_GEMINI_KV_KEY, {'enabled': False})
            self.assertFalse(state.get_team_aiden_gemini_enabled(data))
            storage.set_kv(data, state.TEAM_AIDEN_GEMINI_KV_KEY, {'enabled': 1})
            self.assertFalse(state.get_team_aiden_gemini_enabled(data))
            self.assertFalse(state.set_team_aiden_gemini_enabled(False, data))


class GatewayRouteTests(unittest.TestCase):
    def setUp(self):
        bridge.clear_aiden_model_cooldowns()
        self.addCleanup(bridge.clear_aiden_model_cooldowns)
        config = patch.object(bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:24336/v1')
        self.config = config.start()
        self.addCleanup(config.stop)

    def test_live_route_checks_neon_and_minimum_quota_and_fails_open(self):
        with patch.object(bridge, '_loopback_listening', return_value=True), \
             patch.object(bridge, 'aiden_gateway_raw_model_ids', return_value={WIRE_MODEL}) as models, \
             patch.object(bridge, '_aiden_model_quota_available_percent') as quota:
            for percent, available, reason in ((1.9, False, 'low_quota'), (2.0, True, 'available'),
                                               (None, True, 'available')):
                with self.subTest(percent=percent):
                    quota.return_value = percent
                    route = bridge.resolve_aiden_gemini_route()
                    self.assertEqual(route, {
                        'available': available, 'reason': reason, 'model': MODEL, 'wire_model': WIRE_MODEL,
                        'provider': 'aiden_gw', 'tier': 'aiden_gemini',
                    })
                    quota.assert_called_with(self.config.return_value, WIRE_MODEL)
            models.return_value = {'gpt-6.1-sol'}
            self.assertEqual(bridge.resolve_aiden_gemini_route()['reason'], 'model_missing')
            models.return_value = set()
            self.assertEqual(bridge.resolve_aiden_gemini_route()['reason'], 'aiden_gw_unavailable')

    def test_offline_loopback_starts_only_when_requested_and_refreshes_discovery(self):
        with patch.object(bridge, '_loopback_listening', return_value=False), \
             patch.object(bridge, '_ensure_aiden_gateway_running', return_value=True) as start, \
             patch.object(bridge, 'aiden_gateway_raw_model_ids', return_value={WIRE_MODEL}) as models, \
             patch.object(bridge, '_aiden_model_quota_available_percent', return_value=None):
            self.assertEqual(bridge.resolve_aiden_gemini_route()['reason'], 'aiden_gw_unavailable')
            start.assert_not_called()
            models.assert_not_called()
            self.assertTrue(bridge.resolve_aiden_gemini_route(ensure_running=True)['available'])
            start.assert_called_once_with(self.config.return_value)
            models.assert_called_once_with(force=True)
            start.return_value = False
            self.assertEqual(bridge.resolve_aiden_gemini_route(ensure_running=True)['reason'], 'aiden_gw_unavailable')

    def test_exclusion_cooldown_and_missing_config_do_not_probe_gateway(self):
        with patch.object(bridge, '_loopback_listening') as listening:
            for model in (MODEL.upper(), WIRE_MODEL):
                self.assertEqual(bridge.resolve_aiden_gemini_route(exclude_models=[model])['reason'], 'excluded')
            bridge.mark_aiden_model_cooldown(MODEL)
            self.assertEqual(bridge.resolve_aiden_gemini_route()['reason'], 'cooldown')
            self.config.return_value = None
            self.assertEqual(bridge.resolve_aiden_gemini_route()['reason'], 'no_aiden_gw')
            listening.assert_not_called()


class HttpTests(fixtures._IsolatedAidenTestCase):
    def setUp(self):
        super().setUp()
        self.thread = Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.board.shutdown()
        self.thread.join(timeout=2)
        super().tearDown()

    def request(self, method='GET', path=ENDPOINT, payload=None, *, remote=False, origin=None):
        headers = {'Content-Type': 'application/json'}
        if remote:
            headers.update({
                'X-Tatai-Principal': 'remote-device', 'X-Tatai-Device-Id': 'A' * 43,
                'X-Tatai-Connector-Token': self.board.connector_token,
            })
        else:
            headers['X-Board-Token'] = self.board.token
        if origin:
            headers['Origin'] = origin
        conn = HTTPConnection(*self.board.server_address, timeout=5)
        try:
            conn.request(method, path, json.dumps(payload).encode() if payload is not None else None, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_local_status_validation_switch_and_summary_are_side_effect_free_on_get(self):
        with patch.object(bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:24336/v1'), \
             patch.object(bridge, 'resolve_codex_cli', return_value='/fake/codex'), \
             patch.object(bridge, '_ensure_aiden_gateway_running') as startup, \
             patch.object(bridge, '_fetch_aiden_json') as network:
            status, data = self.request()
            self.assertEqual((status, data), (200, {
                'enabled': False, 'available': True, 'active': False, 'gateway_configured': True,
                'codex_cli_available': True, 'model': MODEL, 'wire_model': WIRE_MODEL, 'reason': '',
            }))
            initial_seq = self.board.event_seq
            for payload in ({}, {'enabled': 0}, {'enabled': 'true'}, ['true']):
                self.assertEqual(self.request('POST', payload=payload)[0], 400)
            self.assertEqual(self.request('POST', payload={'enabled': True}, origin='https://invalid.test')[0], 403)
            self.assertEqual(self.board.event_seq, initial_seq)
            before = events.board_signature(self.board)
            status, data = self.request('POST', payload={'enabled': True})
            self.assertEqual(status, 200)
            self.assertTrue(data['ok'] and data['active'])
            self.assertEqual(self.board.event_seq, initial_seq + 1)
            self.assertNotEqual(events.board_signature(self.board), before)
            status, summary = self.request(path='/api/summary')
            self.assertEqual(status, 200)
            self.assertEqual(summary['hosts']['antigravity']['team_aiden_gemini'], self.request()[1])
            startup.assert_not_called()
            network.assert_not_called()

    def test_unavailable_enable_is_rejected_and_disable_is_allowed(self):
        for config, executable, reason in (
            (None, '/fake/codex', '未配置 Aiden 网关'),
            ('http://127.0.0.1:24336/v1', None, '找不到 Codex CLI'),
        ):
            with self.subTest(reason=reason), patch.object(bridge, '_read_aiden_gw_config', return_value=config), \
                 patch.object(bridge, 'resolve_codex_cli', return_value=executable):
                status, data = self.request('POST', payload={'enabled': True})
                self.assertEqual(status, 400)
                self.assertTrue(data['error'])
                self.assertIn(reason, data['message'])
                state.set_team_aiden_gemini_enabled(True, self.data)
                _, data = self.request()
                self.assertTrue(data['enabled'])
                self.assertFalse(data['available'] or data['active'])
                status, data = self.request('POST', payload={'enabled': False})
                self.assertEqual(status, 200)
                self.assertFalse(data['enabled'])

    def test_authenticated_remote_device_can_read_and_needs_global_permission_to_write(self):
        with patch.object(bridge, '_read_aiden_gw_config', return_value='http://127.0.0.1:24336/v1'), \
             patch.object(bridge, 'resolve_codex_cli', return_value='/fake/codex'):
            self.assertEqual(self.request(remote=True)[0], 200)
            status, data = self.request('POST', payload={'enabled': True}, remote=True)
            self.assertEqual((status, data['error']), (403, 'forbidden'))
            self.board.permissions.update(allow_remote_settings=True)
            status, data = self.request('POST', payload={'enabled': True}, remote=True)
            self.assertEqual(status, 200)
            self.assertTrue(data['active'])


class OrchestratorTests(fixtures._IsolatedAidenTestCase):
    def setUp(self):
        super().setUp()
        self.cfg = teams.validate_team_config(teams.tiered_dev_preset())
        self.roles = {r['id']: r for r in teams.active_roles(self.cfg)}
        self.root_sid = 'team-aiden-gemini-root'
        self.board.sessions[self.root_sid] = {
            'session_id': self.root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        gateway_patches = (
            patch.object(bridge, '_read_aiden_gw_config', return_value='http://aiden.test/v1'),
            patch.object(bridge, 'aiden_gateway_raw_model_ids', return_value={WIRE_MODEL}),
            patch.object(bridge, '_aiden_model_quota_available_percent', return_value=10.0),
            patch.object(orchestrator, 'resolve_codex_cli', return_value='/fake/codex'),
        )
        for patcher in gateway_patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        state.set_team_aiden_gemini_enabled(True, self.data)
        teams.enable_team_session(self.root_sid, self.cfg, virtual_root=True)

    def execute(self, role, *, cfg=None, **kwargs):
        return orchestrator._execute_role_step(self.board, self.root_sid, cfg or self.cfg, role, '执行编队工单', **kwargs)

    def test_runtime_routing_covers_controllers_review_research_pipeline_and_custom_roles(self):
        before = deepcopy(self.cfg)
        gemini_research_cfg = dict(
            self.cfg,
            research_route={
                'mode': 'custom', 'host': 'antigravity', 'harness': 'auto',
                'model': 'gemini-4-neon-medium', 'effort': 'medium',
            },
        )
        research = orchestrator._apply_level_and_mode_routing(
            self.roles['1-2'], action_mode='research', team_cfg=gemini_research_cfg,
        )
        self.assertEqual(research['host'], 'antigravity')
        review = dict(self.roles['2-2'], action_mode='review', permission_mode='read_only')
        custom = dict(self.roles['3-1'], id='custom', model='gemini-4-carbon-high', effort='low')
        lead = dict(self.roles['3-1'], id='lead')
        cases = (
            (self.roles['3-1'], self.cfg, 'xhigh', {'dynamic_controller': True}),
            (self.roles['2-2'], self.cfg, 'high', {'allow_delegation': True}),
            (lead, dict(self.cfg, coordinator_role='lead'), 'xhigh', {'dynamic_controller': True}),
            (review, self.cfg, 'medium', {'effort_override': 'medium'}),
            (research, self.cfg, 'medium', {}),
            (custom, dict(self.cfg, mode='pipeline'), 'low', {'step_index': 1}),
        )
        with patch.object(orchestrator, '_execute_role_step_once', return_value='result') as run:
            for role, cfg, effort, kwargs in cases:
                with self.subTest(role=role['id'], action=role.get('action_mode'), mode=cfg['mode']):
                    self.assertEqual(self.execute(role, cfg=cfg, harness_override='app', codex_options=('stale', 'high'), **kwargs), 'result')
                    routed = run.call_args.args[3]
                    self.assertEqual((routed['host'], routed['harness'], routed['model'], routed['effort']),
                                     ('codex', 'cli', MODEL, effort))
                    self.assertEqual(routed['aiden_gemini_origin_host'], 'antigravity')
                    self.assertEqual(routed['aiden_gemini_origin_model'], role['model'])
                    self.assertEqual(routed['permission_mode'], role['permission_mode'])
                    self.assertIsNone(run.call_args.kwargs['harness_override'])
                    self.assertIsNone(run.call_args.kwargs['codex_options'])
        self.assertEqual(self.cfg, before)
        self.assertEqual(teams.get_team_session(self.root_sid)['config'], before)

    def test_effort_normalization_for_native_model_suffixes_and_explicit_dials(self):
        for model, effort, expected in (
            ('gemini-4-neon-xhigh', '', 'xhigh'), ('gemini-4-neon-high', None, 'high'),
            ('gemini-4-neon-medium', '', 'medium'), ('gemini-other', None, 'medium'),
            ('gemini-4-neon-high', 'low', 'low'), ('gemini-other', 'max', 'xhigh'),
            ('gemini-other', 'minimal', 'low'), ('gemini-other', 'invalid', 'medium'),
        ):
            with self.subTest(model=model, effort=effort):
                self.assertEqual(orchestrator._extract_antigravity_effort(model, effort), expected)

    def test_switch_off_workflow_actor_and_existing_failovers_bypass_gateway(self):
        role = self.roles['3-1']
        with patch.object(bridge, 'resolve_aiden_gemini_route') as resolve, \
             patch.object(orchestrator, '_execute_role_step_once', return_value='result') as run:
            self.execute(role, root_req_id='workflow_bound', dynamic_controller=True)
            self.assertIs(run.call_args.args[3], role)
            for excluded in (self.roles['2-1'], dict(role, model='claude-sonnet'),
                             dict(role, aiden_gemini_fallback_from=MODEL),
                             dict(role, failover_from_host='claude')):
                self.execute(excluded)
                self.assertIs(run.call_args.args[3], excluded)
            state.set_team_aiden_gemini_enabled(False, self.data)
            self.execute(role, dynamic_controller=True, harness_override='app')
            self.assertIs(run.call_args.args[3], role)
            self.assertEqual(run.call_args.kwargs['harness_override'], 'app')
            resolve.assert_not_called()

    def test_gateway_attempt_errors_restore_native_role_and_cool_down_only_gemini(self):
        role = self.roles['3-1']
        for idx, failure in enumerate((RuntimeError('HTTP 429: quota exceeded'), RuntimeError('网关排队超时'),
                                       bridge.BridgeError('找不到 Codex CLI'), OSError('Connection refused'))):
            sid = f'{self.root_sid}-err-{idx}'
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
            }
            teams.enable_team_session(sid, self.cfg, virtual_root=True)
            with self.subTest(failure=failure), \
                 patch.object(orchestrator, '_execute_role_step_once', side_effect=(failure, 'native', 'sticky')) as run, \
                 patch.object(bridge, 'resolve_aiden_61_route') as gpt, \
                 patch.object(orchestrator, 'mark_host_quota_exhausted') as mark_host:
                bridge.clear_aiden_model_cooldowns()
                result = orchestrator._execute_role_step(
                    self.board, sid, self.cfg, role, '执行编队工单',
                    dynamic_controller=True, effort_override='medium', harness_override='app',
                )
                self.assertEqual(result, 'native')
                routed, restored = [call.args[3] for call in run.call_args_list]
                self.assertEqual((routed['model'], routed['effort']), (MODEL, 'medium'))
                self.assertEqual(restored, dict(role, aiden_gemini_fallback_from=MODEL))
                self.assertEqual(run.call_args.kwargs['effort_override'], 'medium')
                self.assertEqual(run.call_args.kwargs['harness_override'], 'app')
                self.assertTrue(bridge.is_aiden_model_in_cooldown(MODEL))
                self.assertFalse(bridge.is_aiden_model_in_cooldown(bridge.AIDEN_61_PRIMARY_MODEL))
                # Even after global cooldown clears, THIS session NEVER switches back to Aiden Gemini (P6).
                bridge.clear_aiden_model_cooldowns()
                self.assertEqual(
                    orchestrator._execute_role_step(self.board, sid, self.cfg, role, '后续步骤'),
                    'sticky',
                )
                self.assertIs(run.call_args.args[3], role)
                gpt.assert_not_called()
                mark_host.assert_not_called()
                entry = teams.list_ledger_entries(sid)[-1]
                self.assertEqual(entry['meta']['kind'], 'aiden_gemini_fallback')
                self.assertTrue(entry['meta'].get('session_sticky_degraded'))
                self.assertEqual((entry['meta']['from_model'], entry['meta']['to_model']), (MODEL, role['model']))

    def test_preflight_unavailable_routes_run_native_and_record_cooldown(self):
        role = self.roles['2-2']
        for idx, (missing_cli, unavailable) in enumerate((
            (False, 'low_quota'), (False, 'aiden_gw_unavailable'),
            (False, 'model_missing'), (True, 'codex_cli_unavailable'),
        )):
            sid = f'{self.root_sid}-pre-{idx}'
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
            }
            teams.enable_team_session(sid, self.cfg, virtual_root=True)
            with self.subTest(unavailable=unavailable), \
                 patch.object(orchestrator, '_is_codex_cli_available', return_value=not missing_cli), \
                 patch.object(bridge, 'resolve_aiden_gemini_route', return_value={'available': False, 'reason': unavailable}), \
                 patch.object(orchestrator, '_execute_role_step_once', return_value='local') as run, \
                 patch.object(bridge, 'resolve_aiden_61_route') as gpt, \
                 patch.object(orchestrator, 'mark_host_quota_exhausted') as mark_host:
                bridge.clear_aiden_model_cooldowns()
                self.assertEqual(orchestrator._execute_role_step(self.board, sid, self.cfg, role, '执行编队工单'), 'local')
                run.assert_called_once()
                self.assertEqual(run.call_args.args[3], dict(role, aiden_gemini_fallback_from=MODEL))
                self.assertTrue(bridge.is_aiden_model_in_cooldown(MODEL))
                self.assertEqual(teams.list_ledger_entries(sid)[-1]['meta']['kind'], 'aiden_gemini_fallback')
                gpt.assert_not_called()
                mark_host.assert_not_called()

    def test_session_sticky_aiden_gemini_locks_only_degraded_session_not_new_sessions(self):
        role = self.roles['3-1']
        fresh_sid = 'team-aiden-gemini-fresh'
        self.board.sessions[fresh_sid] = {
            'session_id': fresh_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        teams.enable_team_session(fresh_sid, self.cfg, virtual_root=True)
        with patch.object(orchestrator, '_execute_role_step_once', side_effect=(RuntimeError('HTTP 429'), 'native', 'stay-native', 'new-session-aiden')) as run:
            self.assertEqual(self.execute(role, dynamic_controller=True), 'native')
            # Clear global cooldown (simulating arbitrarily long elapsed time / recovery).
            bridge.clear_aiden_model_cooldowns()
            # Same degraded session MUST stay on local Antigravity and require native app on checkpoint.
            self.assertEqual(self.execute(role, dynamic_controller=True), 'stay-native')
            self.assertEqual(run.call_args.args[3]['host'], 'antigravity')
            state.set_antigravity_transport_mode('app', self.data)
            self.assertEqual(
                orchestrator._required_native_hosts_for_checkpoint(
                    self.cfg, {'dynamic_resume_role_id': '3-1'}, root_sid=self.root_sid,
                ),
                ['antigravity'],
            )
            # Brand-new session still uses Aiden Gemini normally.
            self.assertEqual(
                orchestrator._execute_role_step(self.board, fresh_sid, self.cfg, role, '新会话首步', dynamic_controller=True),
                'new-session-aiden',
            )
            self.assertEqual(run.call_args.args[3]['model'], MODEL)

    def test_degraded_aiden_gemini_returns_on_next_turn_after_passive_recovery_and_isolates_channels(self):
        role = self.roles['3-1']
        fresh_sid = 'team-aiden-gemini-peer-ok'
        self.board.sessions[fresh_sid] = {
            'session_id': fresh_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        teams.enable_team_session(fresh_sid, self.cfg, virtual_root=True)
        with patch.object(
            orchestrator, '_execute_role_step_once',
            side_effect=(RuntimeError('HTTP 429'), 'native-1', 'peer-ok', 'mid-turn-stay-native', 'next-turn-aiden'),
        ) as run:
            # 1. Degrade root_sid to local Antigravity.
            self.assertEqual(self.execute(role, dynamic_controller=True), 'native-1')
            # 2. Aiden Codex recovery MUST NOT unlock Aiden Gemini!
            bridge.record_aiden_recovery(channel='aiden_codex', model='aiden_gw/gpt-6.1-sol', reason='success', at=time.time() + 10)
            self.assertEqual(
                orchestrator._reconcile_session_aiden_recovery_for_new_turn(self.root_sid),
                {'unlocked_channels': [], 'unlocked_models': []},
            )
            # 3. Another session succeeds on Aiden Gemini (passive signal 1).
            bridge.clear_aiden_model_cooldowns()
            self.assertEqual(
                orchestrator._execute_role_step(self.board, fresh_sid, self.cfg, role, '新会话成功', dynamic_controller=True),
                'peer-ok',
            )
            self.assertEqual(run.call_args.args[3]['model'], MODEL)
            # 4. Within the SAME turn (before turn-boundary reconcile), degraded root_sid STILL stays on local Antigravity.
            self.assertEqual(self.execute(role, dynamic_controller=True), 'mid-turn-stay-native')
            self.assertEqual(run.call_args.args[3]['host'], 'antigravity')
            # 5. At the start of a NEW user turn, passive recovery unlocks root_sid -> returns to Aiden Gemini!
            unlocked = orchestrator._reconcile_session_aiden_recovery_for_new_turn(self.root_sid)
            self.assertEqual(unlocked['unlocked_channels'], ['aiden_gemini'])
            self.assertEqual(self.execute(role, dynamic_controller=True), 'next-turn-aiden')
            self.assertEqual(run.call_args.args[3]['model'], MODEL)

    def test_aiden_gemini_24h_quota_threshold_gates_passive_recovery(self):
        orchestrator._mark_session_aiden_degraded(
            self.root_sid, channel='aiden_gemini', model=MODEL, at=1000.0,
        )
        # Stale recovery timestamp (before degradation) must not unlock.
        bridge.record_aiden_recovery(channel='aiden_gemini', model=MODEL, reason='success', at=900.0)
        self.assertEqual(
            orchestrator._reconcile_session_aiden_recovery_for_new_turn(self.root_sid)['unlocked_channels'], [],
        )
        # Low 24h quota (10% < 15% safe threshold) must not record recovery.
        with patch.object(bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(bridge, '_is_loopback_base_url', return_value=False), \
             patch.object(bridge, '_fetch_aiden_json', return_value={'data': [{'model': 'gemini-4-neon', 'quota_available_percent': 10.0}]}):
            res_low = bridge.aiden_model_usage_limits('gemini-4-neon')
        self.assertEqual(res_low['windows'][0]['remainingPercent'], 10.0)
        self.assertEqual(
            orchestrator._reconcile_session_aiden_recovery_for_new_turn(self.root_sid)['unlocked_channels'], [],
        )
        # Recovered 24h quota (80% >= 15% safe threshold) records passive recovery -> unlocks on next turn!
        with patch.object(bridge, '_read_aiden_gw_config', return_value='http://aiden.local'), \
             patch.object(bridge, '_is_loopback_base_url', return_value=False), \
             patch.object(bridge, '_fetch_aiden_json', return_value={'data': [{'model': 'gemini-4-neon', 'quota_available_percent': 80.0}]}):
            res_ok = bridge.aiden_model_usage_limits('gemini-4-neon')
        self.assertEqual(res_ok['windows'][0]['remainingPercent'], 80.0)
        unlocked = orchestrator._reconcile_session_aiden_recovery_for_new_turn(self.root_sid)
        self.assertEqual(unlocked['unlocked_channels'], ['aiden_gemini'])
        self.assertEqual(orchestrator._get_session_aiden_degradation(self.root_sid), (set(), set()))

    def test_checkpoint_requires_native_app_only_when_the_selected_route_needs_it(self):
        state.set_antigravity_transport_mode('app', self.data)
        checkpoint = {'dynamic_resume_role_id': '3-1'}
        self.assertEqual(orchestrator._required_native_hosts_for_checkpoint(self.cfg, checkpoint), [])
        workflow = dict(checkpoint, workflow_turn_id='workflow_bound')
        self.assertEqual(orchestrator._required_native_hosts_for_checkpoint(self.cfg, workflow), ['antigravity'])
        pipeline = {'pending_stage_plan': [{'role_id': '2-2'}], 'next_stage_index': 0}
        self.assertEqual(orchestrator._required_native_hosts_for_checkpoint(dict(self.cfg, mode='pipeline'), pipeline), [])
        with patch.object(bridge, '_read_aiden_gw_config', return_value=None):
            self.assertEqual(orchestrator._required_native_hosts_for_checkpoint(self.cfg, checkpoint), ['antigravity'])
        state.set_team_aiden_gemini_enabled(False, self.data)
        self.assertEqual(orchestrator._required_native_hosts_for_checkpoint(self.cfg, checkpoint), ['antigravity'])

    def test_model_provider_change_rotates_workers_coordinators_and_non_workflow_roots(self):
        cases = (
            ('worker', self.roles['2-2'], 'old-thread', {'allow_delegation': False}),
            ('coordinator', self.roles['3-1'], 'old-thread', {'dynamic_controller': True}),
            ('root', self.roles['3-1'], self.root_sid, {'dynamic_controller': True}),
        )
        for label, role, old_sid, opts in cases:
            with self.subTest(label=label):
                teams.bind_worker_session(self.root_sid, role['id'], old_sid, 'codex', app_model='gpt-6.2-sol')
                result = self.execute(role, worker_executor=lambda *_: ('工单完成', f'gemini-{label}'), **opts)
                self.assertEqual(result['reply_meta']['rotation_reason'], 'model_provider_switch')
                self.assertEqual(result['reply_meta']['aiden_gemini_origin_host'], 'antigravity')
                self.assertEqual(teams.get_team_session(self.root_sid)['workers'][role['id']]['app_model'], MODEL)
        state.set_team_aiden_gemini_enabled(False, self.data)
        result = self.execute(self.roles['3-1'], dynamic_controller=True,
                              worker_executor=lambda *_: ('切回本地', 'new-native-thread'))
        self.assertEqual(result['reply_meta']['rotation_reason'], 'model_provider_switch')
        self.assertEqual(result['reply_meta']['host'], 'antigravity')

    def test_final_gate_uses_gemini_origin_for_cross_family_selection(self):
        role = self.roles['3-1']
        result = self.execute(role, dynamic_controller=True, worker_executor=lambda *_: ('工单完成', None))
        gate_cfg = dict(teams.normalize_final_gate(self.cfg.get('final_gate')), host='auto', enabled=True)
        cfg = dict(self.cfg, final_gate=gate_cfg)
        with patch.object(final_gate, 'classify_gate_mode', return_value='full'), \
             patch.object(final_gate, 'should_run_final_gate', return_value=True), \
             patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/fake/claude'), \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=True), \
             patch.object(final_gate, 'evaluate', return_value={'verdict': 'PASS', 'summary': '核验通过'}) as evaluate:
            orchestrator._audit_closing_reply(
                self.board, self.root_sid, cfg, role, result, gate_cfg, str(self.workspace),
                user_goal='执行工单并检查交付', turn_user_text='执行工单并检查交付',
                turn_start_seq=0, initial_workspace={}, round_number=1, stop_event=None,
            )
        self.assertEqual(evaluate.call_args.args[0]['host'], 'codex')
        self.assertEqual(evaluate.call_args.kwargs['coordinator_host'], 'antigravity')

    def test_checkpoint_attach_refuses_threads_from_another_provider(self):
        role = orchestrator._apply_aiden_gemini_override(self.roles['3-1'])
        attached_worker = {'worker_sid': 'previous-worker', 'host': 'codex', 'harness': 'cli'}
        with patch.object(orchestrator, '_extract_latest_assistant_reply', return_value='已完成') as read_reply:
            not_attached = orchestrator._try_attach_inflight_worker(
                self.board, self.root_sid, role, dict(attached_worker, app_model='gpt-6.2-sol'), None,
            )
            self.assertFalse(not_attached[-1])
            read_reply.assert_not_called()
            attached = orchestrator._try_attach_inflight_worker(
                self.board, self.root_sid, role, dict(attached_worker, app_model=MODEL), None,
            )
            self.assertEqual(attached, ('已完成', 'previous-worker', 0, 'cli', True))

    def test_lightweight_review_keeps_medium_on_gateway_for_custom_models(self):
        role = dict(self.roles['2-2'], model='gemini-custom-high', action_mode='review')
        with patch.object(orchestrator.review_guard, 'classify_review_tier', return_value={
            'tier': 'light', 'recommended_effort': 'medium',
        }):
            review = orchestrator._prepare_review_step_context(
                self.board, self.root_sid, str(self.workspace), 0, role, None, brief='审查代码',
            )
        result = self.execute(review['step_role'], worker_executor=lambda *_: ('通过', None))
        self.assertEqual(result['reply_meta']['effort'], 'medium')
