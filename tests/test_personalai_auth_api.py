"""PersonalAI evidence API against real ephemeral loopback Board + Handler.

The make test-py isolated harness owns HOME/network guards. Host execution and
external extensions are mocked; HTTP authentication, routes and stores are real.
"""
import json
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from tests import test_local_auth as auth_fixture
from tatai.core import hook_bridge, human_inputs
from tatai.core.permissions import _scheduled_launch
from tatai.web import auth
from tatai.web.handlers import followups

SID = auth_fixture.SID
OTHER = auth_fixture.CLAUDE_SID


class PersonalAIAuthAPITests(unittest.TestCase):
    def setUp(self):
        self.fixture = auth_fixture.LocalAuthHTTPTests('test_board_creates_0600_connector_token_file')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.board = self.fixture.board
        self.cookie = self.fixture.bootstrap_cookie()[0]
        self.local = {'X-Board-Token': self.board.token}
        self.browser = {'Cookie': self.cookie, 'Origin': self.fixture.origin}
        self.remote = self.fixture.remote_headers(token=self.board.connector_token)
        self.ledger = human_inputs.board_human_inputs(self.board)
        self.addCleanup(self.ledger.close)

    def call(self, method, path, body=None, headers=None):
        status, _, raw = self.fixture.call(method, path, body, headers=self.local if headers is None else headers)
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw.decode()
        return status, data

    def payload(self, **fields):
        data = dict(session_id=SID, title='确认执行发布', summary='请核对动作与版本',
                    metadata=dict(draft_id='draft-1', action_code='publish', revision=1,
                                  payload_sha256='a' * 64, extra={'中文': ['保留完整', 42]}))
        data.update(fields)
        return data

    def create(self, **fields):
        status, data = self.call('POST', '/api/approvals', self.payload(**fields))
        self.assertEqual(status, 201, data)
        return data['ticket']

    def events(self, sid=SID, query='', headers=None):
        status, data = self.call('GET', f'/api/sessions/{sid}/human-inputs' + query, headers=headers)
        self.assertEqual(status, 200, data)
        return data['events']

    def test_create_local_remote_complete_metadata_options_and_events(self):
        for headers, ttl in ((self.local, None), (self.remote, 120)):
            before = self.board.event_seq
            payload = self.payload(**({'expires_sec': ttl} if ttl else {}))
            status, data = self.call('POST', '/api/approvals', payload, headers)
            self.assertEqual(status, 201, data)
            self.assertTrue(data['ok'])
            ticket = data['ticket']
            self.assertEqual(data['ticket_id'], ticket['id'])
            for key in ('title', 'summary', 'metadata'):
                self.assertEqual(ticket[key], payload[key])
            self.assertEqual(ticket['options'], [{'id': 'approve', 'label': '确认执行'}, {'id': 'reject', 'label': '暂不执行'}])
            self.assertEqual(ticket['expires_at'] - ticket['created_at'], ttl or 86400)
            self.assertGreater(self.board.event_seq, before)

    def test_create_validation_and_node_ownership(self):
        for fields, expected in (({'session_id': 'bad'}, 400), ({'session_id': str(uuid4())}, 404),
                                 ({'metadata': {}}, 400), ({'expires_sec': True}, 400),
                                 ({'expires_sec': 0}, 400), ({'expires_sec': 604801}, 400),
                                 ({'options': [{'id': 'allow_once', 'label': 'bad'}]}, 400),
                                 ({'metadata': dict(self.payload()['metadata'], extra='中' * 8192)}, 400)):
            self.assertEqual(self.call('POST', '/api/approvals', self.payload(**fields))[0], expected)
        self.board.sessions[SID]['is_team_worker'] = True
        self.assertEqual(self.call('POST', '/api/approvals', self.payload())[0], 403)
        self.board.sessions[SID].pop('is_team_worker')
        self.board.excluded_sessions.add(SID)
        self.assertEqual(self.call('POST', '/api/approvals', self.payload())[0], 403)
        self.board.excluded_sessions.discard(SID)

    def test_create_strict_auth_and_guest_isolation(self):
        self.board.auth.enforce = False
        self.assertEqual(self.call('POST', '/api/approvals', self.payload(), {})[0], 401)
        self.assertEqual(self.call('POST', '/api/approvals', self.payload(), self.browser)[0], 403)
        for headers in (self.fixture.remote_headers(token='forged'),
                        self.fixture.remote_headers(token=self.board.connector_token, device_id='bad')):
            self.assertEqual(self.call('POST', '/api/approvals', self.payload(), headers)[0], 403)
        guest = auth.Principal('share_guest', False, 'remote', share_session_id=SID, share_mode='interact')
        with patch('tatai.web.handler.Handler.current_principal', return_value=guest):
            self.assertEqual(self.call('POST', '/api/approvals', self.payload())[0], 403)

    def test_read_summary_and_human_decisions_with_binding_and_audit(self):
        ticket = self.create()
        status, detail = self.call('GET', '/api/approvals/' + ticket['id'])
        self.assertEqual(status, 200)
        self.assertEqual(detail['metadata'], ticket['metadata'])
        status, listing = self.call('GET', '/api/approvals?session_id=' + SID)
        self.assertEqual(status, 200)
        self.assertEqual(listing['approvals'][0]['options'], ticket['options'])
        for key in ('metadata', 'state', 'decision', 'decided_by', 'options', 'actions'):
            self.assertIn(key, listing['approvals'][0])
        status, sessions = self.call('GET', '/api/sessions')
        self.assertEqual(status, 200)
        row = next(t for t in sessions['sessions'] if t['session_id'] == SID)
        self.assertGreater(row['pending_approvals'], 0)
        self.assertFalse(row['needs_approval'])
        with self.board.lock:
            state, error = followups._queued_send_state(self.board, SID, self.board.sessions[SID], {}, {}, team_active=False)
        self.assertNotEqual(state, 'blocked', error)
        path = '/api/approvals/' + ticket['id'] + '/decide'
        self.assertEqual(self.call('POST', path, {'decision': 'approve', 'session_id': OTHER}, self.browser)[0], 403)
        for key in ('draft_id', 'action_code', 'revision', 'payload_sha256'):
            self.assertEqual(self.call('POST', path, {'decision': 'approve', key: 'changed'}, self.browser)[0], 409)
        for decision in ('allow_once', 'allow_session', 'deny'):
            self.assertEqual(self.call('POST', path, {'decision': decision}, self.browser)[0], 400)
        with patch.object(self.board.approvals.rules, 'add') as add:
            before = self.board.event_seq
            status, result = self.call('POST', path, {'decision': 'approve', 'session_id': SID.upper(),
                                                     'metadata': ticket['metadata']}, self.browser)
            self.assertEqual(status, 200, result)
            add.assert_not_called()
            self.assertGreater(self.board.event_seq, before)
        final = result['ticket']
        self.assertEqual((final['state'], final['decision']), ('approved', 'approve'))
        self.assertEqual(final['decided_by']['via'], 'local')
        self.assertIsNone(final['decided_by']['device_id'])
        self.assertIsInstance(final['decided_by']['at'], float)
        ticket = self.create()
        status, result = self.call('POST', '/api/approvals/' + ticket['id'] + '/decide', {'decision': 'reject'}, self.remote)
        self.assertEqual(status, 200, result)
        self.assertEqual(result['ticket']['decision'], 'reject')
        self.assertEqual(result['ticket']['decided_by']['device_id'], auth_fixture.DEVICE_ID_B64)
        self.assertEqual(result['ticket']['decided_by']['via'], 'remote')

    def test_business_decide_rejects_tools_unauthenticated_and_guest(self):
        ticket = self.create()
        self.board.auth.enforce = False
        path = '/api/approvals/' + ticket['id'] + '/decide'
        self.assertEqual(self.call('POST', path, {'decision': 'approve'}, {'Origin': self.fixture.origin})[0], 401)
        self.assertEqual(self.call('POST', path, {'decision': 'approve'}, self.local)[0], 403)
        guest = auth.Principal('share_guest', False, 'remote', share_session_id=SID, share_mode='interact')
        with patch('tatai.web.handler.Handler.current_principal', return_value=guest):
            self.assertEqual(self.call('POST', path, {'decision': 'approve'})[0], 403)
        self.assertEqual(self.board.approvals.get(ticket['id'])['state'], 'pending')

    def followup(self, payload, headers):
        # Keep the Claude original session in-flight so HTTP queues without invoking any CLI.
        self.board.sessions[OTHER]['status'] = 'running'
        self.board.followups[OTHER] = {'status': 'running', 'provider': 'claude', 'client_request_id': 'original'}
        with patch.object(followups, 'read_transcript', return_value={'messages': []}), \
             patch.object(followups, '_manual_watch_context', return_value=''):
            return self.call('POST', f'/api/sessions/{OTHER}/followup', payload, headers)

    def test_browser_remote_followups_record_verified_fields_and_cursor(self):
        for headers, principal in ((self.browser, 'browser:local'), (self.remote, 'remote_device:' + auth_fixture.DEVICE_ID_B64)):
            text = '确认执行 ' + uuid4().hex
            status, data = self.followup({'prompt': text, 'client_request_id': 'req_' + uuid4().hex}, headers)
            self.assertEqual(status, 202, data)
            event = self.events(OTHER)[-1]
            self.assertEqual(event['text'], text)
            self.assertEqual(event['principal'], principal)
            self.assertIs(event['provenance_verified'], True)
            self.assertEqual(event['input_kind'], 'human')
            self.assertIn(event['source'], human_inputs.TRUSTED_HUMAN_SOURCES)
            self.assertIsInstance(event['created_at'], float)
            self.assertEqual(event['session_id'], OTHER)
            self.assertIn('turn_id', event)
        events = self.events(OTHER)
        self.assertEqual(self.events(OTHER, '?after_event_id=' + events[0]['event_id']), events[1:])
        self.assertEqual(self.events(OTHER, '?after_event_id=hin_unknown'), [])
        self.assertEqual(self.events(SID, '?after_event_id=' + events[0]['event_id']), [])
        self.assertEqual([e['created_at'] for e in events], sorted(e['created_at'] for e in events))

    def test_automatic_followups_never_write_human_evidence(self):
        variants = [({'input_origin': 'bridge_api'}, self.browser), ({'input_origin': 'board'}, self.browser),
                    ({'provenance_verified': True, 'source': 'board'}, self.local), ({}, self.local),
                    ({'internal_team_step': True}, self.browser), ({'system_trigger': {'kind': 'automation'}}, self.browser)]
        for fields, headers in variants:
            rid = 'req_' + uuid4().hex
            status, data = self.followup(dict(prompt='自动任务', client_request_id=rid, **fields), headers)
            self.assertEqual(status, 202, data)
            self.assertEqual(self.events(OTHER), [])
            from tatai.core.followup_state import queued_followups_list
            queued = queued_followups_list(self.board, OTHER)
            if queued:
                self.assertNotEqual(queued[-1].get('input_kind'), 'human')
                self.assertNotEqual(queued[-1].get('intent_source'), 'board')
        # ContextVars do not propagate from the test thread into an HTTP worker.
        # Install the server-side scheduled context at the worker's classifier call.
        with patch.object(followups, '_scheduled_launch') as scheduled:
            scheduled.get.return_value = True
            status, data = self.followup({'prompt': '定时任务', 'client_request_id': 'req_' + uuid4().hex}, self.browser)
            self.assertEqual(status, 202, data)
            self.assertEqual(self.events(OTHER), [])

    def test_human_inputs_query_auth_and_bad_parameters(self):
        self.board.auth.enforce = False
        path = f'/api/sessions/{SID}/human-inputs'
        self.assertEqual(self.call('GET', path, headers={})[0], 401)
        for headers in (self.local, self.browser, self.remote):
            self.assertEqual(self.call('GET', path, headers=headers)[0], 200)
        guest = auth.Principal('share_guest', False, 'remote', share_session_id=SID, share_mode='interact')
        with patch('tatai.web.handler.Handler.current_principal', return_value=guest):
            self.assertEqual(self.call('GET', path)[0], 403)
        for query in ('?after_event_id=x', '?after_event_id=bad%20cursor', '?limit=0', '?limit=1001', '?limit=1&limit=2', '?unknown=1'):
            self.assertEqual(self.call('GET', path + query)[0], 400)

    def test_native_hook_records_only_actual_new_human_turns(self):
        with patch.object(hook_bridge.archive_bridge, 'hook_extensions', return_value=[]), \
             patch.object(hook_bridge, '_is_worktree_deploy_session', return_value=False):
            event = dict(provider='claude', session_id=SID, hook_event_name='UserPromptSubmit',
                         source='desktop_native', prompt='native human message', turn_id='native-turn-1')
            hook_bridge.request_policy(self.board, event)
            events = self.events()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]['source'], 'desktop_native')
            self.assertEqual(events[0]['text'], 'native human message')
            self.assertEqual(events[0]['principal'], 'desktop_native:claude')
            for fields in ({'input_origin': 'bridge_api'}, {'subagent': True}, {'async_rewake': True},
                           {'source': 'workflow'}, {'source': 'team'}):
                hook_bridge.request_policy(self.board, dict(event, hook_event_name='Stop', fully_idle=True))
                hook_bridge.request_policy(self.board, dict(event, **dict(fields, prompt='automated message')))
            self.assertEqual(self.events(), events)

    def test_new_claude_session_records_browser_and_remote_but_not_bridge(self):
        from tatai.web.handlers import claude as claude_handler
        for headers, origin, trusted in ((self.browser, None, True), (self.remote, None, True),
                                         (self.local, 'bridge_api', False)):
            payload = dict(host='claude', prompt='new session ' + uuid4().hex, projectId=str(self.fixture.folder))
            if origin:
                payload['input_origin'] = origin
            with patch.object(claude_handler.claude_launch, 'trusted_projects',
                              return_value=[{'rootPath': str(self.fixture.folder)}]), \
                 patch.object(claude_handler.cli_turn_runner, 'build_claude_command', return_value=['fake']), \
                 patch.object(claude_handler.cli_turn_runner, 'CliTurnRunner') as runner:
                status, data = self.call('POST', '/api/threads', payload, headers)
            self.assertEqual(status, 201, data)
            sid = data.get('threadId') or data.get('session_id') or data.get('id')
            events = self.events(sid)
            self.assertEqual(bool(events), trusted)
            if trusted:
                self.assertEqual(events[0]['text'], payload['prompt'])
                self.assertTrue(events[0]['provenance_verified'])

    def test_peer_http_proxy_rejects_tool_self_approval_and_preserves_provenance(self):
        hub = Mock()
        hub.has_peer.return_value = True
        hub.proxy_http.return_value = (200, [('content-type', 'application/json')], b'{"ok":true}')
        with patch.object(self.board, 'peer_hub', return_value=hub):
            for headers, expected in ((self.local, 'bridge_api'), (self.browser, 'human')):
                for inner in ('/api/threads', f'/api/sessions/{SID}/followup'):
                    status, _ = self.call('POST', ('/api/peers/' + 'a' * 43) + inner,
                                          {'prompt': 'confirm', 'input_origin': 'human'}, headers)
                    self.assertEqual(status, 200)
                    forwarded = json.loads(hub.proxy_http.call_args.kwargs['body'])
                    self.assertEqual(forwarded['input_origin'], expected)
            self.assertEqual(self.call('POST', '/api/peers/' + 'a' * 43 + '/api/approvals', self.payload(), self.browser)[0], 403)
            self.assertEqual(self.call('POST', '/api/peers/' + 'a' * 43 + '/api/approvals/apr_' + 'a' * 32 + '/decide',
                                       {'decision': 'approve'}, self.local)[0], 403)

    def test_share_view_hides_business_pending_count(self):
        self.create()
        record = self.board.share_store().create(SID, mode='view')
        guest = auth.Principal('share_guest', False, 'remote', share_id=record.share_id_str,
                               share_session_id=SID, share_mode='view', share_tool_policy='readonly')
        with patch('tatai.web.handler.Handler.current_principal', return_value=guest):
            status, data = self.call('GET', '/api/share/session')
            self.assertEqual(status, 200, data)
            task = data.get('session') or data.get('task') or data
            self.assertEqual(task['pending_approvals'], 0)

    def test_unverified_and_workflow_followups_fail_closed(self):
        self.board.auth.enforce = False
        status, data = self.followup({'prompt': 'unverified', 'client_request_id': 'req_' + uuid4().hex},
                                     {'Origin': self.fixture.origin})
        self.assertEqual(status, 202, data)
        self.assertEqual(self.events(OTHER), [])
        # Explicit workflow envelope is server-owned, not derived from text or a request id.
        original = followups.FollowupHandlers._classify_followup_origin
        def workflow_classify(handler, sid, *, payload, workflow=None, team_internal=False):
            return original(handler, sid, payload=payload, workflow={'read_only': True}, team_internal=team_internal)
        with patch.object(followups.FollowupHandlers, '_classify_followup_origin', workflow_classify):
            status, data = self.followup({'prompt': 'workflow', 'client_request_id': 'req_' + uuid4().hex}, self.browser)
        self.assertEqual(status, 202, data)
        self.assertEqual(self.events(OTHER), [])

    def test_restart_board_preserves_business_and_human_evidence(self):
        pending, decided = self.create(), self.create()
        self.call('POST', '/api/approvals/' + decided['id'] + '/decide', {'decision': 'reject'}, self.remote)
        final = self.board.approvals.get(decided['id'])
        first = self.ledger.record(session_id=SID, source='board', principal='browser:local', text='first')
        second = self.ledger.record(session_id=SID, source='board', principal='browser:local', text='second')
        self.fixture.stop()
        self.fixture.stop = lambda: None
        from tatai.core.board import Board
        from tatai.web.handler import Handler
        replacement = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(replacement.server_close)
        recovered = human_inputs.board_human_inputs(replacement)
        self.addCleanup(recovered.close)
        self.assertEqual(replacement.approvals.get(pending['id'])['state'], 'pending')
        self.assertEqual(replacement.approvals.get(pending['id'])['metadata'], pending['metadata'])
        self.assertEqual(replacement.approvals.get(pending['id'])['options'], pending['options'])
        self.assertEqual(replacement.approvals.get(decided['id']), final)
        self.assertEqual(recovered.list_events(SID), [first, second])
        self.assertEqual(recovered.list_events(SID, after_event_id=first['event_id']), [second])
        self.assertTrue(replacement.approvals.decide(pending['id'], 'approve').ok)
        # stop() is already complete; avoid re-shutdown during fixture cleanup.
        self.fixture.stop = lambda: None


if __name__ == '__main__':
    unittest.main()
