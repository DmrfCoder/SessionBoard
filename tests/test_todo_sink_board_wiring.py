"""Exercise the local reconciliation route and reply lifecycle wiring."""

from contextlib import closing
import http.client
import json
import unittest
from unittest.mock import patch

import test_board_http as board_http
import test_todo_sink_evaluator_service as sink_test

from tatai.core.todo_sink import schema
from tatai.web import auth

RECONCILE = '/api/todo-sink/reconcile'


class TodoSinkBoardWiringTest(unittest.TestCase):
    def test_reconcile_requires_local_auth_even_in_transition_mode(self):
        fixture = board_http.BoardHTTPTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        board = fixture.board
        remote = {
            auth.HEADER_CONNECTOR_TOKEN: board.connector_token,
            auth.HEADER_REMOTE_PRINCIPAL: auth.REMOTE_PRINCIPAL_VALUE,
            auth.HEADER_REMOTE_DEVICE_ID: 'A' * 43,
        }
        guest = {
            auth.HEADER_CONNECTOR_TOKEN: board.connector_token,
            auth.HEADER_REMOTE_PRINCIPAL: auth.SHARE_GUEST_PRINCIPAL_VALUE,
            auth.HEADER_SHARE_ID: board.share_store().create(
                board_http.SID, mode='chat', tool_policy='readonly',
            ).share_id_str,
        }

        def call(headers):
            with closing(http.client.HTTPConnection('127.0.0.1', fixture.port, timeout=3)) as connection:
                connection.request('POST', RECONCILE, headers=headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read())

        with patch.object(board_http.web_handler.BaseHandler, '_auth_enforce', return_value=False):
            self.assertEqual(call({})[0], 401)
            self.assertEqual(call(remote)[0], 403)
            self.assertEqual(call(guest)[0], 403)
            status, response = call({'X-Board-Token': board.token})
        self.assertEqual(status, 200)
        self.assertTrue(response['ok'])
        self.assertFalse(response['data']['enabled'])
        self.assertEqual(response['data']['disabled_reason'], 'config_missing')

    def test_user_reply_preserves_unsent_and_pushed_watching_todo(self):
        fixture = sink_test.TodoSinkTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.row('s')
        fixture.watches.return_value = [{'created_by_session_id': 's', 'status': 'active', 'created_at': fixture.now}]
        service = fixture.service
        service.notify_watch_changed('s', status='active')
        fixture.step(flush=False)
        service.notify_user_replied('s', occurred_at=fixture.now)
        fixture.step()
        self.assertEqual([event['trigger_reason'] for event in fixture.sent], ['async_watch'])

        service.notify_user_replied('s', occurred_at=fixture.now + 1)
        fixture.step(1)
        self.assertEqual(len(fixture.sent), 1)
        self.assertTrue(service.store.get_session_state('tower:mac:s')['pushed_active'])

        fixture.board.sessions['s']['needs_input'] = True
        service.notify_session_changed('s', reason='waiting_confirmation')
        fixture.step(2, flush=False)
        service.notify_user_replied('s', occurred_at=fixture.now + 3)
        fixture.step(3)
        self.assertEqual(fixture.sent[-1]['trigger_reason'], 'user_replied')


    def seed_events(self, fixture, *, pushed=False, include_fact=False, session_watching=False, draft=False):
        common = dict(node='mac', session_id='s', occurred_at=fixture.now,
                      ui_base_url='http://localhost:19001', title='Business marker')
        events = [schema.build_upsert_event(event_seq=1, trigger_reason='async_watch' if session_watching else 'waiting_confirmation',
                    tier='watching' if session_watching else 'action_now',
                    watch_condition='Wait for task' if session_watching else '',
                    next_action='' if session_watching else 'Review request', **common),
                  schema.build_upsert_event(event_seq=2, trigger_reason='external_watch',
                    tier='action_now' if draft else 'watching', primary_anchor='libra:6120665', entity_anchors=['libra:6120665'],
                    watch_condition='' if draft else 'Tomorrow check metrics',
                    next_action='前往 Libra 提审启动实验6120665' if draft else '', **common)]
        if include_fact:
            events.append(schema.build_fact_event(event_seq=3, summary='Business completion marker', **common))
        for event in events:
            fixture.service.store.enqueue_event(event, fingerprint='seed', now=fixture.now)
        if pushed:
            items = fixture.service.store.list_pending_outbox()
            fixture.service.store.ack_batch_results(items, {v['event_id']: {'outcome':
                'fact_saved' if v['event_type'] == 'fact' else 'upserted'} for v in items}, now=fixture.now)
        return events

    def test_session_closes_never_close_external_objects(self):
        self.check_session_closes(draft=False)

    def test_session_closes_never_close_libra_draft(self):
        self.check_session_closes(draft=True)

    def check_session_closes(self, *, draft):
        for reason in ('user_replied', 'watch_completed', 'session_archived'):
            for pushed in (False, True):
                with self.subTest(reason=reason, pushed=pushed):
                    fixture = sink_test.TodoSinkTest()
                    fixture.setUp()
                    try:
                        fixture.row('s')
                        self.seed_events(fixture, pushed=pushed, session_watching=reason == 'watch_completed', draft=draft)
                        service = fixture.service
                        if reason == 'user_replied':
                            service.notify_user_replied('s', occurred_at=fixture.now + 1)
                        elif reason == 'watch_completed':
                            service.notify_watch_changed('s', status='completed')
                        else:
                            service.notify_session_archived('s')
                        fixture.step(1, flush=False)
                        pending = service.store.list_pending_outbox()
                        self.assertFalse(any(v['event_type'] == 'close' and
                            v['canonical_key'].startswith('tower_watch:') for v in pending))
                        if not pushed:
                            self.assertTrue(any(v['canonical_key'] == 'tower_watch:libra:6120665' and
                                                v['event_type'] == 'upsert' for v in pending))
                        service.flush_once(now=fixture.now + 1)
                        self.assertFalse(any(e['event_type'] == 'close' and
                            e['canonical_key'].startswith('tower_watch:') for e in fixture.sent))
                        state = service.store.get_session_state('tower_watch:libra:6120665')
                        self.assertTrue(state['pushed_active'])
                        if pushed:
                            self.assertTrue(any(e['event_type'] == 'close' and
                                e['canonical_key'] == 'tower:mac:s' for e in fixture.sent))
                    finally:
                        fixture.doCleanups()

    def test_exclusion_drops_unsent_and_closes_pushed_objects_and_facts(self):
        self.check_exclusion(draft=False)

    def test_exclusion_closes_pushed_and_drops_unsent_libra_drafts(self):
        self.check_exclusion(draft=True)

    def check_exclusion(self, *, draft):
        for pushed in (False, True):
            with self.subTest(pushed=pushed):
                fixture = sink_test.TodoSinkTest()
                fixture.setUp()
                try:
                    fixture.row('s')
                    self.seed_events(fixture, pushed=pushed, include_fact=True, draft=draft)
                    fixture.board.sessions['s']['privacy_excluded'] = True
                    with patch('tatai.core.todo_sink.evaluator.read_transcript') as transcript:
                        fixture.service.notify_session_changed('s', reason='completed')
                        fixture.step(1)
                        transcript.assert_not_called()
                    self.assertEqual(fixture.service.store.list_pending_outbox(), [])
                    if not pushed:
                        self.assertEqual(fixture.sent, [])
                    else:
                        self.assertEqual({e['canonical_key'] for e in fixture.sent},
                                         {'tower:mac:s', 'tower_watch:libra:6120665'})
                        for e in fixture.sent:
                            self.assertEqual((e['event_type'], e['trigger_reason']), ('close', 'l4_or_excluded'))
                            self.assertIs(e['is_l4'], False)
                            self.assertNotIn('Business', json.dumps(e))
                            for key in ('topic_id', 'entity_anchors', 'mr_urls', 'settings_deploy_urls',
                                        'uggt_urls', 'session_status', 'artifacts'):
                                self.assertNotIn(key, e)
                        self.assertFalse(fixture.service.store.has_pushed_fact('mac', 's'))
                        self.assertFalse(fixture.service.store.get_session_state('tower_watch:libra:6120665')['pushed_active'])
                finally:
                    fixture.doCleanups()

    def test_real_l4_and_push_metadata_exclusion_wiring(self):
        from tatai.core.todo_sink.checkpoint import is_restricted_checkpoint_header
        for fields in ({'is_l4': True}, {'cwd': '/project/Push_Android2'},
                       {'cwd': '/project/Push_Android_L3'}):
            with self.subTest(fields=fields):
                fixture = sink_test.TodoSinkTest()
                fixture.setUp()
                try:
                    fixture.row('s', needs_input=True, **fields)
                    with patch('tatai.core.todo_sink.evaluator.read_transcript', return_value={'messages': []}):
                        fixture.service.notify_session_changed('s', reason='waiting_confirmation')
                        fixture.step()
                    if fields.get('cwd', '').endswith('Push_Android_L3'):
                        self.assertEqual(fixture.sent[-1]['trigger_reason'], 'waiting_confirmation')
                    else:
                        self.assertFalse(fixture.sent)
                        self.assertEqual(len(fixture.sent_checkpoints), 1)
                        self.assertTrue(is_restricted_checkpoint_header(fixture.sent_checkpoints[0]))
                finally:
                    fixture.doCleanups()

    def test_bridge_workspace_wiring_emits_plan_a_remote_live_fact_and_privacy_still_closes(self):
        tid = 'agt_0123456789abcdef'
        uggt_url = f'http://uggt.bytedance.net/workbench?task={tid}'
        uuid_sid = '12345678-1234-5678-1234-567812345678'
        cases = (
            (
                'tower_agent_workspace',
                uuid_sid,
                {
                    'status': 'completed',
                    'cwd': '/code/PersonalAI/tower_agent_workspace/task-1',
                    'project_root': '/code/PersonalAI',
                    'project_name': 'PersonalAI',
                    'title': '知微通知分析',
                },
                f'https://jofun.net/tower/xuefanggang/tasks/{uuid_sid}',
                'session_completed_fact',
                'completed',
                f'知微分析单 {tid} 排查结论已输出并完成修复；请合并 Codebase MR 42；已启动实验6120665',
            ),
            (
                'feishu_group',
                'feishu-s1',
                {
                    'status': 'running',
                    'topic_meta': {'source_kind': 'feishu_group'},
                    'title': '飞书群排查进展',
                },
                'https://jofun.net/tower/xuefanggang/?task=feishu-s1',
                'session_progress_fact',
                'running',
                f'正在排查知微单 {tid}，已定位到厂商通知折叠根因',
            ),
        )
        for label, sid, fields, expected_url, expected_trigger, expected_status, assistant_text in cases:
            with self.subTest(label=label):
                fixture = sink_test.TodoSinkTest()
                fixture.setUp()
                try:
                    (fixture.directory / 'remote-settings.json').write_text(json.dumps({
                        'enabled': True,
                        'relay_url': 'https://jofun.net/tower',
                        'custom_slug': 'xuefanggang',
                        'access_pin': 'wiring-pin-secret',
                    }), encoding='utf-8')
                    fixture.row(sid, **fields)
                    recent = (assistant_text, '请跟进排查', fixture.now, fixture.now, ('请跟进排查',))
                    with patch('tatai.core.todo_sink.evaluator._read_recent_messages', return_value=recent):
                        fixture.service.notify_session_changed(sid, reason=expected_status)
                        fixture.step()

                    self.assertFalse(any(e['trigger_reason'] == 'l4_or_excluded' for e in fixture.sent))
                    self.assertFalse(any(e['trigger_reason'] == 'session_followup' for e in fixture.sent))
                    facts = [e for e in fixture.sent if e['event_type'] == 'fact']
                    self.assertEqual(len(facts), 1)
                    fact = facts[0]
                    self.assertEqual(fact['trigger_reason'], expected_trigger)
                    self.assertEqual(fact['session_status'], expected_status)
                    self.assertEqual(fact['source_url'], expected_url)
                    self.assertEqual(fact['uggt_urls'], [uggt_url])
                    self.assertIn(f'uggt:{tid}', fact['entity_anchors'])
                    self.assertNotIn('wiring-pin-secret', json.dumps(fact))
                    self.assertTrue(fixture.service.store.has_pushed_fact('mac', sid))

                    # Privacy exclusion still redacts, closes pushed objects, and clears fact state
                    before = len(fixture.sent)
                    fixture.board.sessions[sid]['privacy_excluded'] = True
                    with patch('tatai.core.todo_sink.evaluator.read_transcript') as transcript:
                        fixture.service.notify_session_changed(sid, reason='completed')
                        fixture.step(1)
                        transcript.assert_not_called()
                    closes = fixture.sent[before:]
                    self.assertTrue(closes)
                    for close_event in closes:
                        self.assertEqual((close_event['event_type'], close_event['trigger_reason']),
                                         ('close', 'l4_or_excluded'))
                        self.assertEqual(close_event['source_url'], 'https://jofun.net/tower/xuefanggang/')
                        for forbidden in ('topic_id', 'entity_anchors', 'mr_urls', 'settings_deploy_urls',
                                          'uggt_urls', 'session_status', 'artifacts'):
                            self.assertNotIn(forbidden, close_event)
                    self.assertFalse(fixture.service.store.has_pushed_fact('mac', sid))
                    if label == 'tower_agent_workspace':
                        self.assertFalse(
                            fixture.service.store.get_session_state('tower_watch:libra:6120665')['pushed_active']
                        )
                finally:
                    fixture.doCleanups()
