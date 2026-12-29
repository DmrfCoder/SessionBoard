"""Antigravity's HTTP hook and answer paths with a protocol v2 extension."""
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import json
import threading
import time
import unittest
from unittest.mock import patch

from tests import test_antigravity_desktop_question_takeover as fixtures
from antigravity_followups import delivery_text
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

    def answered_transcript(self, path, *, parallel=False, new_turn=False):
        calls = ([{'name': 'update_focus', 'args': {'focus': '验证'}}] if parallel else []) + [fixtures.ASK]
        records = [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '实现新特性'},
            {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': calls},
        ]
        if parallel:
            records.append({'type': 'GENERIC', 'status': 'DONE', 'content': 'focus updated'})
        records.append({'type': 'GENERIC', 'status': 'DONE', 'content': 'A1: 方案 B\nCompleted At: now'})
        if new_turn:
            records.append({'type': 'USER_INPUT', 'content': '下一轮'})
        full = path.with_name('transcript_full.jsonl')
        full.write_text(''.join(json.dumps(dict(record, step_index=i)) + '\n'
                                for i, record in enumerate(records)), encoding='utf-8')
        return full

    def native_receipts(self, events):
        return [payload for payload in events if payload['hook_event_name'] == 'QuestionAnswered']

    def injected_text(self, response):
        return '\n'.join(step.get('systemMessage', {}).get('systemMessage', '')
                         for step in response['output'].get('injectSteps', []))

    def archive_reply(self, payload):
        if payload['hook_event_name'] == 'QuestionAnswered':
            return {'ok': True, 'output': {'additionalContext': '已绑定的档案背景'}}

    def test_native_posttool_receipt_then_single_preinvocation_context(self):
        sid, path = self.desktop_question()
        events = self.capture_policy_events(self.archive_reply)
        full = self.answered_transcript(path)
        post = self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK,
                         stepIdx=1, toolResponse='A1: 方案 B')
        self.assertNotIn('injectSteps', post['output'])
        receipts = self.native_receipts(events)
        self.assertEqual(len(receipts), 1)
        reply = receipts[0]['question_reply']
        self.assertEqual((reply['delivery_channel'], reply['source']), ('desktop_native', 'desktop_native'))
        self.assertEqual(reply['answers'][0]['selected_options'], ['方案 B'])
        self.assertEqual(receipts[0]['native_session_id'], self.native)
        self.assertEqual(receipts[0]['cwd'], str(self.workspace))
        self.assertEqual(receipts[0]['transcript_path'], str(full.resolve()))
        self.assertFalse(self.board.sessions[sid].get('desktop_awaiting_question'))
        self.assertIsNone(hook_protocol.desktop_question_tracker(self.board).get_pending(('antigravity', sid)))
        first = self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2)
        self.assertEqual(self.injected_text(first).count('已绑定的档案背景'), 1)
        for step in first['output'].get('injectSteps', []):
            self.assertNotIn('metadata', step.get('systemMessage', {}))
        self.assertNotIn('已绑定的档案背景', self.injected_text(
            self.hook('PreInvocation', transcriptPath=str(full), invocationNum=3)))
        self.assertEqual(len(self.native_receipts(events)), 1)

    def _native_tool_step_chain(self, *, landed, parallel=False, planner_landed=True, tool_step=None):
        sid, path = self.desktop_question()
        if not planner_landed:
            self.transcript(self.native, [
                {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '实现新特性'},
            ])
        if tool_step is None and planner_landed:
            tool_step = 3 if parallel else 2
        events = self.capture_policy_events(self.archive_reply)
        self.hook('PreToolUse', transcriptPath=str(path), toolCall=fixtures.ASK, stepIdx=tool_step)
        pending = hook_protocol.desktop_question_tracker(self.board).get_pending(('antigravity', sid))
        self.assertEqual(pending['step_index'], 1 if planner_landed else tool_step)
        full = self.answered_transcript(path, parallel=parallel) if landed else path
        self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK,
                  stepIdx=tool_step, toolResponse='A1: 方案 B')
        receipts = self.native_receipts(events)
        self.assertEqual(len(receipts), 1)
        if landed or planner_landed:
            self.assertEqual(receipts[0]['question_reply']['question_id'], 'desktop-native-1')
        if not landed:
            full = self.answered_transcript(path, parallel=parallel)
        first = self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2)
        self.assertEqual(self.injected_text(first).count('已绑定的档案背景'), 1)
        self.hook('PreInvocation', transcriptPath=str(full), invocationNum=3)
        self.assertEqual(len(self.native_receipts(events)), 1)

    def test_tool_step_posttool_with_landed_answer_uses_planner_once(self):
        self._native_tool_step_chain(landed=True)

    def test_answer_lands_after_pretool_overrides_pending_tool_step(self):
        self._native_tool_step_chain(landed=True, planner_landed=False, tool_step=2)

    def test_tool_step_posttool_before_answer_lands_uses_pending_planner_once(self):
        self._native_tool_step_chain(landed=False)

    def test_parallel_tool_response_uses_planner_not_result_step_once(self):
        self._native_tool_step_chain(landed=True, parallel=True)

    def test_missing_step_and_unlanded_planner_dedupes_by_content(self):
        self._native_tool_step_chain(landed=False, planner_landed=False)

    def test_tool_step_without_landed_planner_dedupes_later_planner_by_content(self):
        self._native_tool_step_chain(landed=False, planner_landed=False, tool_step=3, parallel=True)

    def test_same_question_and_answer_in_new_user_turn_reports_again(self):
        sid, path = self.desktop_question()
        events = self.capture_policy_events(self.archive_reply)
        full = self.answered_transcript(path)
        self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK, stepIdx=2,
                  toolResponse='A1: 方案 B', executionNum=1)
        first_epoch = self.board.sessions[sid].get('_desktop_question_epoch', 0)
        records = [json.loads(line) for line in full.read_text(encoding='utf-8').splitlines()]
        records.append({'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '新一轮再选一次', 'step_index': 3})
        full.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')
        turn = {'transcriptPath': str(full), 'executionNum': 2,
                'lastUserInput': '<USER_REQUEST>\n新一轮再选一次\n</USER_REQUEST>'}
        self.hook('PreInvocation', invocationNum=1, **turn)
        self.assertGreater(self.board.sessions[sid]['_desktop_question_epoch'], first_epoch)
        records.append({'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [fixtures.ASK], 'step_index': 4})
        full.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')
        self.hook('PreToolUse', toolCall=fixtures.ASK, stepIdx=5, **turn)
        records.append({'type': 'GENERIC', 'status': 'DONE', 'content': 'A1: 方案 B', 'step_index': 5})
        full.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')
        self.hook('PostToolUse', toolCall=fixtures.ASK, stepIdx=5, toolResponse='A1: 方案 B', **turn)
        self.hook('PreInvocation', invocationNum=2, **turn)
        self.assertEqual([receipt['question_reply']['question_id'] for receipt in self.native_receipts(events)],
                         ['desktop-native-1', 'desktop-native-4'])

    def test_live_answer_without_transcript_step_dedupes_later_native_scan(self):
        sid, path = self.desktop_question()
        ticket = self.open_live_question(sid, path)
        events = self.capture_policy_events(self.archive_reply)
        self.transcript(self.native, [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '实现新特性'},
        ])
        self.assertEqual(self.answer(sid, ticket)[0], 200)
        self.assertIsNone(self.board.sessions[sid].get('answered_desktop_question_step'))
        full = self.answered_transcript(path)
        self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK, stepIdx=2,
                  toolResponse='A1: 方案 B')
        self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2)
        self.assertEqual([receipt['question_reply']['delivery_channel'] for receipt in self.native_receipts(events)],
                         ['live_ticket'])

    def test_unrelated_pending_transcript_keeps_current_tool_step(self):
        sid, path = self.desktop_question()
        other = {'name': 'ask_question', 'args': {'questions': [{'question': '其他问题', 'options': ['好']}]}}
        self.transcript(self.native, [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '实现新特性'},
            {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [other]},
        ])
        self.hook('PreToolUse', transcriptPath=str(path), toolCall=fixtures.ASK, stepIdx=7)
        tracker = hook_protocol.desktop_question_tracker(self.board)
        self.assertEqual(tracker.get_pending(('antigravity', sid))['step_index'], 7)
        events = self.capture_policy_events(self.archive_reply)
        self.hook('PostToolUse', transcriptPath=str(path), toolCall=fixtures.ASK, stepIdx=7,
                  toolResponse='A1: 方案 B')
        self.assertEqual(self.native_receipts(events)[0]['question_reply']['question_id'], 'desktop-native-7')

    def test_missing_posttool_recovers_at_continuation_after_restart(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                sid, path = self.desktop_question()
                full = self.answered_transcript(path)
                events = self.capture_policy_events(self.archive_reply)
                if restart:
                    self.board.sessions.clear()
                    self.board.__dict__.pop('_hook_desktop_questions', None)
                response = self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2)
                self.assertIn('已绑定的档案背景', self.injected_text(response))
                self.assertEqual(len(self.native_receipts(events)), 1)
                self.assertEqual(self.native_receipts(events)[0]['native_session_id'], self.native)
                self.board.__dict__.pop('_hook_desktop_questions', None)
                self.board.sessions.clear()

    def test_empty_posttool_response_recovers_parallel_transcript(self):
        sid, path = self.desktop_question()
        events = self.capture_policy_events(self.archive_reply)
        full = self.answered_transcript(path, parallel=True)
        self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK, stepIdx=3)
        self.assertEqual(len(self.native_receipts(events)), 1)
        self.assertEqual(self.board.sessions[sid]['answered_desktop_question_step'], 1)
        response = self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2)
        self.assertIn('已绑定的档案背景', self.injected_text(response))
        self.assertEqual(len(self.native_receipts(events)), 1)

    def test_blocked_pretool_recovers_without_pending_and_rechecks_once(self):
        sid, path = self.desktop_question()
        full = self.answered_transcript(path)
        hook_protocol.desktop_question_tracker(self.board).clear_pending(('antigravity', sid))
        answered = threading.Event()

        def respond(payload):
            if payload['hook_event_name'] == 'QuestionAnswered':
                answered.set()
                return self.archive_reply(payload)
            if payload['hook_event_name'] == 'PreToolUse' and not answered.is_set():
                return {'ok': True, 'output': {'decision': 'block', 'reason': '等待档案选择'}}

        events = self.capture_policy_events(respond)
        tool = {'name': 'read_file', 'args': {'path': 'README.md'}}
        with patch.object(handler.antigravity_sessions, 'latest_answered_desktop_question',
                          wraps=handler.antigravity_sessions.latest_answered_desktop_question) as scan:
            output = self.hook('PreToolUse', transcriptPath=str(full), toolCall=tool)['output']
        self.assertFalse(hook_bridge._blocked(output, 'PreToolUse'))
        scan.assert_called_once()
        self.assertEqual(len([p for p in events if p['hook_event_name'] == 'PreToolUse']), 2)
        self.assertEqual(len(self.native_receipts(events)), 1)
        self.assertIn('已绑定的档案背景', self.injected_text(
            self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2)))

    def test_pending_pretool_recovers_before_block_and_fastpath_never_scans(self):
        sid, path = self.desktop_question()
        full = self.answered_transcript(path)
        events = self.capture_policy_events(self.archive_reply)
        tool = {'name': 'read_file', 'args': {}}
        self.hook('PreToolUse', transcriptPath=str(full), toolCall=tool)
        self.assertEqual(len(self.native_receipts(events)), 1)
        with patch.object(handler.antigravity_sessions, 'latest_answered_desktop_question',
                          side_effect=AssertionError('normal tools must not scan')) as scan, \
                patch.object(handler.antigravity_sessions, 'pending_desktop_question',
                             side_effect=AssertionError('normal tools must not scan')) as pending_scan:
            self.hook('PreToolUse', transcriptPath=str(full), toolCall=tool)
        scan.assert_not_called()
        pending_scan.assert_not_called()

    def test_live_ticket_native_callbacks_do_not_duplicate_and_context_is_injected(self):
        sid, path = self.desktop_question()
        ticket = self.open_live_question(sid, path)
        events = self.capture_policy_events(self.archive_reply)
        self.assertEqual(self.answer(sid, ticket)[0], 200)
        full = self.answered_transcript(path)
        self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK, stepIdx=1,
                  toolResponse='A1: 方案 B')
        response = self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2)
        self.assertEqual([p['question_reply']['delivery_channel'] for p in self.native_receipts(events)], ['live_ticket'])
        self.assertIn('已绑定的档案背景', self.injected_text(response))

    def test_stop_and_new_user_turn_discard_stashed_context(self):
        for ending in ('stop', 'new_user'):
            with self.subTest(ending=ending):
                self.board.__dict__.pop('_hook_desktop_questions', None)
                self.board.sessions.clear()
                old_full = self.gemini / 'antigravity' / 'brain' / self.native / '.system_generated/logs/transcript_full.jsonl'
                old_full.unlink(missing_ok=True)
                sid, path = self.desktop_question()
                events = self.capture_policy_events(self.archive_reply)
                full = self.answered_transcript(path)
                self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK, stepIdx=1,
                          toolResponse='A1: 方案 B')
                if ending == 'stop':
                    self.hook('Stop', transcriptPath=str(full), fullyIdle=True)
                response = self.hook('PreInvocation', transcriptPath=str(full), invocationNum=1,
                                     lastUserInput='<USER_REQUEST>\n新需求\n</USER_REQUEST>')
                self.assertNotIn('已绑定的档案背景', self.injected_text(response))
                self.assertIsNone(hook_protocol.desktop_question_tracker(self.board).get_pending(('antigravity', sid)))
                self.assertEqual(len(self.native_receipts(events)), 1)
                self.board.sessions.clear()
                self.board.__dict__.pop('_hook_desktop_questions', None)

    def test_transcript_pairing_cache_and_user_boundary(self):
        path = self.transcript(self.native, [])
        full = self.answered_transcript(path, parallel=True)
        with patch.object(handler.antigravity_sessions, '_read_tail_records',
                          wraps=handler.antigravity_sessions._read_tail_records) as read:
            answer = handler.antigravity_sessions.latest_answered_desktop_question(path)
            self.assertEqual((answer['step_index'], answer['planner_step_index'], answer['answers']),
                             (3, 1, {'q0': '方案 B'}))
            answer['answers']['q0'] = 'mutated'
            self.assertEqual(handler.antigravity_sessions.latest_answered_desktop_question(path)['answers']['q0'], '方案 B')
            read.assert_called_once()
        self.answered_transcript(path, new_turn=True)
        self.assertIsNone(handler.antigravity_sessions.latest_answered_desktop_question(full))

    def test_native_delivery_failure_is_retryable(self):
        sid, path = self.desktop_question()
        full = self.answered_transcript(path)
        with patch.object(hook_bridge, 'notify_question_answered',
                          return_value={'_question_answered_delivery_failed': True}):
            self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK, stepIdx=1,
                      toolResponse='A1: 方案 B')
        tracker = hook_protocol.desktop_question_tracker(self.board)
        self.assertIsNotNone(tracker.get_pending(('antigravity', sid)))
        events = self.capture_policy_events(self.archive_reply)
        self.assertIn('已绑定的档案背景', self.injected_text(
            self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2)))
        self.assertEqual(len(self.native_receipts(events)), 1)

    def test_native_context_expires_and_host_turn_change_does_not_leak(self):
        sid, path = self.desktop_question()
        tracker = hook_protocol.desktop_question_tracker(self.board)
        key = ('antigravity', sid)
        tracker.stash_context(key, '过期档案', ttl=-1)
        self.assertNotIn('过期档案', self.injected_text(self.hook('PreInvocation', transcriptPath=str(path))))
        self.hook('PreInvocation', transcriptPath=str(path), executionNum=1)
        tracker.stash_context(key, '前轮档案', turn_id=('execution_num', 1))
        tracker.remember_pending(key, fixtures.QUESTIONS, turn_id=('execution_num', 1))
        response = self.hook('PreInvocation', transcriptPath=str(path), executionNum=2)
        self.assertNotIn('前轮档案', self.injected_text(response))
        self.assertIsNone(tracker.get_pending(key))

    def test_isolated_native_events_never_report_or_consume_root_context(self):
        sid, path = self.desktop_question()
        tracker = hook_protocol.desktop_question_tracker(self.board)
        tracker.stash_context(('antigravity', sid), '根会话档案')
        instance = object.__new__(handler.AntigravityHandlers)
        instance.server = self.board
        for flag in ('subagent', 'isolated_background', 'ephemeral', 'is_child_continuation', 'cli_runner'):
            event = {'hook_event_name': 'PostToolUse', 'tool_name': 'ask_question',
                     'tool_input': fixtures.ASK['args'], 'tool_response': 'A1: 方案 B', flag: True}
            with patch.object(hook_bridge, 'notify_question_answered') as notify:
                instance._prepare_desktop_question_receipt(event, sid)
            notify.assert_not_called()
        self.assertEqual(tracker.consume_context(('antigravity', sid)), '根会话档案')

    def test_interrupt_clears_pending_and_context(self):
        sid, path = self.desktop_question()
        tracker = hook_protocol.desktop_question_tracker(self.board)
        key = ('antigravity', sid)
        tracker.stash_context(key, '中断前档案')
        instance = object.__new__(handler.AntigravityHandlers)
        instance.server = self.board
        instance._prepare_desktop_question_receipt({'hook_event_name': 'Interrupt'}, sid)
        self.assertIsNone(tracker.get_pending(key))
        self.assertIsNone(tracker.consume_context(key))

    def test_preinvocation_merges_identical_policy_context_only_once(self):
        sid, path = self.desktop_question()
        full = self.answered_transcript(path)

        def respond(payload):
            if payload['hook_event_name'] in {'QuestionAnswered', 'PreInvocation'}:
                return {'ok': True, 'output': {'additionalContext': '同一份档案背景'}}

        self.capture_policy_events(respond)
        self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK, stepIdx=1,
                  toolResponse='A1: 方案 B')
        response = self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2)
        self.assertEqual(self.injected_text(response).count('同一份档案背景'), 1)

    def test_transcript_rejects_failed_board_answers_and_wrong_planner(self):
        path = self.transcript(self.native, [])
        for result in (
            {'type': 'GENERIC', 'status': 'ERROR', 'content': 'A1: 方案 B'},
            {'type': 'GENERIC', 'status': 'DONE', 'error': '失败', 'content': 'A1: 方案 B'},
            {'type': 'GENERIC', 'status': 'DONE', 'content': '用户在会话看板已回答\nA1: 方案 B'},
            {'type': 'GENERIC', 'status': 'DONE', 'content': 'ERROR: failed\nA1: 方案 B'},
        ):
            self.transcript(self.native, [
                {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '本轮'},
                {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [fixtures.ASK]}, result,
            ])
            self.assertIsNone(handler.antigravity_sessions.latest_answered_desktop_question(path))
        self.transcript(self.native, [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '本轮'},
            {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [fixtures.ASK]},
            {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [{'name': 'read_file', 'args': {}}]},
            {'type': 'GENERIC', 'status': 'DONE', 'content': 'A1: 方案 B'},
        ])
        self.assertIsNone(handler.antigravity_sessions.latest_answered_desktop_question(path))

    def test_concurrent_posttool_callbacks_emit_only_once(self):
        sid, path = self.desktop_question()
        full = self.answered_transcript(path)
        entered, release = threading.Event(), threading.Event()

        def respond(payload):
            if payload['hook_event_name'] == 'QuestionAnswered':
                entered.set()
                if not release.wait(3):
                    raise RuntimeError('test did not release native receipt')
                return self.archive_reply(payload)

        events = self.capture_policy_events(respond)
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.hook, 'PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK,
                                    stepIdx=1, toolResponse='A1: 方案 B')
            try:
                self.assertTrue(entered.wait(2))
                second = executor.submit(self.hook, 'PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK,
                                         stepIdx=1, toolResponse='A1: 方案 B')
                second.result(timeout=2)
            finally:
                release.set()
            first.result(timeout=2)
        self.assertEqual(len(self.native_receipts(events)), 1)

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
        task = self.board.sessions[sid]
        content_fp = hook_protocol.question_reply_content_fingerprint(
            fixtures.QUESTIONS, {'q0': '方案 B'},
            turn_id=(task.get('_desktop_question_turn'), task.get('_desktop_question_epoch', 0)),
        )
        self.assertTrue(hook_protocol.desktop_question_tracker(self.board).is_reported(
            ('antigravity', sid), ('content', content_fp),
        ))
        job = sidecar.poll(wait_seconds=0)
        self.hook('PreInvocation', transcriptPath=str(path), lastUserInput=job['prompt'], invocationNum=1, executionNum=2)
        payload = next(p for p in reversed(events) if p['hook_event_name'] == 'PreInvocation')
        self.assertEqual(payload['user_input']['resolution'], 'registry_request_id')
        self.assertEqual(payload['user_input']['kind'], 'question_answer')
        self.assertEqual(payload['user_input']['source'], 'board_desktop')
        self.assertTrue(payload['user_input']['text'].endswith('采用哪种方案？：方案 B'))
        self.assertEqual(payload['question_reply'], events[0]['question_reply'])
        full = self.answered_transcript(path)
        self.hook('PostToolUse', transcriptPath=str(full), toolCall=fixtures.ASK, stepIdx=1,
                  toolResponse='A1: 方案 B')
        self.hook('PreInvocation', transcriptPath=str(full), invocationNum=2, executionNum=2)
        self.assertEqual([p['question_reply']['delivery_channel'] for p in self.native_receipts(events)],
                         ['desktop_takeover'])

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
            ), {'_question_answered_delivery_failed': True})
            self.assertIn('QuestionAnswered notification failed', stderr.getvalue())
