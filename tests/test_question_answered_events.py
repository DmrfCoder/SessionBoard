"""Antigravity's HTTP hook and answer paths with a protocol v2 extension."""
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import threading
import time
import unittest
from unittest.mock import patch

from antigravity_followups import delivery_text
from tests import test_antigravity_desktop_question_takeover as fixtures
from tatai.core import archive_bridge, hook_bridge, hook_protocol, worktree_guard
from tatai.hosts.antigravity import app, watch
from tatai.hosts.antigravity.state import antigravity_sidecar, antigravity_waits, set_antigravity_transport_mode
from tatai.web import routes
from tatai.web.handlers import antigravity as handler
from tatai.web.handlers import followups


class AntigravityQuestionAnsweredTests(unittest.TestCase):
    setUp = fixtures.AntigravityDesktopTakeoverTests.setUp
    transcript = fixtures.AntigravityDesktopTakeoverTests.transcript
    desktop_question = fixtures.AntigravityDesktopTakeoverTests.desktop_question
    app_ready = fixtures.AntigravityDesktopTakeoverTests.app_ready
    open_live_question = fixtures.AntigravityDesktopTakeoverTests.open_live_question
    answer = fixtures.AntigravityDesktopTakeoverTests.answer
    hook = fixtures.AntigravityDesktopTakeoverTests.hook
    poll_wait = fixtures.AntigravityDesktopTakeoverTests.poll_wait
    browser = fixtures.AntigravityDesktopTakeoverTests.browser

    def capture_policy_events(self, before_reply=None):
        events = []
        extension = archive_bridge.HookExtension(
            'test-receipt', 'Test', 'http://127.0.0.1:1', None, frozenset({'hook_policy'}), protocol_version=2,
        )

        def request(_extension, payload):
            events.append(payload)
            response = before_reply(payload) if before_reply else None
            return response if response is not None else {'ok': True, 'output': {}}

        self.patches.enter_context(patch.object(hook_bridge, '_hook_bridge_disabled', return_value=False))
        self.patches.enter_context(patch.object(archive_bridge, 'hook_extensions', return_value=[extension]))
        self.patches.enter_context(patch.object(hook_bridge, '_request_extension', side_effect=request))
        return events

    def test_stale_desktop_submit_waits_for_slow_policy_then_resolves_live_ticket(self):
        path = self.transcript(self.native, [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '开始执行'},
            *({'type': 'METADATA'} for _ in range(3)),
            {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [fixtures.ASK]},
        ])
        sid = self.hook('PreInvocation', transcriptPath=str(path))['session_id']
        self.assertEqual(self.browser('GET', f'/api/sessions/{sid}/questions')[1]['pending'][0]['id'], 'desktop-4')
        with self.board.lock:
            self.board.sessions[sid]['created_by_board'] = True
        entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
        registry = hook_protocol.in_flight_question_registry(self.board)
        wait_for_release = registry.wait_for_release
        request_policy = hook_bridge.request_policy

        def slow_policy(board, event):
            if event['hook_event_name'] == 'PreToolUse':
                entered.set()
                if not release.wait(4):
                    raise RuntimeError('test did not release policy')
            return request_policy(board, event)

        def wait_for_question(key, timeout):
            waiting.set()
            return wait_for_release(key, timeout)

        events = self.capture_policy_events()
        discovery = [{'native_session_id': self.native, 'transcript_path': str(path), 'title': '测试',
                      'updated_at': time.time(), 'running': True, 'idle': False, 'archived': False}]
        with patch.object(hook_bridge, 'request_policy', side_effect=slow_policy), \
                patch.object(registry, 'wait_for_release', side_effect=wait_for_question), \
                patch.object(handler, 'cancel_antigravity_invocation') as cancel, \
                ThreadPoolExecutor(max_workers=2) as executor:
            hook = executor.submit(self.hook, 'PreToolUse', transcriptPath=str(path), toolCall=fixtures.ASK, stepIdx=4)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(registry.get(sid)[1], {
                    'step_index': 4, 'canonical_key': hook_protocol.canonical_question_key(fixtures.QUESTIONS),
                })
                self.assertIsNone(routes._antigravity_pending_desktop_question(
                    self.board, sid, self.board.sessions[sid], path,
                ))
                with patch.object(handler.antigravity_sessions, 'discover_sessions', return_value=(discovery, [])):
                    watch.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
                self.assertFalse(self.board.sessions[sid].get('desktop_awaiting_question'))
                submission = executor.submit(self.answer, sid, 'desktop-4')
                self.assertTrue(waiting.wait(2))
                self.assertFalse(submission.done())
            finally:
                release.set()
            ticket = hook.result(timeout=3)['wait']['ticket']
            status, response = submission.result(timeout=3)
            self.assertEqual(status, 200, response)
            self.assertTrue(response['resolved'])
        cancel.assert_not_called()
        self.assertIsNone(registry.get(sid))
        self.assertTrue(self.poll_wait(ticket)['done'])
        receipts = [p['question_reply'] for p in events if p['hook_event_name'] == 'QuestionAnswered']
        self.assertEqual(len(receipts), 1)
        self.assertEqual((receipts[0]['question_id'], receipts[0]['delivery_channel']), (ticket, 'live_ticket'))

    def test_concurrent_live_answers_emit_once_and_host_waits_for_receipt(self):
        sid, path = self.desktop_question()
        ticket = self.open_live_question(sid, path)
        waits = antigravity_waits(self.board)
        entered, release, delivered = threading.Event(), threading.Event(), threading.Event()

        def before_reply(payload):
            if payload['hook_event_name'] == 'QuestionAnswered':
                entered.set()
                if release.wait(4):
                    delivered.set()

        def resolve(*args):
            self.assertTrue(delivered.is_set())
            return original_resolve(*args)

        events = self.capture_policy_events(before_reply)
        original_resolve = waits.resolve
        with patch.object(waits, 'resolve', side_effect=resolve) as settle, ThreadPoolExecutor() as executor:
            first = executor.submit(self.answer, sid, ticket)
            try:
                self.assertTrue(entered.wait(3))
                self.assertIsNone(waits.poll(ticket)['result'])
                self.assertEqual(self.answer(sid, ticket)[0], 409)
                settle.assert_not_called()
            finally:
                release.set()
            self.assertEqual(first.result(timeout=3)[0], 200)
        settle.assert_called_once()
        self.assertEqual(len([p for p in events if p['hook_event_name'] == 'QuestionAnswered']), 1)

    def test_failed_live_notification_releases_claim_for_retry(self):
        sid, path = self.desktop_question()
        ticket = self.open_live_question(sid, path)
        with patch.object(hook_bridge, 'notify_question_answered', side_effect=OSError('policy error')), \
                self.assertLogs(handler.__name__, level='ERROR'):
            self.assertEqual(self.answer(sid, ticket)[0], 503)
        pending = antigravity_waits(self.board).pending(sid, 'question')
        self.assertEqual([t['id'] for t in pending], [ticket])
        self.assertFalse(pending[0].get('resolving'))
        self.assertEqual(self.answer(sid, ticket)[0], 200)

    def test_failed_pretool_policy_releases_reservation(self):
        sid, path = self.desktop_question()
        with self.board.lock:
            self.board.sessions[sid]['created_by_board'] = True
        registry = hook_protocol.in_flight_question_registry(self.board)

        def fail_policy(_board, _event):
            self.assertIsNotNone(registry.get(sid))
            raise OSError('policy error')

        with patch.object(hook_bridge, 'request_policy', side_effect=fail_policy) as request:
            with self.assertRaisesRegex(AssertionError, r'503 != 200.*policy error'):
                self.hook('PreToolUse', transcriptPath=str(path), toolCall=fixtures.ASK, stepIdx=1)
        request.assert_called_once()
        self.assertIsNone(registry.get(sid))

    def test_desktop_takeover_emits_receipt_then_restores_structured_input_in_next_hook(self):
        sid, path = self.desktop_question()
        self.app_ready()
        sidecar = antigravity_sidecar(self.board)
        sidecar.poll(wait_seconds=0)
        events = self.capture_policy_events()

        def cancel(_native_id):
            receipts = [p['question_reply'] for p in events if p['hook_event_name'] == 'QuestionAnswered']
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]['delivery_channel'], 'desktop_takeover')
            self.assertEqual(receipts[0]['source'], 'board_desktop')
            self.assertEqual(receipts[0]['answers'][0]['selected_options'], ['方案 B'])
            self.hook('Stop', transcriptPath=str(path), terminationReason='USER_CANCELED', fullyIdle=True)
            return True

        with patch.object(handler, 'cancel_antigravity_invocation', side_effect=cancel), \
                patch.object(app, 'direct_bridge_available', return_value=False):
            status, response = self.answer(sid)
        self.assertEqual(status, 200, response)
        job = sidecar.poll(wait_seconds=0)
        self.hook('PreInvocation', transcriptPath=str(path), lastUserInput=job['prompt'], invocationNum=1, executionNum=2)
        payload = next(p for p in reversed(events) if p['hook_event_name'] == 'PreInvocation')
        self.assertEqual(payload['user_input']['resolution'], 'registry_request_id')
        self.assertEqual(payload['user_input']['kind'], 'question_answer')
        self.assertEqual(payload['user_input']['source'], 'board_desktop')
        self.assertTrue(payload['user_input']['text'].endswith('采用哪种方案？：方案 B'))
        self.assertEqual(payload['question_reply'], events[0]['question_reply'])

    def test_new_app_session_first_hook_restores_original_prompt_before_launch_returns(self):
        set_antigravity_transport_mode('app', self.data)
        events = self.capture_policy_events()
        raw = '1\n\n正文引用 <session-board-request>examples_only</session-board-request>'

        def launch(job, *, timeout):
            self.assertNotEqual(job['prompt'], raw)
            self.hook('PreInvocation', lastUserInput=job['prompt'], invocationNum=1)
            return {'ok': True, 'conversation_id': self.native}

        with patch.object(handler, 'direct_bridge_available', return_value=True), \
                patch.object(handler, 'run_direct_agentapi_job', side_effect=launch):
            status, response = self.browser('POST', '/api/threads', {
                'host': 'antigravity', 'chat': True, 'prompt': raw,
            })
        self.assertEqual(status, 201, response)
        payload = next(p for p in events if p['hook_event_name'] == 'PreInvocation')
        self.assertEqual(payload['user_input']['text'], raw)
        self.assertEqual(payload['user_input']['resolution'], 'registry_request_id')
        self.assertTrue(payload['user_input']['request_id'].startswith('launch_'))

    def test_app_followup_replaces_frozen_launch_prompt_through_jit_and_continuation(self):
        set_antigravity_transport_mode('app', self.data)
        launch_prompt = []

        def respond(payload):
            if payload['hook_event_name'] == 'PreInvocation' and payload['client_timeout_ms'] == 3500:
                return archive_bridge.TransportResult(error_kind='timeout', elapsed_ms=3500, retryable=True)

        events = self.capture_policy_events(respond)

        def launch(job, *, timeout):
            launch_prompt.append(job['prompt'])
            self.hook('PreInvocation', lastUserInput=job['prompt'], invocationNum=1, executionNum=1)
            return {'ok': True, 'conversation_id': self.native}

        with patch.object(handler, 'direct_bridge_available', return_value=True), \
                patch.object(handler, 'run_direct_agentapi_job', side_effect=launch):
            status, response = self.browser('POST', '/api/threads', {
                'host': 'antigravity', 'chat': True, 'prompt': '首轮原始请求',
            })
        self.assertEqual(status, 201, response)
        sid = response['threadId']
        self.hook('Stop', lastUserInput=launch_prompt[0], executionNum=1)
        guard = self.board._hook_policy_guard[(('antigravity', sid), 'test-receipt')]
        old_generation = guard.entry_generation
        request_id = 'req_second_app_turn'

        with patch.object(followups, 'direct_bridge_available', return_value=True), \
                patch.object(followups, 'start_direct_antigravity_send') as send:
            status, response = self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '1', 'client_request_id': request_id,
            })
        self.assertEqual(status, 202, response)
        send.assert_called_once()
        envelope = send.call_args.kwargs['prompt']
        # Exercise the compatibility view with the same Worktree wrapper used on managed launches.
        hook_protocol.register_dispatch_intent(
            self.board, session_id=sid, provider='antigravity', request_id=request_id, raw_text='1',
            delivered_prompt=worktree_guard.WORKTREE_DEPLOY_CONSTRAINT + '\n\n' + envelope,
        )
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            self.hook('PreInvocation', lastUserInput=launch_prompt[0], invocationNum=1, executionNum=2)
        second = events[-1]
        self.assertEqual(second['user_input']['text'], '1')
        self.assertEqual(second['user_input']['request_id'], request_id)
        self.assertEqual(second['user_input']['resolution'], 'registry_request_id')
        self.assertTrue(second['turn']['is_new_user_turn'])
        self.assertEqual(second['turn']['turn_seq'], 2)
        self.assertEqual(second['client_timeout_ms'], 3500)
        self.assertEqual(second['prompt'], envelope)
        self.assertIn('entry_failure', stderr.getvalue())
        self.assertGreater(guard.entry_generation, old_generation)
        self.assertEqual(guard.entry_retry_prompt, envelope)
        self.assertEqual(guard.unsettled_entry_prompt, envelope)

        self.hook('PreToolUse', lastUserInput=launch_prompt[0], executionNum=2, toolCall={'name': 'read_file'})
        jit = next(event for event in events if event['client_timeout_ms'] == 2500)
        self.assertEqual(jit['prompt'], envelope)
        self.assertEqual(jit['user_input']['text'], '1')
        self.assertEqual(jit['turn']['phase'], 'recovery')
        self.assertEqual(jit['turn']['turn_id'], second['turn']['turn_id'])
        self.hook('PreInvocation', lastUserInput=launch_prompt[0], invocationNum=2, executionNum=2)
        continuation = events[-1]
        self.assertEqual(continuation['client_timeout_ms'], 1200)
        self.assertEqual(continuation['prompt'], envelope)
        self.assertEqual(continuation['turn']['phase'], 'continuation')
        self.assertEqual(continuation['turn']['turn_id'], second['turn']['turn_id'])
        self.hook('PreInvocation', lastUserInput='', invocationNum=3, executionNum=2)
        self.assertEqual(events[-1]['prompt'], envelope)
        self.assertEqual(events[-1]['turn']['turn_id'], second['turn']['turn_id'])

    def test_running_app_dispatch_establishes_missing_baseline_then_yields_to_native_input(self):
        events = self.capture_policy_events()
        native_input = '<USER_REQUEST>原生首轮</USER_REQUEST>'
        sid = self.hook('PreInvocation', lastUserInput=native_input, executionNum=1)['session_id']
        self.hook('Stop', lastUserInput=native_input, executionNum=1)
        for request_id, text in (('req_regular_1', '看板追问'), ('req_mid_turn_2', '1')):
            hook_protocol.register_dispatch_intent(self.board, session_id=sid, provider='antigravity',
                                                   request_id=request_id, raw_text=text,
                                                   delivered_prompt=delivery_text(text, request_id))
        with self.board.lock:
            self.board.sessions[sid].pop('_last_hook_raw_input_fp', None)
            self.board.followups[sid] = dict(provider='antigravity', transport='app_sidecar', status='running',
                                             client_request_id='req_regular_1', mid_turn_request_ids=['req_mid_turn_2'])
        self.hook('PreInvocation', lastUserInput=native_input, executionNum=2)
        self.assertEqual(events[-1]['user_input']['request_id'], 'req_mid_turn_2')
        self.assertEqual(events[-1]['user_input']['text'], '1')
        self.assertEqual(events[-1]['user_input']['resolution'], 'registry_request_id')
        self.assertEqual(self.board.sessions[sid]['_last_hook_raw_input_fp'],
                         hook_protocol.prompt_fingerprint(native_input))

        new_native_input = '<USER_REQUEST>桌面上的新发言</USER_REQUEST>'
        for invocation in (1, 2):
            self.hook('PreInvocation', lastUserInput=new_native_input, executionNum=3, invocationNum=invocation)
            self.assertEqual(events[-1]['user_input']['source'], 'desktop_native')
            self.assertIsNone(events[-1]['user_input']['request_id'])
            self.assertEqual(events[-1]['user_input']['text'], '桌面上的新发言')
            self.assertIs(events[-1]['turn']['is_new_user_turn'], invocation == 1)
        with self.board.lock:
            self.board.followups[sid]['status'] = 'completed'
        self.hook('PreInvocation', lastUserInput='<USER_REQUEST>结束后从桌面发言</USER_REQUEST>', executionNum=4)
        self.assertEqual(events[-1]['user_input']['resolution'], 'host_native')
        self.assertEqual(events[-1]['user_input']['text'], '结束后从桌面发言')

    def test_native_desktop_mid_turn_restores_frozen_input_until_stop(self):
        set_antigravity_transport_mode('app', self.data)
        self.app_ready()
        events = self.capture_policy_events()
        native_input = '<USER_REQUEST>原生首轮</USER_REQUEST>'
        sid = self.hook('PreInvocation', lastUserInput=native_input, executionNum=1)['session_id']
        original_turn = events[-1]['turn']['turn_id']
        request_id = 'req_native_mid_turn'
        self.assertNotIn(sid, self.board.followups)
        path = f'/api/sessions/{sid}/followup'
        with patch.object(followups, 'direct_bridge_available', return_value=True):
            status, response = self.browser('POST', path, {
                'prompt': '插话原文', 'client_request_id': request_id,
            })
        self.assertEqual(status, 202, response)
        self.assertTrue(response['queued'])

        with patch.object(followups, 'antigravity_mid_turn_bridge_ready', return_value=True), \
                patch.object(app, 'direct_bridge_available', return_value=True), \
                patch.object(app, 'run_direct_agentapi_job', return_value={'ok': True}) as send:
            status, response = self.browser('POST', path, {'send_now': request_id})
        self.assertEqual(status, 200, response)
        self.assertTrue(response['mid_turn'])
        send.assert_called_once()
        self.assertEqual(self.board.sessions[sid]['_mid_turn_request_id'], request_id)
        self.assertNotIn(sid, self.board.followups)

        self.hook('PreInvocation', lastUserInput=native_input, executionNum=1, invocationNum=2)
        mid_turn = events[-1]
        self.assertEqual(mid_turn['user_input']['request_id'], request_id)
        self.assertEqual(mid_turn['user_input']['text'], '插话原文')
        self.assertEqual(mid_turn['user_input']['resolution'], 'registry_request_id')
        self.assertTrue(mid_turn['turn']['is_new_user_turn'])
        self.assertNotEqual(mid_turn['turn']['turn_id'], original_turn)

        self.hook('Stop', lastUserInput=native_input, executionNum=1)
        self.assertNotIn('_mid_turn_request_id', self.board.sessions[sid])
        self.hook('PreInvocation', lastUserInput='<USER_REQUEST>桌面下一轮</USER_REQUEST>', executionNum=2)
        self.assertEqual(events[-1]['user_input']['text'], '桌面下一轮')
        self.assertEqual(events[-1]['user_input']['resolution'], 'host_native')
        self.assertIsNone(events[-1]['user_input']['request_id'])

    def test_question_receipt_transport_failures_are_diagnosed_and_release_the_live_ticket(self):
        sid, path = self.desktop_question()
        failure = None

        def respond(payload):
            if payload['hook_event_name'] == 'QuestionAnswered':
                return failure

        events = self.capture_policy_events(respond)
        for error_kind, http_status in (('timeout', None), ('http_status', 503)):
            with self.subTest(error=error_kind), patch('sys.stderr', new_callable=StringIO) as stderr:
                failure = archive_bridge.TransportResult(error_kind=error_kind, http_status=http_status, retryable=True)
                ticket = self.open_live_question(sid, path)
                self.assertEqual(self.answer(sid, ticket)[0], 200)
                self.assertTrue(self.poll_wait(ticket)['done'])
                self.assertEqual(events[-1]['client_timeout_ms'], 4000)
                record, = hook_bridge.get_policy_diagnostics(self.board, session_id=sid, clear=True)
                self.assertEqual((record['hook_event_name'], record['error_kind']), ('QuestionAnswered', error_kind))
                self.assertIn('[hook-policy] WARNING:', stderr.getvalue())
                self.assertIn('hook_event_name=QuestionAnswered', stderr.getvalue())

        with patch.object(hook_bridge, 'request_policy', side_effect=OSError), \
                patch('sys.stderr', new_callable=StringIO) as stderr:
            self.assertEqual(hook_bridge.notify_question_answered(
                self.board, sid, {'id': 'question-1', 'questions': fixtures.QUESTIONS}, {'q0': '方案 B'},
                provider='antigravity', delivery_channel='live_ticket',
            ), {})
            self.assertIn('QuestionAnswered notification failed', stderr.getvalue())
