"""Desktop native Codex receipts, identity and bounded rollout recovery."""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import board_hook_dispatch
from tatai import paths
from tatai.core import archive_bridge, goal_ledger, hook_bridge, hook_protocol
from tatai.web.handlers.codex import CodexHandlers

SID = '53eac0f8-7e7a-4d3f-9c5d-7a4feeea35a3'
TURN = 'native-turn-1'
QUESTION = {'id': 'q0', 'question': '采用哪种方案？', 'options': ['方案 A', '方案 B']}


class CodexDesktopQuestionReceiptTests(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        self.data = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(paths, 'DATA_DIR', self.data))
        stack.enter_context(patch.dict('os.environ', {'LARKAI_HOOK_BRIDGE_DISABLED': '0',
                                                    'LARKAI_BRIDGE_DISABLED': '0'}))
        self.path = self.data / 'rollout.jsonl'
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={}, excluded_sessions=set())
        stack.enter_context(patch('cli_continuations.root_for_child', return_value=None))
        stack.enter_context(patch('tatai.web.handlers.codex.validate_hook_runner_claims'))
        stack.enter_context(patch('tatai.web.handlers.codex.check_worktree_deploy_guard', return_value=None))
        stack.enter_context(patch('tatai.web.handlers.codex.observe_main_deploy_hook'))

    def event(self, name='PreToolUse', **fields):
        return dict(provider='codex', session_id=SID, hook_event_name=name, turn_id=TURN,
                    transcript_path=str(self.path), cwd='/example/project', **fields)

    def write(self, records):
        self.path.write_text('\n'.join(json.dumps(record, ensure_ascii=False) for record in records) + '\n')
        return str(self.path)

    def verified(self, **payload):
        return {'type': 'retained_context', 'payload': dict(type='verified_answer', turn_id=TURN,
                call_id='call-1', questions=[QUESTION], answers={'q0': '方案 A'}, **payload)}

    def user(self):
        return {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': []}}

    def handler(self, event):
        handler = CodexHandlers()
        handler.server = self.board
        handler.read_plugin_json = Mock(return_value=event)
        handler.send_json = Mock()
        handler.send_error = Mock()
        return handler

    def capture(self, respond=None):
        extension = archive_bridge.HookExtension('receipt', 'Receipt', 'http://127.0.0.1:1', None,
                                                 frozenset({'hook_policy'}), protocol_version=2)
        self.stack.enter_context(patch.object(archive_bridge, 'hook_extensions', return_value=[extension]))
        requests = []

        def request(_extension, payload):
            requests.append(payload)
            return respond(payload) if respond else {'ok': True, 'output': {}}

        self.stack.enter_context(patch.object(hook_bridge, '_request_extension', side_effect=request))
        return requests

    def test_rollout_turn_boundary_latest_and_clean_question(self):
        first = self.verified()
        second = self.verified()
        second['payload'].update(call_id='call-2', questions=[dict(QUESTION, question='采用哪种方案？\n<answer>： 方案 B')],
                                 answers={'q0': '方案 B'})
        self.write([self.user(), first, second])
        answer = hook_protocol.extract_codex_verified_answer_from_transcript(self.path, turn_id=TURN)
        self.assertEqual((answer['question_id'], answer['answers'], answer['questions'][0]['question']),
                         ('call-2', {'q0': '方案 B'}, QUESTION['question']))
        self.assertEqual(hook_protocol.canonical_question_key(answer['questions']),
                         hook_protocol.canonical_question_key([QUESTION]))
        self.assertIsNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.path, turn_id='other'))
        self.write([self.user(), first, self.user()])
        self.assertIsNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.path))
        self.write([first])
        self.assertIsNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.path))
        self.assertIsNotNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.path, turn_id=TURN))

    def test_rollout_turn_context_empty_malformed_and_bounded_tail(self):
        answer = self.verified()
        answer['payload'].pop('turn_id')
        self.write([self.user(), {'type': 'turn_context', 'payload': {'turn_id': TURN}}, answer])
        self.assertEqual(hook_protocol.extract_codex_verified_answer_from_transcript(self.path, turn_id=TURN)['turn_id'], TURN)
        self.path.write_text('malformed\n' + json.dumps(answer) + '\n')
        self.assertIsNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.path, turn_id=TURN))
        self.assertIsNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.data / 'missing'))
        answer = self.verified()
        answer['payload']['answers'] = {}
        self.write([self.user(), answer])
        self.assertIsNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.path, turn_id=TURN))
        answer = self.verified()
        self.write([{'noise': 'x' * 2000}, self.user(), answer])
        self.assertIsNotNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.path, tail_bytes=1000))
        self.assertIsNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.path, tail_bytes=10))

    def test_native_async_reply_v2_and_no_goal_ledger_write(self):
        prompt = '<send_user_message_question_reply>' + json.dumps([
            {'questionItemId': 'async-1', 'question': QUESTION['question'], 'answer': '方案 A'},
        ]) + '</send_user_message_question_reply>'
        event = self.event('UserPromptSubmit', prompt=prompt)
        requests = self.capture()
        with patch.object(goal_ledger, 'record_user_message') as write:
            self.assertIsNone(board_hook_dispatch.append_goal_ledger_context(self.board, event, SID, None))
            write.assert_not_called()
        hook_bridge.request_policy(self.board, event)
        payload, = requests
        self.assertEqual(payload['user_input']['kind'], 'question_answer')
        self.assertEqual(payload['user_input']['source'], 'desktop_native')
        self.assertEqual(payload['turn']['phase'], 'question_answer')
        self.assertEqual(payload['question_reply']['delivery_channel'], 'desktop_native')
        self.assertEqual(payload['question_reply']['question_id'], 'async-1')

    def test_explicit_question_reply_and_registered_intent_are_preserved(self):
        prompt = '<send_user_message_question_reply>' + json.dumps([
            {'question': 'Q', 'answer': 'A'},
        ]) + '</send_user_message_question_reply>'
        explicit = hook_protocol.build_question_reply('board-group', [QUESTION], {'q0': '方案 A'}, 'live_ticket')
        event = self.event('UserPromptSubmit', prompt=prompt, question_reply=explicit)
        payload = hook_bridge._payload(self.board, event, 'codex', SID)
        self.assertEqual(payload['question_reply'], explicit)
        hook_protocol.register_dispatch_intent(self.board, session_id=SID, request_id='board-request',
            provider='codex', raw_text='board reply', input_kind='question_answer', question_reply=explicit)
        event.pop('question_reply')
        event['request_id'] = 'board-request'
        payload = hook_bridge._payload(self.board, event, 'codex', SID)
        self.assertEqual(payload['question_reply'], explicit)
        self.assertEqual(payload['user_input']['source'], 'board')

    def test_notify_explicit_identity_survives_cold_start_and_false_overrides(self):
        self.board.sessions[SID] = {'native_session_id': 'stale', 'cwd': '/stale',
            'transcript_path': '/stale.jsonl', 'is_child_continuation': True, 'cli_runner': True}
        requests = self.capture()
        for session in (SID, 'cold-session'):
            hook_bridge.notify_question_answered(self.board, session, {'id': 'native-group', 'questions': [QUESTION]},
                {'q0': '方案 A'}, provider='codex', delivery_channel='desktop_native', source='desktop_native',
                native_session_id='live-native', cwd='/live', transcript_path=str(self.path),
                is_child_continuation=False, cli_runner=False)
        for payload in requests:
            self.assertEqual((payload['native_session_id'], payload['cwd'], payload['transcript_path']),
                             ('live-native', '/live', str(self.path)))
            self.assertFalse(payload['is_child_continuation'])
        self.assertEqual(len(requests), 2)

    def test_blocked_pre_tool_and_stop_notify_then_reevaluate_once(self):
        self.write([self.user(), self.verified()])
        for name in ('PreToolUse', 'Stop'):
            with self.subTest(name=name):
                self.board._hook_desktop_questions = hook_protocol.DesktopQuestionTracker()
                handler = self.handler(self.event(name))
                with patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                        patch.object(hook_bridge, 'request_policy', side_effect=[{'block': '先选档案'}, {'context': '允许执行'}]) as policy, \
                        patch.object(hook_bridge, 'notify_question_answered', return_value={'context': '档案背景'}) as notify:
                    handler.handle_board_hook()
                self.assertEqual(policy.call_count, 2)
                notify.assert_called_once()
                args, kwargs = notify.call_args
                self.assertEqual(args[1], SID)
                self.assertEqual(args[2]['id'], 'call-1')
                self.assertEqual(kwargs['delivery_channel'], 'desktop_native')
                self.assertEqual(kwargs['native_session_id'], SID)
                self.assertEqual(kwargs['transcript_path'], str(self.path))
                response = handler.send_json.call_args.args
                self.assertEqual(response[0], 200)
                self.assertIn('档案背景', response[1]['output']['hookSpecificOutput']['additionalContext'])
                self.assertTrue(hook_protocol.desktop_question_tracker(self.board).is_reported(('codex', SID), (TURN, 'call-1')))

    def test_no_block_and_ineligible_sessions_never_read_transcript(self):
        variants = [{}, {'subagent': True}, {'ephemeral': True}, {'isolated_background': True},
                    {'cli_runner': True}, {'is_child_continuation': True}, {'agent_id': 'child'},
                    {'thread_source': 'subagent'}, {'source': {'subagent': {}}}, {'temporary': True}]
        for fields in variants:
            event = self.event(**fields)
            handler = self.handler(event)
            with patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                    patch.object(hook_bridge, 'request_policy', return_value={} if not fields else {'block': 'deny'}), \
                    patch.object(hook_protocol, 'extract_codex_verified_answer_from_transcript') as read:
                handler.handle_board_hook()
                read.assert_not_called()
        for name in ('PreToolUse', 'Stop'):
            with patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                    patch.object(hook_bridge, 'request_policy', return_value={}), \
                    patch.object(hook_protocol, 'extract_codex_verified_answer_from_transcript') as read:
                self.handler(self.event(name)).handle_board_hook()
                read.assert_not_called()

    def test_fallback_task_transcript_and_existing_receipt_dedupe(self):
        self.write([self.user(), self.verified()])
        self.board.sessions[SID] = {'path': str(self.path)}
        event = self.event()
        event.pop('transcript_path')
        tracker = hook_protocol.desktop_question_tracker(self.board)
        with patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                patch.object(hook_bridge, 'request_policy', return_value={'block': 'deny'}) as policy, \
                patch.object(hook_bridge, 'notify_question_answered', return_value={}) as notify:
            self.handler(event).handle_board_hook()
            self.handler(self.event('Stop')).handle_board_hook()
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(policy.call_count, 3)
        self.assertTrue(tracker.is_reported(('codex', SID), (TURN, 'call-1')))

    def test_board_sync_answer_is_not_reemitted_as_native(self):
        self.write([self.user(), self.verified()])
        self.capture()
        hook_bridge.notify_question_answered(self.board, SID, {'id': 'call-1', 'turn_id': TURN, 'questions': [QUESTION]},
                                            {'q0': '方案 A'}, provider='codex', delivery_channel='app_server_sync')
        with patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                patch.object(hook_bridge, 'request_policy', return_value={'stop_reason': 'deny'}), \
                patch.object(hook_bridge, 'notify_question_answered') as notify:
            self.handler(self.event('Stop')).handle_board_hook()
            notify.assert_not_called()

    def test_delivery_failure_is_not_marked_and_retries(self):
        self.write([self.user(), self.verified()])
        event = self.event()
        with patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                patch.object(hook_bridge, 'request_policy', return_value={'block': 'deny'}) as policy, \
                patch.object(hook_bridge, 'notify_question_answered', side_effect=[
                    {'_question_answered_delivery_failed': True}, {},
                ]) as notify:
            self.handler(event).handle_board_hook()
            self.assertFalse(hook_protocol.desktop_question_tracker(self.board).is_reported(('codex', SID), (TURN, 'call-1')))
            self.handler(event).handle_board_hook()
        self.assertEqual(notify.call_count, 2)
        self.assertEqual(policy.call_count, 3)

    def test_board_request_id_and_rollout_call_id_share_content_dedupe(self):
        self.capture()
        for channel in ('codex_app_native', 'app_server_sync'):
            for name in ('PreToolUse', 'Stop'):
                with self.subTest(channel=channel, hook=name):
                    self.board._hook_desktop_questions = hook_protocol.DesktopQuestionTracker()
                    record = self.verified()
                    record['payload'].update(call_id='exec-1',
                        questions=[{'id': 'rollout', 'question': QUESTION['question']}],
                        answers={'rollout': '方案 A'})
                    self.write([self.user(), record])
                    hook_bridge.notify_question_answered(self.board, SID,
                        {'id': '42', 'turn_id': TURN, 'questions': [QUESTION]},
                        {'q0': '(Recommended) 方案 A'}, provider='codex', delivery_channel=channel)
                    with patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                            patch.object(hook_bridge, 'request_policy', return_value={'block': 'deny'}) as policy, \
                            patch.object(hook_bridge, 'notify_question_answered') as notify:
                        self.handler(self.event(name)).handle_board_hook()
                    notify.assert_not_called()
                    self.assertEqual(policy.call_count, 1)

    def test_failed_board_delivery_does_not_mark_content_alias(self):
        self.capture(lambda _: None)
        group = {'id': '42', 'turn_id': TURN, 'questions': [QUESTION]}
        fingerprint = hook_protocol.question_reply_content_fingerprint([QUESTION], {'q0': '方案 A'}, turn_id=TURN)
        for channel in ('codex_app_native', 'app_server_sync'):
            result = hook_bridge.notify_question_answered(self.board, SID, group, {'q0': '方案 A'},
                provider='codex', delivery_channel=channel)
            self.assertTrue(result['_question_answered_delivery_failed'])
            tracker = hook_protocol.desktop_question_tracker(self.board)
            self.assertFalse(tracker.is_reported(('codex', SID), (TURN, '42')))
            self.assertFalse(tracker.is_reported(('codex', SID), ('content', fingerprint)))

    def test_notify_transport_failure_does_not_poison_dedupe(self):
        requests = self.capture(lambda _: None)
        group = {'id': 'call-1', 'turn_id': TURN, 'questions': [QUESTION]}
        for _ in range(2):
            result = hook_bridge.notify_question_answered(self.board, SID, group, {'q0': '方案 A'},
                provider='codex', delivery_channel='desktop_native', source='desktop_native')
            self.assertTrue(result['_question_answered_delivery_failed'])
            self.assertFalse(hook_protocol.desktop_question_tracker(self.board).is_reported(('codex', SID), (TURN, 'call-1')))
        self.assertEqual(len(requests), 2)

    def test_concurrent_native_hooks_emit_only_once(self):
        self.write([self.user(), self.verified()])
        entered, release = threading.Event(), threading.Event()

        def notify(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return {}

        with patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                patch.object(hook_bridge, 'request_policy', return_value={'block': 'deny'}), \
                patch.object(hook_bridge, 'notify_question_answered', side_effect=notify) as sender, \
                ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.handler(self.event()).handle_board_hook)
            self.assertTrue(entered.wait(3))
            second = pool.submit(self.handler(self.event('Stop')).handle_board_hook)
            try:
                second.result(timeout=3)
            finally:
                release.set()
            first.result(timeout=3)
        self.assertEqual(sender.call_count, 1)

    def test_changed_sources_parse_on_python39(self):
        root = Path(__file__).resolve().parents[1]
        for name in ('tatai/core/hook_protocol.py', 'tatai/core/hook_bridge.py', 'tatai/web/handlers/codex.py'):
            ast.parse((root / name).read_text(), feature_version=(3, 9))

    def test_rollout_embedded_answers_and_selected_description(self):
        record = {'type': 'retained_context', 'payload': {'type': 'verified_answer', 'turn_id': TURN,
            'questions': [{'question': '选择档案？\n档案 2：本目录已有档案', 'answer': '档案 2'},
                          {'question': '说明？', 'answer': '自定义'}]}}
        self.write([self.user(), record])
        receipt = hook_protocol.extract_codex_verified_answer_from_transcript(self.path)
        self.assertEqual(receipt['questions'][0]['question'], '选择档案？')
        self.assertEqual(receipt['answers'], {'q0': '档案 2', 'q1': '自定义'})
        self.assertEqual(receipt['question_id'], hook_protocol.extract_codex_verified_answer_from_transcript(self.path)['question_id'])
        self.write([self.user(), record, {'type': 'turn_context', 'payload': {'turn_id': 'next-turn'}}])
        self.assertIsNone(hook_protocol.extract_codex_verified_answer_from_transcript(self.path))

    def test_child_mapping_and_trae_never_scan_or_notify(self):
        for provider, child in (('codex', 'root'), ('trae', None)):
            event = self.event()
            event['provider'] = provider
            with patch('cli_continuations.root_for_child', return_value=child), \
                    patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                    patch.object(hook_bridge, 'request_policy', return_value={'block': 'deny'}), \
                    patch.object(hook_protocol, 'extract_codex_verified_answer_from_transcript') as read, \
                    patch.object(hook_bridge, 'notify_question_answered') as notify:
                self.handler(event).handle_board_hook()
                read.assert_not_called()
                notify.assert_not_called()

    def test_notify_defaults_keep_task_metadata_and_native_failure_retries(self):
        self.board.sessions[SID] = {'native_session_id': 'task-native', 'cwd': '/task', 'path': '/task.jsonl',
                                    'is_child_continuation': True}
        with patch.object(archive_bridge, 'hook_extensions', return_value=[SimpleNamespace(supports_question_answered=lambda: True)]), \
                patch.object(hook_bridge, 'request_policy', return_value={}) as request:
            hook_bridge.notify_question_answered(self.board, SID, {'id': 'q', 'questions': [QUESTION]},
                {'q0': '方案 A'}, provider='claude', delivery_channel='desktop_native', source='desktop_native')
        event = request.call_args.args[1]
        self.assertEqual((event['native_session_id'], event['cwd'], event['transcript_path']),
                         ('task-native', '/task', '/task.jsonl'))
        self.assertTrue(event['is_child_continuation'])
        with patch.object(archive_bridge, 'hook_extensions', return_value=[SimpleNamespace(supports_question_answered=lambda: True)]), \
                patch.object(hook_bridge, 'request_policy', side_effect=RuntimeError('failed')):
            result = hook_bridge.notify_question_answered(self.board, SID, {'id': 'retry', 'questions': [QUESTION]},
                {'q0': '方案 A'}, provider='claude', delivery_channel='desktop_native', source='desktop_native')
        self.assertTrue(result['_question_answered_delivery_failed'])
        self.assertFalse(hook_protocol.desktop_question_tracker(self.board).is_reported(('claude', SID), (None, 'retry')))

    def test_native_receipt_cannot_override_local_board_denial(self):
        self.write([self.user(), self.verified()])
        local = {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                       'permissionDecisionReason': 'board confirmation'}}
        with patch.object(board_hook_dispatch, 'dispatch', return_value=local), \
                patch.object(hook_bridge, 'request_policy', side_effect=[{'block': '档案'}, {}]), \
                patch.object(hook_bridge, 'notify_question_answered', return_value={}):
            handler = self.handler(self.event())
            handler.handle_board_hook()
        self.assertEqual(handler.send_json.call_args.args[1]['output']['hookSpecificOutput']['permissionDecision'], 'deny')

    def test_no_current_verified_answer_keeps_denial(self):
        self.write([self.user(), {'type': 'retained_context', 'payload': {'type': 'unverified_answer'}}])
        for name in ('PreToolUse', 'Stop'):
            with patch.object(board_hook_dispatch, 'dispatch', return_value=None), \
                    patch.object(hook_bridge, 'request_policy', return_value={'block': 'deny'}) as policy, \
                    patch.object(hook_bridge, 'notify_question_answered') as notify:
                handler = self.handler(self.event(name))
                handler.handle_board_hook()
                self.assertEqual(policy.call_count, 1)
                notify.assert_not_called()
                self.assertEqual(handler.send_json.call_args.args[0], 200)
