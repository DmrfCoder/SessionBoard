"""Antigravity's HTTP hook and answer paths with a protocol v2 extension."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import unittest
from unittest.mock import patch

from tests import test_antigravity_desktop_question_takeover as fixtures
from tatai.core import archive_bridge, hook_bridge, hook_protocol
from tatai.hosts.antigravity import app, watch
from tatai.hosts.antigravity.state import antigravity_sidecar, antigravity_waits, set_antigravity_transport_mode
from tatai.web import routes
from tatai.web.handlers import antigravity as handler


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
            if before_reply:
                before_reply(payload)
            return {'ok': True, 'output': {}}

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
