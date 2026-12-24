"""Fail-closed HTTP provenance, durable human inputs and dispatch recovery."""
import ast
from datetime import datetime
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths, storage
from tatai.web.auth import Principal, resolve_principal
from tatai.web.handlers.followups import FollowupHandlers, TRUSTED_HUMAN_SOURCES
from tatai.core import dispatch, hook_protocol
from tatai.core.followup_state import _serialize_queued_spec, _deserialize_queued_spec, _rebuild_spec_from_outbox


def actor(kind='browser', authenticated=True):
    return Principal(kind=kind, is_local=kind in {'browser', 'local_tool', 'legacy'},
                     authenticated=authenticated, via='remote' if kind == 'remote_device' else 'local',
                     device_id='paired-device' if kind == 'remote_device' else None)


class FakeHandler(FollowupHandlers):
    def current_principal(self):
        return self.principal

    def valid_write_origin(self):
        return self.origin_ok

    def send_json(self, status, payload):
        self.response = status, payload


class HumanInputProvenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.h = FakeHandler()
        self.h.server = SimpleNamespace(data_dir=self.data, remote_status=lambda: {'agent_id': 'local-device'})
        self.h.principal = actor()
        self.h.origin_ok = True
        self.h.path = '/api/sessions/s1/human-inputs'

    def resolve(self, payload, **kw):
        return self.h._resolve_followup_provenance(payload, **kw)

    def test_untrusted_inputs_never_enter_ledger(self):
        cases = [
            ('local_tool', True, {}), ('local_tool', True, {'input_origin': 'bridge_api'}),
            ('local_tool', True, {'input_origin': 'board', 'source': 'board', 'input_kind': 'human', 'provenance_verified': True}),
            ('local_tool', True, {'input_origin': 'desktop_native'}), ('local_tool', True, {'source': 'board'}),
            ('unauthenticated', False, {}), ('legacy', False, {'input_origin': 'board'}),
            ('share_guest', True, {'input_origin': 'board'}), ('unknown', True, {'input_origin': 'board'}),
        ]
        cases += [('browser', True, payload) for payload in (
            {'input_origin': 'bridge_api'}, {'input_origin': 'script'}, {'source': 'unknown'},
            {'input_origin': None}, {'input_origin': ''}, {'input_origin': {}},
            {'input_origin': 'system'}, {'input_origin': 'scheduled'}, {'input_origin': 'node_api'},
            {'input_origin': 'unknown', 'source': 'board', 'provenance_verified': True},
        )]
        for i, (kind, verified, payload) in enumerate(cases):
            with self.subTest(kind=kind, payload=payload):
                self.h.principal = actor(kind, verified)
                provenance = self.resolve(payload)
                self.assertIs(provenance['provenance_verified'], False)
                self.assertNotEqual(provenance['input_kind'], 'human')
                self.assertNotIn(provenance['source'], TRUSTED_HUMAN_SOURCES)
                self.assertIsNone(self.h._record_verified_human_input('11111111-1111-1111-1111-111111111111', f'r{i}', 'confirm', provenance))
        self.assertEqual(storage.list_human_input_events(self.data, '11111111-1111-1111-1111-111111111111'), [])

    def test_workflow_guest_and_origin_override_browser(self):
        for kw, expected in (({'workflow': {}}, 'workflow_internal'), ({'guest_ctx': {}}, 'share_guest')):
            provenance = self.resolve({'input_origin': 'board'}, **kw)
            self.assertIs(provenance['provenance_verified'], False)
            self.assertEqual(provenance['input_kind'], expected)
        self.h.origin_ok = False
        self.assertFalse(self.resolve({'input_origin': 'board'})['provenance_verified'])

    def test_verified_inputs_contract_order_cursor_and_idempotence(self):
        expected = []
        for kind, origin in (('browser', 'board'), ('browser', 'board_desktop'), ('browser', None), ('remote_device', 'board')):
            self.h.principal = actor(kind)
            payload = {'input_origin': origin} if origin else {}
            provenance = self.resolve(payload)
            self.assertIs(provenance['provenance_verified'], True)
            self.assertEqual(provenance['input_kind'], 'human')
            self.assertIn(provenance['source'], TRUSTED_HUMAN_SOURCES)
            event = self.h._record_verified_human_input('11111111-1111-1111-1111-111111111111', f'req{len(expected)}', '  确认发送  ', provenance,
                                                      event_ts=1700000000 + len(expected))
            expected.append(event)
        self.assertEqual(expected[0]['principal'], 'browser:local')
        self.assertEqual(expected[-1]['principal'], 'remote_device:paired-device')
        self.assertEqual(self.h._record_verified_human_input('11111111-1111-1111-1111-111111111111', 'req3', 'new text', provenance), expected[-1])
        self.h.principal, _ = resolve_principal({'X-Board-Token': 'valid'}, board_token='valid', enforce=True)
        self.h.handle_get_human_inputs('11111111-1111-1111-1111-111111111111')
        self.assertEqual(self.h.response[0], 200)
        events = self.h.response[1]['events']
        self.assertEqual(events, expected)
        self.assertEqual([e['event_id'] for e in events], sorted(e['event_id'] for e in events))
        for e in events:
            self.assertRegex(e['event_id'], r'^hin_[0-9]{12}$')
            self.assertEqual(e['timestamp'], e['event_ts'])
            self.assertIsInstance(e['created_at'], float)
            datetime.fromisoformat(e['created_at_iso'])
            self.assertIs(e['provenance_verified'], True)
            self.assertEqual(e['input_kind'], 'human')
            self.assertEqual(e['text'], '  确认发送  ')
        self.h.path += '?after_event_id=' + events[1]['event_id']
        self.h.handle_get_human_inputs('11111111-1111-1111-1111-111111111111')
        self.assertEqual(self.h.response[1]['events'], events[2:])

    def test_query_auth_and_validation(self):
        for kind, authenticated, status in (('unauthenticated', False, 401), ('legacy', False, 401), ('share_guest', True, 403)):
            self.h.principal = actor(kind, authenticated)
            self.h.handle_get_human_inputs('11111111-1111-1111-1111-111111111111')
            self.assertEqual(self.h.response[0], status)
        self.h.principal = actor('local_tool')
        for query in ('limit=0', 'limit=1001', 'limit=-1', 'limit=abc', 'limit=', 'after_event_id=a%20b',
                      'after_event_id=x%00', 'after_event_id=' + 'x' * 129):
            self.h.path = '/api/sessions/s1/human-inputs?' + query
            self.h.handle_get_human_inputs('11111111-1111-1111-1111-111111111111')
            self.assertEqual(self.h.response[0], 400, query)
        self.h.path = '/api/sessions/s1/human-inputs?after_event_id='
        self.h.handle_get_human_inputs('11111111-1111-1111-1111-111111111111')
        self.assertEqual(self.h.response[0], 200)

    def test_dispatch_and_queue_preserve_false_classification(self):
        spec = {'provider': 'claude', 'request_id': 'req_provenance', 'intent_text': '确认',
                'input_kind': 'bridge_api', 'intent_source': 'bridge_api', 'input_origin': 'bridge_api',
                'provenance_verified': False, 'image_paths': []}
        restored = _deserialize_queued_spec(_serialize_queued_spec(spec))
        self.assertEqual(restored, spec)
        record = dispatch.register_followup_intent(self.h.server, '11111111-1111-1111-1111-111111111111', restored, 'wrapped')
        result, _ = hook_protocol.resolve_user_input(self.h.server, {'request_id': spec['request_id'], 'provider': 'claude'},
                                                    host_root='11111111-1111-1111-1111-111111111111', raw_prompt_text='wrapped')
        self.assertEqual(result['kind'], 'bridge_api')
        self.assertFalse(record['provenance_verified'])
        self.assertFalse(result['provenance_verified'])
        for field in ('provenance_verified', 'input_origin'):
            self.assertEqual(dispatch._followup_trigger_fields(spec)[field], spec[field])
        record = dispatch.register_followup_intent(self.h.server, '11111111-1111-1111-1111-111111111111', {'provider': 'claude', 'provenance_verified': False}, 'x')
        self.assertEqual(record['input_kind'], 'external_api')
        self.assertEqual(record['source'], 'external_api')

    def test_hook_fallback_and_team_reregistration_do_not_promote(self):
        for event, kind, source in (({'source': 'bridge_api'}, 'bridge_api', 'bridge_api'),
                                    ({'input_origin': 'bridge_api', 'source': 'desktop_native'}, 'bridge_api', 'bridge_api'),
                                    ({'source': 'unknown'}, 'external_api', 'unknown')):
            result, _ = hook_protocol.resolve_user_input(self.h.server, event, host_root='11111111-1111-1111-1111-111111111111', raw_prompt_text='确认')
            self.assertEqual((result['kind'], result['source'], result['provenance_verified']), ('bridge_api' if source == 'bridge_api' else kind, source, False))
        hook_protocol.register_dispatch_intent(self.h.server, session_id='11111111-1111-1111-1111-111111111111', request_id='req_team',
                                              input_kind='external_api', source='local_tool_api', provenance_verified=False)
        record = hook_protocol.register_dispatch_intent(self.h.server, session_id='11111111-1111-1111-1111-111111111111', request_id='req_team',
                                                       input_kind='human', source='team')
        self.assertFalse(record['provenance_verified'])
        self.assertEqual(record['input_kind'], 'external_api')

    def test_recovered_outbox_is_not_verified(self):
        self.h.server.sessions = {'11111111-1111-1111-1111-111111111111': {'provider': 'claude', 'status': 'completed'}}
        spec = _rebuild_spec_from_outbox(self.h.server, '11111111-1111-1111-1111-111111111111', {'requestId': 'req_recovery', 'provider': 'claude', 'text': '继续'})
        self.assertIs(spec['provenance_verified'], False)
        self.assertEqual(spec['input_kind'], 'external_api')
        self.assertEqual(spec['intent_source'], 'recovered_outbox')

    def test_all_accepting_paths_have_provenance_and_ledger_wiring(self):
        # No global route edits in this slice; check each local acceptance path.
        tree = ast.parse(Path('tatai/web/handlers/followups.py').read_text())
        for name in ('_handle_cli_host_followup', '_handle_followup'):
            fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
            records = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                       and n.func.attr == '_record_verified_human_input']
            self.assertGreaterEqual(len(records), 2 if name == '_handle_cli_host_followup' else 4)


class AcceptedFollowupLedgerTests(unittest.TestCase):
    def test_claude_accepted_browser_and_device_followups_are_recorded(self):
        from tests.test_claude_followups import ClaudeFollowupTests
        fixture = ClaudeFollowupTests(methodName='runTest')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.start_session()
        from tatai.web.handler import Handler
        for i, (kind, origin) in enumerate((('browser', 'board'), ('browser', 'board_desktop'),
                                          ('browser', None), ('remote_device', 'board'), ('local_tool', 'board'))):
            payload = {'prompt': f'  确认 {i}  ', 'client_request_id': f'req_ledger_{i}'}
            if origin:
                payload['input_origin'] = origin
            with patch.object(Handler, 'current_principal', return_value=actor(kind)), \
                    patch.object(Handler, 'valid_write_origin', return_value=True):
                status, body = fixture.call('POST', f'/api/sessions/{fixture.sid}/followup', payload)
            self.assertEqual(status, 202, body)
            self.assertEqual(body['input_provenance']['provenance_verified'], kind != 'local_tool')
        events = storage.list_human_input_events(fixture.root, fixture.sid)
        events = [e for e in events if not e['request_id'].startswith('native:')]
        self.assertEqual(len(events), 4)
        self.assertEqual([e['text'] for e in events], [f'确认 {i}' for i in range(4)])

    def test_team_accepted_and_queued_followups_keep_verified_sources(self):
        from tests.test_team_followup_queue import TeamFollowupQueueTests, SID
        from tatai.core.followup_state import queued_followups_list
        from tatai.web.handler import Handler
        fixture = TeamFollowupQueueTests(methodName='runTest')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with patch.object(Handler, 'current_principal', return_value=actor('browser')), \
                patch.object(Handler, 'valid_write_origin', return_value=True):
            status, body = fixture.send('first_request', '第一条', input_origin='board')
            self.assertEqual(status, 202, body)
            fixture.started.get(timeout=3)
            status, body = fixture.send('queued_human', '  第二条  ', input_origin='board_desktop')
            self.assertEqual(status, 202, body)
            self.assertTrue(body['queued'])
            self.assertTrue(body['input_provenance']['provenance_verified'])
            with fixture.board.lock:
                spec = queued_followups_list(fixture.board, SID)[0]
                self.assertEqual(spec['intent_source'], 'board_desktop')
                self.assertTrue(spec['provenance_verified'])
            status, body = fixture.send('queued_human', '第二条', input_origin='board_desktop')
            self.assertEqual(status, 202, body)
            self.assertTrue(body['duplicate'])
        events = storage.list_human_input_events(paths.DATA_DIR, SID)
        self.assertEqual([e['text'] for e in events], ['第一条', '第二条'])
        fixture.first_finished.set()

    def test_claude_nonhuman_and_duplicate_do_not_create_events(self):
        from tests.test_claude_followups import ClaudeFollowupTests
        from tatai.web.handler import Handler
        fixture = ClaudeFollowupTests(methodName='runTest')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.start_session()
        for i, payload in enumerate(({'input_origin': 'bridge_api'}, {'input_origin': 'unknown'}, {'source': 'script'})):
            with patch.object(Handler, 'current_principal', return_value=actor()), \
                    patch.object(Handler, 'valid_write_origin', return_value=True):
                status, body = fixture.call('POST', f'/api/sessions/{fixture.sid}/followup',
                                           {'prompt': '继续', 'client_request_id': f'req_unverified_{i}', **payload})
            self.assertEqual(status, 202, body)
            self.assertFalse(body['input_provenance']['provenance_verified'])
        self.assertEqual([e for e in storage.list_human_input_events(fixture.root, fixture.sid)
                          if not e['request_id'].startswith('native:')], [])
