"""Workflow API uses the same board, follow-up transport and team ledger as the UI."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import sys
import threading
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import followup_outbox
import session_hosts
import trae_native_bridge
from tatai.core import hook_bridge, team_orchestrator, teams, transcripts, turn_triggers
from tatai.web.auth import Principal, authorize_request
from tatai.web.handlers import followups, workflow
from tests import test_board_http as board_fixture
from tests.test_multi_agent_teams import _wait_until

SID = board_fixture.SID
STATUS = '/internal/workflow/session-status'
TRIGGER = '/internal/workflow/trigger'


class WorkflowHTTPTests(TestCase):
    setUp = board_fixture.BoardHTTPTest.setUp
    stop = board_fixture.BoardHTTPTest.stop

    def call(self, path, payload=None, *, token=True, extra_headers=None):
        headers = dict(extra_headers or {})
        if token is True:
            token = self.board.token
        if token:
            headers['X-Board-Token'] = token
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=8)
        try:
            conn.request('GET' if payload is None else 'POST', path,
                         json.dumps(payload).encode() if payload is not None else None, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def trigger(self, request_id='dispatch-1', **fields):
        return self.call(TRIGGER, {
            'session_id': SID, 'request_id': request_id, 'prompt': '完整的工作流任务。',
            'display_text': '发送工作流任务', **fields,
        })

    def test_status_auth_aliases_and_busy(self):
        native = 'provider-native'
        self.board.sessions[SID].update(provider='antigravity', native_session_id=native, cwd='/workspace')
        for token in (False, 'wrong'):
            self.assertEqual(self.call(STATUS + '?session_id=' + SID, token=token)[0], 403)
            self.assertEqual(self.call(TRIGGER, {}, token=token)[0], 403)
        self.assertEqual(self.call(STATUS + '?session_id=' + SID, extra_headers={
            'Origin': f'http://127.0.0.1:{self.port}',
        })[0], 403)
        stranger = Mock(client_address=('192.0.2.1', 42))
        self.assertFalse(workflow._authorized(stranger))
        stranger.valid_local_tool.assert_not_called()
        for kind in ('remote_device', 'share_guest'):
            principal = Principal(kind=kind, is_local=False, via='relay', device_id='remote', authenticated=True)
            for method, url in [('GET', STATUS), ('POST', TRIGGER)]:
                self.assertEqual(authorize_request(method, url, principal, False).status, 403)
        self.assertEqual(self.call(STATUS)[0], 400)
        self.assertEqual(self.call(STATUS + '?session_id=missing')[1]['exists'], False)
        self.assertEqual(self.call(STATUS + '?session_id=' + native), (200, {
            'exists': True, 'session_id': SID, 'provider': 'antigravity', 'native_session_id': native,
            'cwd': '/workspace', 'status': 'completed', 'busy': False, 'team_enabled': False,
            'team_status': None,
        }))
        self.board.sessions[SID]['status'] = 'running'
        self.assertTrue(self.call(STATUS + '?session_id=' + SID)[1]['busy'])
        code, result = self.trigger()
        self.assertEqual(code, 409)
        self.assertEqual((result['ok'], result['busy']), (False, True))
        self.assertEqual(self.trigger(stage_mode='unsafe')[0], 400)
        self.assertEqual(self.trigger(session_id='unknown')[0], 404)

    def test_single_sessions_use_normal_followups_and_retains_full_prompt(self):
        for provider in ('codex', 'claude', 'antigravity', 'trae'):
            with self.subTest(provider=provider):
                self.board.sessions[SID].update(provider=provider, status='completed')
                self.board.followups.clear()
                with patch.object(followups, 'launch_cli_followup_spec') as cli_send, \
                     patch.object(followups, 'effective_antigravity_transport', return_value='cli'), \
                     patch.object(trae_native_bridge, 'TraeNativeBridge') as trae_bridge:
                    code, result = self.trigger(request_id=provider, stage_mode='readonly')
                    self.assertEqual(code, 202, result)
                    self.assertTrue(result['ok'])
                    self.assertEqual(result['outbox'][0]['text'], '发送工作流任务')
                    rid = result['client_request_id']
                    trigger = turn_triggers.load_session_triggers(SID, [rid])[rid]
                    self.assertEqual((trigger['kind'], trigger['prompt']), ('workflow', '完整的工作流任务。'))
                    raw = {'messages': [{'role': 'user', 'text': trigger['prompt'], 'request_id': rid}], 'revision': 0}
                    with patch.object(transcripts, 'read_raw_host_transcript', return_value=raw):
                        event, = transcripts.read_transcript(self.board, SID)['messages']
                    self.assertEqual((event['role'], event['kind']), ('event', 'system_trigger'))
                    rows = followup_outbox.list_unlanded_by_session(for_recovery=True)[SID]
                    row = next(row for row in rows if row['requestId'] == rid)
                    self.assertEqual(row['text'], '完整的工作流任务。')
                    self.assertTrue(row['workflow_read_only'])
                    if provider == 'trae':
                        trae_bridge.return_value.start.assert_called_once_with()
                        self.assertIn('完整的工作流任务。', trae_bridge.call_args.args[1])
                    else:
                        cli_send.assert_called_once()
                        args = cli_send.call_args.args
                        self.assertEqual(args[:2], (self.board, SID))
                        self.assertEqual(args[2]['provider'], provider)
                        self.assertIn('完整的工作流任务。', args[2]['prompt'])
                        self.assertTrue(args[2]['workflow_read_only'])
                        self.assertEqual(args[2]['input_kind'], 'workflow_internal')
                        self.assertEqual(args[2]['intent_source'], 'workflow')
                        self.assertEqual(args[2]['system_trigger'], trigger)
                    self.assertEqual(followup_outbox.reconcile(SID, [
                        {'role': 'user', 'text': '完整的工作流任务。'},
                    ]), 1)
                    self.board.followup_requests.clear()
                    duplicate = self.trigger(request_id=provider)
                    self.assertEqual(duplicate[0], 200)
                    self.assertTrue(duplicate[1]['deduplicated'])

    def test_workflow_prompt_can_exceed_the_interactive_composer_limit(self):
        text = '阶段正式任务' * 6000
        with patch.object(followups, 'launch_cli_followup_spec') as send:
            code, reply = self.trigger(prompt=text)
        self.assertEqual(code, 202, reply)
        self.assertEqual(send.call_args.args[2]['clean_prompt'], text)

    def test_concurrent_duplicate_never_dispatches_twice(self):
        with patch.object(followups, 'launch_cli_followup_spec') as send:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: self.trigger(), range(4)))
            self.assertEqual(sorted(code for code, _ in results), [200, 200, 200, 202])
            self.assertTrue(all(reply.get('deduplicated') for code, reply in results if code == 200))
            send.assert_called_once()
            code, body = self.trigger('another-request')
            self.assertEqual(code, 409)
            self.assertTrue(body['busy'])

    def test_status_recovers_landed_receipt_and_preserves_cancellation(self):
        request_id = 'restart-receipt'
        delivery_id = workflow._delivery_id(request_id)
        followup_outbox.upsert(delivery_id, SID, 'codex', '任务', state='delivered')
        self.assertEqual(followup_outbox.reconcile(SID, [{'role': 'user', 'request_id': delivery_id}]), 1)
        path = STATUS + '?session_id=' + SID + '&request_id=' + request_id
        idle = self.call(path)[1]
        self.assertFalse(idle['busy'])
        self.assertEqual(idle['request'], {'client_request_id': delivery_id, 'status': 'delivered', 'landed': True})
        followup_outbox.sync_from_followup(SID, delivery_id, status='failed', stopped=True)
        self.board.followups[SID] = {'client_request_id': delivery_id, 'status': 'completed'}
        self.assertEqual(self.call(path)[1]['request']['status'], 'canceled')
        self.board.followups.clear()
        self.assertEqual(self.call(path)[1]['request']['status'], 'canceled')

    def test_team_trigger_metadata_and_scope(self):
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
        cfg['workspace_root'] = str(self.folder)
        teams.enable_team_session(SID, cfg)
        actual_start = team_orchestrator.start_team_turn
        executed = []

        def fake_worker(role, full_prompt, instruction):
            executed.append((role['id'], role['permission_mode'], full_prompt))
            if len(executed) == 1:
                return ('<tower-delegate to="verifier">请协助只读核对</tower-delegate>', SID)
            return ('完成只读查证。', SID if role['id'] == executed[0][0] else 'worker-verify')

        def start(*args, **kwargs):
            return actual_start(*args, worker_executor=fake_worker, **kwargs)

        with patch.object(team_orchestrator, 'start_team_turn', side_effect=start) as send:
            code, reply = self.trigger(source='larkai_workflow', stage_mode='readonly', node_key='design')
            self.assertEqual(code, 202, reply)
            self.assertTrue(reply['team'])
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(SID)))
            self.assertTrue(self.trigger()[1]['deduplicated'])
            send.assert_called_once()
        state = teams.get_team_session(SID)['state']
        self.assertEqual(state['status'], 'idle', state)
        self.assertFalse(state['turn_read_only'])
        self.assertEqual(len(set(role for role, _, _ in executed)), 2)
        self.assertTrue(all(perm == 'read_only' and '本轮为研发工作流只读阶段' in prompt
                            for _, perm, prompt in executed))
        self.assertIn('完整的工作流任务。', executed[0][2])
        entries = teams.list_ledger_entries(SID)
        self.assertFalse(any(entry['entry_kind'] == 'user' for entry in entries))
        entry, = [entry for entry in entries if entry['entry_kind'] == 'system_trigger']
        self.assertEqual(entry['text'], '发送工作流任务')
        meta = dict(entry['meta'])
        trigger = meta.pop('trigger')
        rid = reply['client_request_id']
        self.assertEqual(meta, {
            'source': 'larkai_workflow', 'node_key': 'design',
            'stage_mode': 'readonly', 'workflow_request_id': 'dispatch-1', 'request_id': rid,
        })
        self.assertEqual(turn_triggers.load_session_triggers(SID, [rid])[rid], trigger)
        events = transcripts.read_transcript(self.board, SID, ledger_only=True)['messages']
        event, = [row for row in events if row.get('request_id') == rid and row['role'] == 'event']
        self.assertEqual(event['kind'], 'system_trigger')
        self.assertEqual(event['trigger'], trigger)
        self.assertEqual(self.call(STATUS + '?session_id=' + SID)[1]['team_status'], 'idle')

    def test_workflow_bound_to_separate_coordinator_keeps_its_host_and_team_ledger(self):
        actor = '41fe01f8-6f3b-435a-9ed1-eabb06e9ab8b'
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
        coord = cfg['coordinator_role']
        coord_id = next(r['id'] for r in cfg['roles'] if coord in (r['id'], r['mention']))
        self.board.sessions[SID].update(provider='antigravity', native_session_id='root-native')
        self.board.sessions[actor] = {'provider': 'codex', 'native_session_id': actor, 'model': 'actor-model',
                                      'status': 'completed', 'cwd': str(self.folder)}
        teams.enable_team_session(SID, cfg)
        teams.bind_worker_session(SID, coord_id, actor, 'codex', actor)
        status_path = STATUS + '?session_id=' + actor
        status = self.call(status_path)[1]
        self.assertEqual((status['session_id'], status['provider'], status['team_root_session_id']),
                         (actor, 'codex', SID))
        with patch.object(team_orchestrator, '_launch_or_resume_codex_worker',
                          return_value=(actor, 0, 'app')) as launch, \
             patch.object(team_orchestrator, '_await_worker_completion'), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value=('已核对原会话', 1)), \
             patch.object(team_orchestrator, '_notify_role_delegation'):
            code, result = self.trigger(session_id=actor)
            self.assertEqual(code, 202, result)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(SID)))
            self.assertTrue(self.trigger(session_id=actor)[1]['deduplicated'])
            launch.assert_called_once()
        self.assertEqual(launch.call_args.args[2]['model'], 'actor-model')
        self.assertEqual(launch.call_args.args[-1]['worker_session_id'], actor)
        self.assertEqual(teams.get_team_session(SID)['state']['status'], 'idle')
        self.assertTrue(self.call(status_path + '&request_id=dispatch-1')[1]['request'])
        self.assertEqual(len([x for x in teams.list_ledger_entries(SID) if x['entry_kind'] == 'system_trigger']), 1)

    def test_gate_and_review_cards_dispatch_system_events(self):
        cfg = teams.daily_dev_preset()
        cfg['workspace_root'] = str(self.folder)
        cfg['final_gate'] = {'enabled': False}
        teams.enable_team_session(SID, cfg)
        gate = {'status': 'fuse_warning', 'round': 3, 'summary': '缺少窄屏验证'}
        teams.update_team_state(SID, status='idle', final_gate_state=gate)
        actual_start = team_orchestrator.start_team_turn

        def start(*args, **kwargs):
            return actual_start(*args, worker_executor=lambda *_: ('已验证。', SID), **kwargs)

        def dispatch_card(action, **fields):
            with patch.object(team_orchestrator, 'start_team_turn', side_effect=start) as send:
                status, reply = self.call(f'/api/sessions/{SID}/team', {'action': action, **fields})
                self.assertEqual(status, 202, reply)
                self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(SID)))
                called = send.call_args.kwargs
            request_id = reply['client_request_id']
            entries = teams.list_ledger_entries(SID)
            entry, = [row for row in entries if row['meta'].get('request_id') == request_id
                      and row['entry_kind'] == 'system_trigger']
            rows = transcripts.read_transcript(self.board, SID, ledger_only=True)['messages']
            event, = [row for row in rows if row.get('request_id') == request_id and row['role'] == 'event']
            self.assertEqual(event['kind'], 'system_trigger')
            self.assertEqual(event['trigger'], entry['meta']['trigger'])
            self.assertEqual(event['trigger']['prompt'], called['prompt'])
            self.assertFalse(any(row['role'] == 'user' for row in rows))
            return event['trigger']

        rework = dispatch_card('gate_rework', gate_round=3, note=' 请覆盖窄屏 ')
        self.assertEqual((rework['kind'], rework['user_note']), ('gate_rework', '请覆盖窄屏'))
        self.assertIn('缺少窄屏验证', rework['prompt'])
        alert_meta = {'alert_id': 'review-fixture', 'kind': 'async_review_alert', 'status': 'pending',
                      'summary': '后台发现空值处理问题', 'findings': [{'title': '补齐空值处理'}]}
        teams.append_ledger_entry(SID, 'system', '后台审查', meta=alert_meta)
        review = dispatch_card('async_review_fix', alert_id=alert_meta['alert_id'])
        self.assertEqual((review['kind'], review['alert_id']), ('async_review_fix', alert_meta['alert_id']))
        self.assertIn('补齐空值处理', review['prompt'])

    def _enable_tiered_workflow_team(self, *, use_role_aliases=False):
        cfg = next(p for p in teams.load_default_team_catalog()['presets'] if p['id'] == 'tiered-dev')
        self.assertEqual((cfg['entry_role'], cfg['coordinator_role']), ('2-2', '3-1'))
        if use_role_aliases:
            aliases = {'2-2': 'triage', '3-1': 'architect'}
            for role in cfg['roles']:
                role['mention'] = aliases.get(role['id'], role['mention'])
            cfg['entry_role'] = 'triage'
        self.board.sessions[SID].update(provider='codex', native_session_id='tiered-root-native')
        teams.enable_team_session(SID, cfg, virtual_root=True)
        workers = {}
        for role in cfg['roles']:
            role_id = role['id']
            sid = f'tiered-worker-{role_id}'
            native = f'tiered-native-{role_id}'
            self.board.sessions[sid] = {
                'provider': 'codex', 'native_session_id': native, 'model': 'actor-model',
                'effort': 'high', 'status': 'completed', 'cwd': str(self.folder),
            }
            teams.bind_worker_session(SID, role_id, sid, 'codex', native)
            workers[role_id] = sid
        return workers

    def test_tiered_status_preserves_controller_identity_and_folds_child_roles(self):
        workers = self._enable_tiered_workflow_team(use_role_aliases=True)
        for role_id, sid in workers.items():
            native = self.board.sessions[sid]['native_session_id']
            for requested_sid in (sid, native):
                with self.subTest(role_id=role_id, requested_sid=requested_sid):
                    code, status = self.call(STATUS + '?session_id=' + requested_sid)
                    self.assertEqual(code, 200, status)
                    self.assertTrue(status['team_enabled'])
                    self.assertEqual(status['team_root_session_id'], SID)
                    expected = (sid, native) if role_id in {'2-2', '3-1'} else (SID, 'tiered-root-native')
                    self.assertEqual((status['session_id'], status['native_session_id']), expected)

    def test_tiered_trigger_executes_bound_entry_coordinator_or_root(self):
        workers = self._enable_tiered_workflow_team()
        for target, expected_role, expected_actor, prompt in (
            (workers['2-2'], '2-2', workers['2-2'], '@3-1 请执行当前节点'),
            (workers['3-1'], '3-1', workers['3-1'], '请执行当前节点'),
            (SID, '3-1', None, '请执行当前节点'),
        ):
            before_seq = max((e['seq'] for e in teams.list_ledger_entries(SID)), default=0)
            with (
                self.subTest(target=target),
                patch.object(team_orchestrator, 'start_team_turn', wraps=team_orchestrator.start_team_turn) as start,
                patch.object(team_orchestrator, '_launch_or_resume_codex_worker',
                             return_value=(target, 0, 'app')) as launch,
                patch.object(team_orchestrator, '_await_worker_reply', side_effect=[
                    '请求交棒。<tower-delegate to="3-1" escalate="true">请求换主控</tower-delegate>',
                    '节点已完成。',
                ]),
                patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
            ):
                code, result = self.trigger(request_id=target, session_id=target, stage_mode='readonly', prompt=prompt)
                self.assertEqual(code, 202, result)
                self.assertEqual(result['session_id'], target)
                self.assertEqual(start.call_args.args[1], SID)
                self.assertEqual(start.call_args.kwargs['workflow_actor_sid'], expected_actor)
                self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(SID)))
                state = teams.get_team_session(SID)['state']
                self.assertEqual(state['status'], 'idle', state)
                self.assertEqual(launch.call_count, 2)
                for call in launch.call_args_list:
                    self.assertEqual(call.args[2]['id'], expected_role)
                    worker = call.args[-1]
                    self.assertEqual(worker['worker_session_id'], target)
                    self.assertEqual(worker['native_session_id'], self.board.sessions[target]['native_session_id'])
                entries = teams.list_ledger_entries(SID, after_seq=before_seq)
                self.assertTrue(any(e['meta'].get('blocked_escalation_guard') for e in entries))
                self.assertFalse(any('请求交棒。' in e['text'] for e in entries))
                self.assertTrue(any('节点已完成。' in e['text'] for e in entries))

    def test_tiered_entry_resume_keeps_workflow_actor(self):
        actor = self._enable_tiered_workflow_team()['2-2']
        actual_start = team_orchestrator.start_team_turn
        executed = []

        def execute(role, _prompt, _instruction):
            state = teams.get_team_session(SID)['state']
            executed.append((role['id'], state['workflow_actor_sid'], state['turn_id']))
            if len(executed) == 1:
                raise team_orchestrator._HarnessUnavailablePause(role=role, host='codex', reason='宿主暂离线')
            return '原会话已续跑。', actor

        def start(*args, **kwargs):
            return actual_start(*args, worker_executor=execute, **kwargs)

        with (
            patch.object(team_orchestrator, 'start_team_turn', side_effect=start),
            patch.object(team_orchestrator, '_ensure_native_resume_watcher'),
            patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
        ):
            code, result = self.trigger(session_id=actor, stage_mode='readonly')
            self.assertEqual(code, 202, result)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(SID)))
            state = teams.get_team_session(SID)['state']
            self.assertEqual(state['status'], 'paused_checkpoint', state)
            checkpoint = state['checkpoint']
            self.assertEqual(checkpoint['dynamic_resume_role_id'], '2-2')
            self.assertEqual(checkpoint['workflow_actor_sid'], actor)
            self.assertEqual(checkpoint['workflow_turn_id'], result['client_request_id'])
            actual_start(self.board, SID, resume_checkpoint=True, record_user_entry=False,
                         expected_checkpoint_id=checkpoint['checkpoint_id'], worker_executor=execute)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(SID)))
        state = teams.get_team_session(SID)['state']
        self.assertEqual(state['status'], 'idle', state)
        self.assertEqual(executed, [('2-2', actor, result['client_request_id'])] * 2)

    def test_team_read_only_state_clears_after_failure_and_interrupt(self):
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
        teams.enable_team_session(SID, cfg)

        def failing_worker(*args):
            raise RuntimeError('launcher failed')

        team_orchestrator.start_team_turn(
            self.board, SID, prompt='失败路径', turn_read_only=True, worker_executor=failing_worker,
        )
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(SID)))
        failed_state = teams.get_team_session(SID)['state']
        self.assertEqual(failed_state['status'], 'failed')
        self.assertFalse(failed_state['turn_read_only'])

        started = threading.Event()
        release = threading.Event()

        def interrupted_worker(*args):
            started.set()
            release.wait(5)
            raise InterruptedError('worker stopped')

        team_orchestrator.start_team_turn(
            self.board, SID, prompt='停止路径', turn_read_only=True, worker_executor=interrupted_worker,
        )
        try:
            self.assertTrue(started.wait(2))
            status = self.call(STATUS + '?session_id=' + SID)[1]
            self.assertTrue(status['busy'])
            self.assertEqual(status['team_status'], 'running')
            self.assertEqual(self.trigger()[0], 409)
            team_orchestrator.interrupt_team_session(self.board, SID)
            self.assertTrue(teams.get_team_session(SID)['state']['turn_read_only'])
        finally:
            release.set()
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(SID)))
        stopped_state = teams.get_team_session(SID)['state']
        self.assertEqual(stopped_state['status'], 'stopped')
        self.assertFalse(stopped_state['turn_read_only'])

    def test_external_antigravity_workflow_is_visible_in_team_timeline(self):
        self.board.sessions[SID]['provider'] = 'antigravity'
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
        teams.enable_team_session(SID, cfg)
        teams.append_ledger_entry(SID, 'user', '已在编队账本中记录', meta={'request_id': 'duplicate'})
        raw = {'messages': [
            {'role': 'user', 'text': '外部节点触发', 'timestamp': 1, 'workflow_trigger': True, 'request_id': 'external'},
            {'role': 'assistant', 'text': '外部节点答复', 'timestamp': 2},
            {'role': 'user', 'text': '重复触发', 'timestamp': 3, 'workflow_trigger': True, 'request_id': 'duplicate'},
            {'role': 'assistant', 'text': '重复答复', 'timestamp': 4},
            {'role': 'user', 'text': '普通消息', 'timestamp': 5},
        ]}
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value=raw):
            result = team_orchestrator.read_team_transcript(self.board, SID)
        self.assertEqual([msg['text'] for msg in result['messages']],
                         ['外部节点触发', '外部节点答复', '已在编队账本中记录'])

    def test_external_antigravity_workflow_sorts_mixed_timestamps_after_baseline(self):
        self.board.sessions[SID]['provider'] = 'antigravity'
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
        teams.enable_team_session(SID, cfg)
        baseline = datetime(2026, 12, 1, 8, 44, tzinfo=timezone.utc).timestamp()
        with patch.object(teams.time, 'time', return_value=baseline):
            teams.append_ledger_entry(SID, 'user', '已导入会话', meta={'imported_baseline': True})
        with patch.object(teams.time, 'time', return_value=baseline + 20):
            teams.append_ledger_entry(SID, 'user', '看板后续消息')
        messages = [
            {'role': 'user', 'text': '已导入的旧触发', 'timestamp': '2026-12-01T08:43:10Z',
             'workflow_trigger': True},
            {'role': 'user', 'text': '外部节点触发', 'timestamp': '2026-12-01T08:44:10Z',
             'workflow_trigger': True, 'request_id': 'mixed-timestamps'},
            {'role': 'assistant', 'text': '外部节点进度', 'timestamp': str(baseline + 12)},
            {'role': 'assistant', 'text': '外部节点答复', 'timestamp': '2026-12-01T16:44:15+08:00'},
            {'role': 'user', 'text': '时间戳无法解析的触发', 'timestamp': 'unknown', 'workflow_trigger': True},
        ]
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': messages}):
            result = team_orchestrator.read_team_transcript(self.board, SID)['messages']
        self.assertEqual([msg['text'] for msg in result],
                         ['已导入会话', '外部节点触发', '外部节点进度', '外部节点答复', '看板后续消息'])
        self.assertEqual([msg['timestamp'] for msg in result], [
            '2026-12-01T08:44:00Z', '2026-12-01T08:44:10Z', str(baseline + 12),
            '2026-12-01T16:44:15+08:00', '2026-12-01T08:44:20Z',
        ])

    def test_antigravity_scheduled_turns_are_projected_after_baseline(self):
        self.board.sessions[SID]['provider'] = 'antigravity'
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
        teams.enable_team_session(SID, cfg)
        baseline = datetime(2026, 12, 4, 6, 4, tzinfo=timezone.utc).timestamp()
        with patch.object(teams.time, 'time', return_value=baseline):
            teams.append_ledger_entry(SID, 'role_reply', '已导入的旧日报', meta={
                'imported_baseline': True,
                'single_model_message': {'role': 'assistant', 'text': '已导入的旧日报', 'timestamp': baseline - 120},
            })
        with patch.object(teams.time, 'time', return_value=baseline + 100):
            teams.append_ledger_entry(SID, 'role_reply', '编队账本答复')
        raw = {'messages': [
            {'role': 'assistant', 'text': '已导入的旧日报', 'timestamp': baseline - 120, 'scheduled_turn': True},
            {'role': 'user', 'text': '外部节点触发', 'timestamp': baseline + 15, 'workflow_trigger': True},
            {'role': 'assistant', 'text': '外部节点答复', 'timestamp': baseline + 30},
            {'role': 'assistant', 'text': '定时任务进度', 'timestamp': baseline + 60,
             'scheduled_turn': True, 'phase': 'commentary'},
            {'role': 'assistant', 'text': '定时日报', 'timestamp': baseline + 120,
             'scheduled_turn': True, 'phase': 'final_answer'},
            {'role': 'assistant', 'text': '未标记的原生答复', 'timestamp': baseline + 130},
            {'role': 'user', 'text': '普通消息', 'timestamp': baseline + 140},
            {'role': 'assistant', 'text': '普通编队答复', 'timestamp': baseline + 150},
        ]}
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value=raw):
            result = team_orchestrator.read_team_transcript(self.board, SID)['messages']
        self.assertEqual([msg['text'] for msg in result], [
            '已导入的旧日报', '外部节点触发', '外部节点答复', '定时任务进度', '编队账本答复', '定时日报',
        ])
        self.assertEqual(result[-1]['phase'], 'final_answer')

    def test_workflow_hook_policy_reaches_all_four_http_entrypoints(self):
        hooks = {
            'codex': ('/internal/board-hooks', {
                'hook_event_name': 'PreToolUse', 'session_id': SID, 'tool_name': 'apply_patch',
            }),
            'claude': ('/internal/claude-hooks', {
                'hook_event_name': 'PreToolUse', 'session_id': SID, 'tool_name': 'Edit',
            }),
            'antigravity': ('/internal/antigravity-hooks', {
                'hookEventName': 'PreToolUse', 'conversationId': SID, 'toolCall': {'name': 'write_to_file'},
            }),
            'trae': ('/internal/trae-hooks', {
                'hook_event_name': 'PreToolUse', 'session_id': '0123456789abcdef01234567',
                'tool_name': 'Write',
            }),
        }
        for provider, (path, payload) in hooks.items():
            with self.subTest(provider=provider), patch.object(
                hook_bridge.archive_bridge, '_post_json', return_value={'decision': 'deny', 'reason': '阶段拒绝'},
            ) as post:
                code, reply = self.call(path, payload)
                self.assertEqual(code, 200, reply)
                output = reply['output']
                self.assertEqual(output.get('decision') or output['hookSpecificOutput']['permissionDecision'], 'deny')
                self.assertEqual(post.call_args.args[1]['provider'], provider)
                self.assertEqual(post.call_args.args[1]['hook_event_name'], 'PreToolUse')
