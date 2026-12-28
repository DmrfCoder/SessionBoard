"""Protocol v2 identity, lifecycle and extension delivery regressions."""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_hook_dispatch
import app_server_bridge
import claude_hook_dispatch
from antigravity_followups import delivery_text
from tatai import paths
from tatai.core import archive_bridge, hook_bridge, hook_protocol as protocol, worktree_guard
from tatai.storage.stores import WorktreeStore, update_session_prefs
from tests.test_team_archive_policy import _MockLarkAIServer, _write_extension


SID = '53eac0f8-7e7a-4d3f-9c5d-7a4feeea35a3'
REQUEST_ID = 'req_original_input'
QUESTION = {'id': 'q0', 'question': '采用哪种方案？', 'options': ['方案 A', '方案 B']}
GROUP = {'id': 'group-1', 'kind': 'blocking', 'turn_id': 'host-turn', 'questions': [QUESTION]}
TEAM = (
    '<tower-team-context>\n<tower-archive-policy>{"user_input":true}</tower-archive-policy>\n'
    '角色上下文\n</tower-team-context>\n\n'
)


class HookProtocolTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.data = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(paths, 'DATA_DIR', self.data))
        stack.enter_context(patch.dict('os.environ', {
            'LARKAI_HOOK_BRIDGE_DISABLED': '0',
            'LARKAI_BRIDGE_DISABLED': '0',
            'TOWER_HOOK_EXTENSIONS_DIR': str(self.data / 'extensions'),
        }))
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={SID: {'cwd': '/example/project'}}, followups={})

    def event(self, name, **fields):
        return dict(provider='antigravity', session_id=SID, hook_event_name=name, **fields)

    def payload(self, name, **fields):
        event = self.event(name, **fields)
        return hook_bridge._payload(self.board, event, event['provider'], SID)

    def register_extension(self, name, server, **manifest):
        token = self.data / f'{name}.token'
        token.write_text(server.expected_token, encoding='utf-8')
        return _write_extension(self.data / 'extensions', name, server.url, token, **manifest)

    def server(self, handler=None):
        server = _MockLarkAIServer(handler_fn=handler or (lambda *_: (200, {'ok': True, 'output': {}})))
        self.addCleanup(server.close)
        return server

    def test_registered_intent_uses_exact_request_id_and_preserves_short_input(self):
        context = worktree_guard.build_worktree_prompt_context('/example/checkout', '/example/main')
        status = worktree_guard.build_worktree_status_block(['等待合回'])
        prompt = delivery_text('\n\n'.join((context, worktree_guard.WORKTREE_DEPLOY_CONSTRAINT, status, TEAM + '1')), REQUEST_ID)
        protocol.register_dispatch_intent(
            self.board, session_id=SID, provider='antigravity', request_id=REQUEST_ID, raw_text='1',
            # Host-specific wrapping can change after registration.
            delivered_prompt='transport draft', has_images=True, quote_present=True,
        )
        payload = self.payload('PreInvocation', prompt=prompt)
        self.assertEqual(protocol.extract_leading_request_id(prompt), REQUEST_ID)
        self.assertEqual(payload['user_input'], {
            'text': '1', 'kind': 'human', 'source': 'board', 'request_id': REQUEST_ID, 'is_human': True,
            'has_images': True, 'quote_present': True, 'resolution': 'registry_request_id',
            'provenance_verified': True,
        })
        self.assertEqual(payload['workspace']['mode'], 'direct')
        self.assertTrue(payload['prompt'].endswith(TEAM + '1'))

    def test_fingerprint_is_scoped_and_identical_native_input_remains_native(self):
        delivered = '完成验证'
        protocol.register_dispatch_intent(
            self.board, session_id=SID, provider='codex', request_id=REQUEST_ID, raw_text='  原文\n',
            delivered_prompt=delivered, input_kind='scheduled', source='scheduled',
        )
        for origin, kind in (({'cli_runner': True}, 'scheduled'), ({}, 'human'), ({'source': 'desktop_native'}, 'human')):
            with self.subTest(origin=origin):
                event = dict(session_id=SID, provider='codex', **origin)
                user, record = protocol.resolve_user_input(self.board, event, host_root=SID, raw_prompt_text=delivered)
                self.assertEqual(user['kind'], kind)
                self.assertEqual(user['text'], '  原文\n' if record else delivered)
                self.assertEqual(user['resolution'], 'registry_fingerprint' if record else 'host_native')
        for event, root in (({'session_id': 'other', 'provider': 'codex'}, 'other'),
                            ({'session_id': SID, 'provider': 'claude'}, SID)):
            user, record = protocol.resolve_user_input(
                self.board, dict(event, cli_runner=True, request_id=REQUEST_ID), host_root=root, raw_prompt_text=delivered,
            )
            self.assertIsNone(record)
            self.assertEqual(user['text'], delivered)

    def test_unwrap_ignores_user_quoted_request_id_and_worktree_copy(self):
        protocol.register_dispatch_intent(self.board, request_id=REQUEST_ID, session_id=SID, raw_text='先前的消息')
        tag = f'<session-board-request>{REQUEST_ID}</session-board-request>'
        body = f'请解释规则如何使用。\n\n{tag}\n\n{worktree_guard.WORKTREE_DEPLOY_CONSTRAINT}'
        for prompt, expected in (
            (body, body),
            (TEAM + body, body),
            (TEAM + tag + '\n\n请解释这个标签。', tag + '\n\n请解释这个标签。'),
        ):
            with self.subTest(prompt=prompt):
                self.assertIsNone(protocol.extract_leading_request_id(prompt))
                user, record = protocol.resolve_user_input(self.board, {}, host_root=SID, raw_prompt_text=prompt)
                self.assertEqual(user['text'], expected)
                self.assertIsNone(user['request_id'])
                self.assertIsNone(record)

    def test_ambiguous_fingerprint_is_not_attributed_and_registry_expires_records(self):
        clock = Mock(return_value=100)
        registry = protocol.DispatchIntentRegistry(capacity=2, ttl=6)
        self.board._hook_dispatch_intents = registry
        event = {'session_id': SID, 'provider': 'codex', 'cli_runner': True}
        with patch.object(protocol, 'monotonic', clock):
            for request_id, text in (('request-first', '先前输入'), ('request-second', '另一输入')):
                protocol.register_dispatch_intent(self.board, session_id=SID, request_id=request_id,
                                                  raw_text=text, delivered_prompt='same')
            user, record = protocol.resolve_user_input(self.board, event, host_root=SID, raw_prompt_text='same')
            self.assertIsNone(record)
            self.assertEqual(user['text'], 'same')
            protocol.register_dispatch_intent(self.board, session_id=SID, request_id='request-new', raw_text='新输入')
            self.assertNotIn('request-first', registry.by_request_id)
            user, _ = protocol.resolve_user_input(self.board, event, host_root=SID, raw_prompt_text='same')
            self.assertEqual(user['text'], '另一输入')
            clock.return_value = 106
            user, record = protocol.resolve_user_input(self.board, event, host_root=SID, raw_prompt_text='same')
            self.assertIsNone(record)
            self.assertEqual(user['text'], 'same')

    def test_turn_state_spans_tool_steps_and_new_identical_desktop_messages(self):
        first = self.payload('PreInvocation', prompt='1', invocation_num=1, step_idx=0)
        second = self.payload('PreInvocation', prompt='1', invocation_num=2, step_idx=2)
        tool = self.payload('PreToolUse', tool_name='view_file', step_idx=3)
        post = self.payload('PostToolUse', tool_response={'ok': True}, step_idx=3)
        self.assertEqual(first['turn']['phase'], 'new_turn')
        self.assertTrue(first['turn']['is_new_user_turn'])
        self.assertEqual(second['turn']['phase'], 'continuation')
        self.assertFalse(second['turn']['is_new_user_turn'])
        for payload in (second, tool, post):
            self.assertEqual(payload['turn']['turn_id'], first['turn']['turn_id'])
            self.assertEqual(payload['turn']['turn_seq'], 1)
            self.assertEqual(payload['user_input']['text'], '1')
        self.assertEqual(tool['turn']['last_step_idx'], 3)
        self.assertTrue(self.payload('Stop', fully_idle=False)['turn']['turn_open'])
        self.assertFalse(self.payload('Stop')['turn']['turn_open'])

        repeat = self.payload('PreInvocation', prompt='1', invocation_num=1)
        retry = self.payload('PreInvocation', prompt='', entry_policy_degraded=True)
        self.assertEqual(repeat['turn']['turn_seq'], 2)
        self.assertNotEqual(repeat['turn']['turn_id'], first['turn']['turn_id'])
        self.assertEqual(retry['turn']['turn_id'], repeat['turn']['turn_id'])
        self.assertEqual(retry['turn']['phase'], 'recovery')
        self.assertTrue(retry['turn']['is_new_user_turn'])
        self.assertEqual(retry['user_input']['text'], '1')
        internal = self.payload('PreInvocation', prompt=TEAM.replace('true', 'false') + '执行委派任务')
        self.assertEqual(internal['turn']['phase'], 'internal')
        self.assertFalse(internal['turn']['is_human_input'])
        self.assertFalse(self.payload('Interrupt')['turn']['turn_open'])

    def test_prompt_submit_advances_for_identical_text_but_not_for_recovery_or_question_receipt(self):
        for sequence in (1, 2):
            event = {'hook_event_name': 'UserPromptSubmit', 'session_id': SID, 'provider': 'claude', 'prompt': '1'}
            payload = hook_bridge._payload(self.board, event, 'claude', SID)
            self.assertEqual(payload['turn']['turn_seq'], sequence)
            self.assertTrue(payload['turn']['is_new_user_turn'])
        retry = hook_bridge._payload(self.board, dict(event, entry_policy_degraded=True), 'claude', SID)
        answer = protocol.build_question_reply('q', [QUESTION], {'q0': '方案 A'}, 'live_ticket')
        receipt = hook_bridge._payload(self.board, dict(event, hook_event_name='QuestionAnswered', question_reply=answer),
                                       'claude', SID)
        self.assertEqual(retry['turn']['phase'], 'recovery')
        self.assertEqual(receipt['turn']['phase'], 'question_answer')
        self.assertEqual(receipt['turn']['turn_seq'], 2)
        self.assertFalse(receipt['turn']['is_new_user_turn'])

    def test_workspace_metadata_comes_from_bound_checkout_and_readonly_state(self):
        store = self.board.worktree_store = WorktreeStore(self.data)
        store.create_worktree(SID, repo_root='/example/main', worktree_path='/example/project',
                              branch_name='tower/example', base_ref='main', base_commit='abc123',
                              host='antigravity', status='active', managed_by_tower=True)
        workspace = self.payload('PreInvocation', prompt='1')['workspace']
        self.assertEqual(workspace, dict(
            cwd='/example/project', mode='worktree', repo_root='/example/main', worktree_path='/example/project',
            branch_name='tower/example', managed_by_tower=True,
        ))
        update_session_prefs(self.data, 'worktree', SID,
                             lambda _: {'main_readonly': True, 'repo_root': '/example/main'})
        self.assertEqual(self.payload('PreInvocation', prompt='2')['workspace']['mode'], 'main_readonly')

    def test_canonical_question_key_and_selection_normalization(self):
        raw = dict(QUESTION, options=['(Recommended) 方案 A', '方案 B'], is_multi_select=True)
        rendered = {'id': 'another', 'question': '采用哪种方案？（可多选，用逗号分隔）',
                    'options': [{'label': '方案 B'}, {'label': '方案 A'}]}
        result = protocol.build_question_reply('q-group', [raw], {'q0': '方案 A、方案 B'}, 'live_ticket')
        self.assertEqual(result['canonical_key'], protocol.canonical_question_key([rendered]))
        self.assertEqual(len(result['canonical_key']), 24)
        self.assertEqual(result['answers'][0]['selected_options'], ['方案 A', '方案 B'])
        self.assertFalse(result['answers'][0]['is_custom'])
        cases = (
            ('方案 A (Recommended)', ['方案 A'], False),
            ({'other': '第三种方案'}, [], True),
            ('第三种方案', [], True),
        )
        for answer, selected, custom in cases:
            with self.subTest(answer=answer):
                receipt = protocol.build_question_reply('q-group', [QUESTION], {'q0': answer}, 'direct_followup')
                self.assertEqual(receipt['answers'][0]['selected_options'], selected)
                self.assertIs(receipt['answers'][0]['is_custom'], custom)
                self.assertEqual(receipt['delivery_channel'], 'direct_followup')

    def test_matching_uses_normalized_keys_but_receipt_preserves_original_option_text(self):
        label = '绑定 1 · tower系统建设（本目录）：续办'
        question = dict(QUESTION, options=['  （推荐）' + label + '  ', '另选'], multi=True)
        variant = label.replace('（', '(').replace('）', ')').replace('：', ':')
        self.assertEqual(protocol.canonical_question_key([question]), protocol.canonical_question_key([
            dict(question, options=[variant, '另选']),
        ]))
        for value, selected in (
            ('(Recommended) ' + label, [label]),
            (variant + ' (推荐)', [label]),
            (variant + '、另选', [label, '另选']),
        ):
            with self.subTest(value=value):
                row = protocol.build_question_reply('q-group', [question], {'q0': value}, 'live_ticket')['answers'][0]
                self.assertEqual(row['selected_options'], selected)
                self.assertFalse(row['is_custom'])

    def test_registry_bounds_delivered_prompt_in_bytes_without_changing_fingerprint(self):
        delivered = '实' * 30000
        protocol.register_dispatch_intent(self.board, session_id=SID, raw_text='1', delivered_prompt=delivered)
        entry = self.event('PreInvocation', cli_runner=True)
        value, record = protocol.resolve_user_input(self.board, entry, host_root=SID, raw_prompt_text=delivered)
        self.assertEqual((value['resolution'], value['text']), ('registry_fingerprint', '1'))
        self.assertEqual(record['delivered_prompt'], '实' * ((64 * 1024) // 3))

    def test_legacy_extension_gets_current_prompt_when_host_reports_old_request(self):
        server = self.server()
        self.register_extension('legacy', server)
        delivered = delivery_text('1', REQUEST_ID)
        protocol.register_dispatch_intent(self.board, request_id=REQUEST_ID, session_id=SID,
                                          raw_text='1', delivered_prompt=delivered, provider='antigravity')
        stale = delivery_text('首轮', 'req_original_launch')
        hook_bridge.request_policy(self.board, self.event('PreInvocation', prompt=stale, dispatch_request_id=REQUEST_ID))
        payload = server.requests[-1]['body']
        self.assertNotIn('protocol_version', payload)
        self.assertEqual(payload['prompt'], delivered)

    def test_inflight_question_reservation_wakes_waiters_and_rejects_stale_release(self):
        registry = protocol.in_flight_question_registry(self.board)
        key = (SID, 'tool-call')
        token = registry.reserve(key, {'question_id': 'q'})
        self.assertEqual(registry.get(key), (token, {'question_id': 'q'}))
        waiting = threading.Event()

        def wait():
            waiting.set()
            return registry.wait_for_release(key, 2)

        with ThreadPoolExecutor(max_workers=2) as pool:
            started = pool.submit(wait)
            self.assertTrue(waiting.wait(1))
            self.assertIsNone(pool.submit(registry.reserve, key).result(1))
            self.assertFalse(registry.wait_for_release(key, 0))
            self.assertFalse(registry.release(key, 'stale'))
            self.assertFalse(started.done())
            self.assertTrue(registry.release(key, token))
            self.assertTrue(started.result(1))
        self.assertIsNone(registry.get(key))
        replacement = registry.reserve(key)
        self.assertNotEqual(replacement, token)
        self.assertFalse(registry.release(key, token))

    def test_manifest_negotiates_explicit_subscription_and_protocol_version(self):
        server = self.server()
        self.register_extension('v1', server)
        self.register_extension('v2', server, protocol_version=2, events=['Stop'])
        self.register_extension('explicit', server, events=['QuestionAnswered'])
        self.register_extension('invalid', server, protocol_version=True)
        extensions = {ex.id: ex for ex in archive_bridge.hook_extensions()}
        self.assertEqual(set(extensions), {'v1', 'v2', 'explicit'})
        self.assertFalse(extensions['v1'].handles('QuestionAnswered'))
        self.assertFalse(archive_bridge._legacy_extension().handles('QuestionAnswered'))
        self.assertTrue(extensions['v2'].handles('QuestionAnswered'))
        self.assertTrue(extensions['explicit'].handles('QuestionAnswered'))
        self.assertFalse(extensions['v2'].handles('PreInvocation'))

    def bridge(self, group):
        bridge = app_server_bridge.AppServerBridge.__new__(app_server_bridge.AppServerBridge)
        bridge._question_lock = threading.Lock()
        bridge._pending_question = dict(group)
        bridge.question_reply = queue.Queue(maxsize=1)
        bridge._expired_question_ids = set()
        bridge._next_request_id = Mock(return_value=42)
        bridge.task_id = SID
        bridge.send = Mock()
        bridge.changed = Mock()
        return bridge

    def test_sync_codex_delivers_once_per_extension_and_preserves_legacy_prompt(self):
        bridge = self.bridge(GROUP)
        delivered = []

        def receive(_route, payload, headers):
            self.assertTrue(bridge.question_reply.empty())
            delivered.append((headers['x-tower-extension-id'], payload))
            return 200, {'ok': True, 'output': {}}

        server = self.server(receive)
        self.register_extension('v1', server)
        self.register_extension('v2', server, protocol_version=2)
        host_answer = '方案 B\n\n<tower-async-watch-paused>守望已暂停</tower-async-watch-paused>'
        self.assertTrue(hook_bridge.answer_codex_bridge_question(
            self.board, SID, bridge, {'question_id': GROUP['id'], 'answers': {'q0': host_answer}},
            receipt_answers={'q0': '方案 B'},
        )['ok'])
        self.assertEqual(bridge.question_reply.get_nowait(), {'q0': [host_answer]})
        self.assertEqual([name for name, _ in delivered], ['v2', 'v1'])
        new, legacy = (body for _, body in delivered)
        self.assertEqual(new['protocol_version'], 2)
        self.assertEqual(new['hook_event_name'], 'QuestionAnswered')
        self.assertEqual(new['question_reply']['answers'][0]['selected_options'], ['方案 B'])
        self.assertFalse(new['turn']['is_new_user_turn'])
        self.assertEqual(legacy['hook_event_name'], 'UserPromptSubmit')
        self.assertIn('<send_user_message_question_reply>', legacy['prompt'])
        self.assertNotIn('tower-async-watch-paused', legacy['prompt'])
        self.assertNotIn('question_reply', legacy)

    def test_async_codex_delivers_after_steer_to_v2_only(self):
        bridge = self.bridge(dict(GROUP, kind='async'))
        server = self.server()
        self.register_extension('v1', server)
        self.register_extension('v2', server, protocol_version=2)
        self.assertTrue(hook_bridge.answer_codex_bridge_question(
            self.board, SID, bridge, {'question_id': GROUP['id'], 'answers': {'q0': {'other': '自定义方案'}}},
        )['ok'])
        bridge.send.assert_called_once()
        body, = [req['body'] for req in server.requests]
        self.assertEqual(body['hook_event_name'], 'QuestionAnswered')
        self.assertEqual(body['question_reply']['delivery_channel'], 'app_server_async')
        self.assertTrue(body['question_reply']['answers'][0]['is_custom'])

    def test_post_tool_use_normalization_retains_small_and_caps_large_results(self):
        for provider, adapter, raw, result_key in (
            ('claude', claude_hook_dispatch, {'hook_event_name': 'PostToolUse', 'session_id': SID}, 'tool_response'),
            ('antigravity', antigravity_hook_dispatch, {'hookEventName': 'PostToolUse', 'conversationId': SID}, 'toolResponse'),
        ):
            with self.subTest(provider=provider), patch.object(adapter.session_hosts, 'register', return_value=SID):
                small = adapter.normalize(dict(raw, **{result_key: {'stdout': '完成'}}))
                self.assertEqual(small['tool_response'], {'stdout': '完成'})
                payload = hook_bridge._payload(self.board, small, provider, SID)
                self.assertEqual(payload['assistant_output']['tool_response'], small['tool_response'])
                example = '标' * 16384
                large = adapter.normalize(dict(raw, **{result_key: example}))
                self.assertTrue(example.startswith(large['tool_response']))
                self.assertLessEqual(len(large['tool_response'].encode('utf-8')), 16384)
                self.assertNotEqual(large['tool_response'], example)
        escaped = protocol.bounded_tool_response('\n' * 16384)
        self.assertLessEqual(len(json.dumps(escaped, ensure_ascii=False).encode('utf-8')), 16384)

    def test_python39_grammar(self):
        root = Path(__file__).resolve().parents[1]
        for relative in (
            'tatai/core/hook_protocol.py', 'tatai/core/archive_bridge.py', 'tatai/core/hook_bridge.py',
            'scripts/antigravity_hook_dispatch.py', 'scripts/claude_hook_dispatch.py',
        ):
            ast.parse((root / relative).read_text(encoding='utf-8'), feature_version=(3, 9))


if __name__ == '__main__':
    unittest.main()


class AutomatedSourceClassificationTests(unittest.TestCase):
    def test_automated_origins_never_fallback_to_human_board(self):
        board = SimpleNamespace()
        for source in ('bridge_api', 'local_api', 'share_guest', 'scheduled', 'workflow', 'team', 'background'):
            for event in ({'input_origin': source}, {'source': source},
                          {'source': 'desktop_native', 'input_origin': source, 'input_kind': 'human'}):
                value, record = protocol.resolve_user_input(board, event, host_root=SID, raw_prompt_text='确认执行')
                self.assertFalse(value['is_human'])
                self.assertNotEqual(value['kind'], 'human')
                self.assertNotIn(value['source'], ('board', 'desktop_native'))
                self.assertEqual(len(value), 9)
                self.assertIsNone(record)

    def test_explicit_automation_overrides_registered_human(self):
        board = SimpleNamespace()
        protocol.register_dispatch_intent(board, request_id=REQUEST_ID, session_id=SID,
                                          raw_text='确认', input_kind='human', source='board')
        value, record = protocol.resolve_user_input(
            board, {'dispatch_request_id': REQUEST_ID, 'input_origin': 'bridge_api'},
            host_root=SID, raw_prompt_text='确认')
        self.assertIsNotNone(record)
        self.assertEqual((value['kind'], value['source'], value['is_human']), ('bridge_api', 'bridge_api', False))
class NonHumanOriginTest(unittest.TestCase):
    def test_bridge_and_unknown_are_not_native_human(self):
        for event in ({'input_origin': 'bridge_api'}, {'source': 'bridge_api'}, {'source': 'unknown_api'}):
            result, _ = protocol.resolve_user_input(type('Board', (), {})(), event,
                                                    host_root=SID, raw_prompt_text='确认')
            self.assertNotEqual(result['kind'], 'human')
            self.assertNotEqual(result['source'], 'board')
            self.assertFalse(result['provenance_verified'])
            self.assertEqual(result['resolution'], 'tower_unwrap')


class DesktopQuestionProtocolTests(unittest.TestCase):
    def test_content_fingerprint_ignores_options_ids_and_recommended_markers(self):
        fingerprint = protocol.question_reply_content_fingerprint
        expected = fingerprint([QUESTION], {'q0': '方案 A'}, turn_id='turn')
        self.assertEqual(len(expected), 24)
        for answer in ('(Recommended)  方案   A', '（推荐）方案 A', '方案 A (Recommended)'):
            self.assertEqual(expected, fingerprint(
                [{'id': 'rollout', 'question': QUESTION['question']}],
                {QUESTION['question']: answer}, turn_id='turn'))
        self.assertNotEqual(expected, fingerprint([QUESTION], {'q0': '方案 A'}, turn_id='next'))
        self.assertNotEqual(expected, fingerprint([QUESTION], {'q0': '方案 B'}, turn_id='turn'))
        self.assertEqual(fingerprint([QUESTION], {'q0': ['方案 B', '方案 A']}),
                         fingerprint([QUESTION], {'q0': ['方案 A', '方案 B', '方案 A']}))
        self.assertEqual(expected, fingerprint([QUESTION], {'q0': {'custom': '方案 A'}}, turn_id='turn'))
        for answers in ({}, {'q0': ''}, {'q0': '（推荐）'}, {'other': '方案 A'}, None):
            self.assertIsNone(fingerprint([QUESTION], answers))

    def test_tracker_atomic_alias_reservation_and_release(self):
        tracker = protocol.DesktopQuestionTracker()
        key = ('codex', SID)
        shared = ('content', 'fingerprint')
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: tracker.reserve_report_any(
                key, [None, ('turn', str(i)), shared, shared]), range(8)))
        winners = [aliases for aliases in results if aliases is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(winners[0]), 2)
        # A failed overlapping reservation must not reserve its other alias.
        self.assertEqual(tracker.reserve_report_any(key, ['unrelated']), ['unrelated'])
        tracker.release_report_all(key, winners[0] + ['unrelated', None])
        aliases = [('turn', '42'), shared]
        self.assertEqual(tracker.reserve_report_any(key, aliases), aliases)
        tracker.mark_reported_all(key, aliases + [None])
        tracker.release_report_all(key, aliases)
        self.assertIsNone(tracker.reserve_report_any(key, [('turn', 'exec-1'), shared]))
        self.assertTrue(all(tracker.is_reported(key, alias) for alias in aliases))
        self.assertEqual(tracker.reserve_report_any(('claude', SID), aliases), aliases)
        self.assertIsNone(tracker.reserve_report_any(key, [('turn', '42')]))

    def test_tracker_alias_marking_lru_and_no_partial_reservation(self):
        tracker = protocol.DesktopQuestionTracker(capacity=2)
        key = ('codex', SID)
        tracker.mark_reported_all(key, ['one', 'two', None, 'one'])
        tracker.mark_reported_all(key, ['three'])
        self.assertFalse(tracker.is_reported(key, 'two'))
        self.assertIsNone(tracker.reserve_report_any(key, ['new', 'one']))
        self.assertEqual(tracker.reserve_report_any(key, ['new', None, 'new']), ['new'])

    questions = [QUESTION, {'question': '补充说明？', 'options': []}]

    def test_antigravity_multiline_timestamp_and_containers(self):
        text = 'Created At: 12:00\nA1: 方案 A\nA2： 自定义第一行\n第二行\nCompleted At: 12:01'
        for response in (text, {'text': text}, {'content': [{'text': text}]},
                         {'output': {'result': text}}):
            with self.subTest(response=response):
                questions, answers = protocol.parse_antigravity_question_response(response, self.questions)
                self.assertEqual(answers, {'q0': '方案 A', 'q1': '自定义第一行\n第二行'})
                self.assertEqual(questions[1]['id'], 'q1')
                self.assertNotIn('id', self.questions[1])
        for response in ({'answers': {'q0': ['方案 A']}, 'questions': [QUESTION]},
                         {'answers': ['方案 A']}, {'answers': [{'answer': '方案 A'}]}):
            self.assertIsNotNone(protocol.parse_antigravity_question_response(response, [QUESTION]))

    def test_antigravity_rejects_board_denials_errors_and_empty(self):
        for text in ('用户在会话看板已回答', 'tool call denied', 'Encountered error', '', 'A1:  '):
            self.assertIsNone(protocol.parse_antigravity_question_response(text, [QUESTION]))
        for response in ({'error': 'failed', 'answers': {'q0': '方案 A'}},
                         {'isError': True, 'text': 'A1: 方案 A'},
                         {'answers': {'q0': '用户在会话看板已回答'}}, None):
            self.assertIsNone(protocol.parse_antigravity_question_response(response, [QUESTION]))

    def test_claude_structured_and_string_summary(self):
        for response in ({'questions': [QUESTION], 'answers': {QUESTION['question']: '方案 B'}},
                         {'content': {'answers': {'q0': ['方案 B']}}},
                         'User has answered your questions: "采用哪种方案？"="方案 B". You can continue.'):
            parsed = protocol.parse_claude_question_response(response, [QUESTION])
            self.assertEqual(protocol.build_question_reply('g', *parsed, 'desktop_native')['answers'][0]['answer'],
                             ['方案 B'])
        questions, answers = protocol.parse_claude_question_response(
            'User has answered your questions: "Q\\\"?"="A\\nB"')
        self.assertEqual(questions[0]['question'], 'Q"?')
        self.assertEqual(answers, {'q0': 'A\nB'})
        for response in ('Q=A', 'User has answered your questions: "Q"=""', None, {'answers': {}}):
            self.assertIsNone(protocol.parse_claude_question_response(response, [QUESTION]))

    def reply_prompt(self, items=None):
        return '<send_user_message_question_reply>\n' + json.dumps(items if items is not None else [
            {'questionItemId': 'item-1', 'question': QUESTION['question'], 'answer': '方案 A'},
        ], ensure_ascii=False) + '\n</send_user_message_question_reply>'

    def test_codex_native_reply_stable_id_and_strict_envelope(self):
        reply = protocol.parse_codex_question_reply_prompt(self.reply_prompt())
        self.assertEqual((reply['question_id'], reply['delivery_channel'], reply['source']),
                         ('item-1', 'desktop_native', 'desktop_native'))
        fallback = self.reply_prompt([{'question': 'Q', 'answer': '自定义'}])
        self.assertEqual(protocol.parse_codex_question_reply_prompt(fallback),
                         protocol.parse_codex_question_reply_prompt(fallback))
        for raw in (None, '', self.reply_prompt([]), self.reply_prompt([{'question': 'Q', 'answer': ''}]),
                    self.reply_prompt([{'answer': 'A'}]), 'example\n' + fallback,
                    '<send_user_message_question_reply>{}</send_user_message_question_reply>',
                    '<send_user_message_question_reply>oops</send_user_message_question_reply>'):
            self.assertIsNone(protocol.parse_codex_question_reply_prompt(raw))

    def test_codex_native_reply_does_not_override_board_or_automation(self):
        board = SimpleNamespace()
        raw = self.reply_prompt()
        for source in (None, 'desktop_native'):
            event = dict(provider='codex', session_id=SID, source=source)
            user, intent = protocol.resolve_user_input(board, event, host_root=SID, raw_prompt_text=raw)
            self.assertEqual((user['kind'], user['source'], user['resolution'], user['text']),
                             ('question_answer', 'desktop_native', 'host_native', ''))
            self.assertIsNone(intent)
        protocol.register_dispatch_intent(board, session_id=SID, request_id=REQUEST_ID, provider='codex',
                                          raw_text='board receipt', delivered_prompt=raw,
                                          input_kind='question_answer', source='board')
        user, intent = protocol.resolve_user_input(
            board, dict(provider='codex', session_id=SID, request_id=REQUEST_ID), host_root=SID, raw_prompt_text=raw)
        self.assertEqual((user['source'], user['text']), ('board', 'board receipt'))
        self.assertIsNotNone(intent)
        for origin in ('bridge_api', 'workflow', 'team', 'scheduled'):
            user, _ = protocol.resolve_user_input(board, {'input_origin': origin}, host_root=SID, raw_prompt_text=raw)
            self.assertNotEqual(user['kind'], 'question_answer')
            self.assertNotEqual(user['source'], 'desktop_native')

    def test_tracker_pending_is_scoped_copied_and_bounded(self):
        tracker = protocol.DesktopQuestionTracker(capacity=2, ttl=5)
        key = ('codex', SID)
        with patch.object(protocol, 'monotonic', return_value=100):
            tracker.remember_pending(key, self.questions, tool_use_id='tool-1', turn_id='turn', step_index=2)
            pending = tracker.get_pending(key)
            self.assertEqual((pending['tool_use_id'], pending['turn_id'], pending['step_index']), ('tool-1', 'turn', 2))
            pending['questions'].clear()
            self.assertEqual(len(tracker.get_pending(key)['questions']), 2)
            tracker.remember_pending(('claude', SID), [QUESTION])
            tracker.remember_pending(('antigravity', SID), [QUESTION])
            self.assertIsNone(tracker.get_pending(key))
            tracker.clear_pending(('claude', SID))
            self.assertIsNone(tracker.get_pending(('claude', SID)))
        with patch.object(protocol, 'monotonic', return_value=105):
            self.assertIsNone(tracker.get_pending(('antigravity', SID)))

    def test_tracker_context_is_once_ttl_and_same_turn_only(self):
        tracker = protocol.DesktopQuestionTracker(capacity=2)
        key = ('antigravity', SID)
        with patch.object(protocol, 'monotonic', return_value=100):
            tracker.stash_context(key, '档案背景', turn_id='one', ttl=5)
            self.assertEqual(tracker.consume_context(key, turn_id='one'), '档案背景')
            self.assertIsNone(tracker.consume_context(key, turn_id='one'))
            tracker.stash_context(key, '档案背景', turn_id='one', ttl=5)
            self.assertIsNone(tracker.consume_context(key, turn_id='two'))
            self.assertIsNone(tracker.consume_context(key, turn_id='one'))
            tracker.stash_context(key, '档案背景', ttl=5)
        with patch.object(protocol, 'monotonic', return_value=105):
            self.assertIsNone(tracker.consume_context(key))
        tracker.stash_context(key, 'new')
        tracker.clear_context(key)
        self.assertIsNone(tracker.consume_context(key))

    def test_tracker_reported_lru_and_concurrent_reservation(self):
        tracker = protocol.DesktopQuestionTracker(capacity=2)
        key = ('codex', SID)
        with ThreadPoolExecutor(max_workers=8) as pool:
            winners = list(pool.map(lambda _: tracker.reserve_report(key, 'one'), range(8)))
        self.assertEqual(sum(winners), 1)
        tracker.release_report(key, 'one')
        self.assertTrue(tracker.reserve_report(key, 'one'))
        tracker.mark_reported(key, 'one')
        tracker.release_report(key, 'one')
        self.assertTrue(tracker.is_reported(key, 'one'))
        self.assertFalse(tracker.reserve_report(key, 'one'))
        tracker.mark_reported(key, 'two')
        self.assertTrue(tracker.is_reported(key, 'one'))
        tracker.mark_reported(key, 'three')
        self.assertFalse(tracker.is_reported(key, 'two'))
        self.assertFalse(tracker.is_reported(('claude', SID), 'one'))
        board = SimpleNamespace()
        with ThreadPoolExecutor(max_workers=8) as pool:
            instances = list(pool.map(lambda _: protocol.desktop_question_tracker(board), range(8)))
        self.assertTrue(all(instance is instances[0] for instance in instances))
