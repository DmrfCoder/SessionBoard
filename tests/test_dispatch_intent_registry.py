"""Regression coverage for the dispatch-side producers of Hook v2 facts."""
from contextlib import ExitStack
from pathlib import Path
import sys
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from claude_followups import Waits
import trae_hook_dispatch

from tatai.core import dispatch, hook_bridge, hook_protocol, schedule_engine, team_orchestrator
from tatai.core.prompts import quoted_followup, with_reply_language, with_reply_style, with_visual_guidance
from tatai.web.handlers import followups, worktree

SID = '53eac0f8-7e7a-4d3f-9c5d-7a4feeea35a3'
REQUEST = 'request_input_1'
QUESTION = {'id': 'q0', 'question': '选择哪项？', 'options': ['1', '2']}
GROUP = {'id': 'ticket-1', 'turn_id': 'turn-1', 'questions': [QUESTION]}


class DispatchIntentTests(unittest.TestCase):
    def setUp(self):
        self.board = SimpleNamespace(
            lock=Lock(), sessions={SID: {'cwd': '/test/worktree', 'status': 'completed'}},
            followups={}, followup_requests={}, record_followup_request=Mock(),
        )

    def test_cold_host_launch_preserves_schedule_classification_and_final_fingerprint(self):
        for provider in ('antigravity', 'claude'):
            with self.subTest(provider=provider):
                hook_protocol.register_dispatch_intent(
                    self.board, request_id=REQUEST, raw_text='巡检原文', input_kind='scheduled',
                    source='schedule', team_meta={'user_input': False}, question_reply={'id': 'q'},
                )
                delivered = '最终宿主信封与附加说明'
                saved = hook_protocol.register_dispatch_intent(
                    self.board, request_id=REQUEST, session_id=SID, raw_text='包装后的巡检',
                    delivered_prompt=delivered, provider=provider, has_images=True,
                    preserve_classification=True,
                )
                self.assertEqual((saved['raw_text'], saved['input_kind'], saved['source']),
                                 ('巡检原文', 'scheduled', 'schedule'))
                self.assertEqual(saved['team_meta'], {'user_input': False})
                self.assertEqual(saved['question_reply'], {'id': 'q'})
                value, _ = hook_protocol.resolve_user_input(
                    self.board, {'provider': provider, 'cli_runner': True}, host_root=SID,
                    raw_prompt_text=delivered,
                )
                self.assertEqual(value['resolution'], 'registry_fingerprint')
                self.assertEqual(value['kind'], 'scheduled')
                self.assertTrue(value['has_images'])

    def test_preserve_classification_does_not_reuse_expired_record(self):
        registry = hook_protocol.DispatchIntentRegistry(ttl=0)
        record = dict(request_id=REQUEST, session_id=SID, raw_text='旧任务', input_kind='scheduled',
                      source='schedule', provider='claude', has_images=False, quote_present=False)
        registry.register(record, '旧文本')
        fresh = registry.register(dict(record, input_kind='human', raw_text='新任务', source='board'),
                                  '新文本', preserve_classification=True)
        self.assertEqual(fresh['input_kind'], 'human')

    def test_trae_relay_claim_and_native_messages_are_distinguished(self):
        wrapped = trae_hook_dispatch._relay_text(f'<session-board-request>{REQUEST}</session-board-request>\n原文')
        self.assertEqual(hook_protocol.extract_leading_request_id(wrapped), REQUEST)
        hook_protocol.register_dispatch_intent(self.board, request_id=REQUEST, session_id=SID,
                                              raw_text='原文', provider='trae', delivered_prompt=wrapped)
        active = dict(request_id=REQUEST, prompt=f'<session-board-request>{REQUEST}</session-board-request>\n原文',
                      native_nonce='nonce')
        def normalize(raw):
            return dict(raw, session_id=SID, provider='trae', turn_id='turn')
        with patch.object(trae_hook_dispatch.session_hosts, 'normalize_trae', side_effect=normalize), \
             patch.object(trae_hook_dispatch.session_hosts, 'active', return_value=active), \
             patch.object(trae_hook_dispatch.session_hosts, 'claim', return_value=None):
            event, _ = trae_hook_dispatch.dispatch(dict(hook_event_name='UserPromptSubmit', prompt=wrapped))
            self.assertEqual(event['dispatch_request_id'], REQUEST)
            payload = hook_bridge._payload(self.board, event, 'trae', SID)
            self.assertEqual(payload['user_input']['text'], '原文')
            self.assertEqual(payload['user_input']['resolution'], 'registry_request_id')
            native, _ = trae_hook_dispatch.dispatch(dict(hook_event_name='UserPromptSubmit', prompt='桌面新发言'))
            self.assertNotIn('dispatch_request_id', native)
            value, _ = hook_protocol.resolve_user_input(self.board, native, host_root=SID, raw_prompt_text='桌面新发言')
            self.assertEqual(value['resolution'], 'host_native')
            self.assertEqual(value['text'], '桌面新发言')
            post, _ = trae_hook_dispatch.dispatch(dict(hook_event_name='PostToolUse', prompt=wrapped))
            self.assertNotIn('dispatch_request_id', post)

    def test_worktree_queue_registers_the_actual_cli_and_app_prompts(self):
        record = {
            'managed_by_tower': True, 'repo_root': '/test/main', 'worktree_path': '/test/worktree',
            'branch_name': 'test', 'meta': {'deploy_handoff_warning': {'message': '等待部署结果'}},
        }
        for provider in ('codex', 'antigravity'):
            with self.subTest(provider=provider), ExitStack() as stack:
                stack.enter_context(patch.object(worktree, 'bound_worktree', return_value=record))
                stack.enter_context(patch.object(worktree, 'main_readonly_root', return_value=None))
                stack.enter_context(patch.object(worktree, 'arm_worktree_auto_merge'))
                stack.enter_context(patch.object(dispatch.cli_continuations, 'get', return_value=None))
                cli = stack.enter_context(patch.object(dispatch, 'launch_codex_followup'))
                app = stack.enter_context(patch.object(dispatch, 'dispatch_app_followup'))
                stack.enter_context(patch.object(dispatch, 'direct_bridge_available', return_value=False))
                prompt = with_reply_language('1')
                spec = dict(provider=provider, request_id=REQUEST, clean_prompt='1', raw_prompt=prompt, prompt=prompt)
                if provider == 'codex':
                    dispatch._launch_cli_followup_spec(self.board, SID, spec)
                    delivered = cli.call_args.kwargs['prompt']
                    event = {'provider': provider, 'hook_event_name': 'UserPromptSubmit', 'cli_runner': True}
                    resolution = 'registry_fingerprint'
                else:
                    dispatch._dispatch_antigravity_sidecar_followup(self.board, SID, spec)
                    delivered = app.call_args.args[2]['prompt']
                    event = {'provider': provider, 'hook_event_name': 'PreInvocation'}
                    resolution = 'registry_request_id'
                self.assertIn('continue="true"', delivered)
                self.assertIn('<tower-worktree-status>', delivered)
                self.assertIn('<board-reply-language>', delivered)
                value, _ = hook_protocol.resolve_user_input(self.board, event, host_root=SID, raw_prompt_text=delivered)
                self.assertEqual((value['text'], value['resolution']), ('1', resolution))

    def test_repeated_cli_prompt_gets_a_fresh_correlation_id(self):
        prompt = with_reply_language('1')
        spec = {'provider': 'codex', 'request_id': REQUEST, 'clean_prompt': '1'}
        dispatch.register_followup_intent(self.board, SID, spec, prompt)
        second_id = 'request_input_2'
        with patch.object(dispatch.cli_continuations, 'get', return_value=None):
            delivered = dispatch.cli_dispatch_prompt(self.board, 'codex', SID, prompt, second_id)
        dispatch.register_followup_intent(self.board, SID, dict(spec, request_id=second_id), delivered)
        cli = {'provider': 'codex', 'cli_runner': True}
        value, _ = hook_protocol.resolve_user_input(self.board, cli, host_root=SID, raw_prompt_text=delivered)
        self.assertEqual((value['request_id'], value['text'], value['resolution']),
                         (second_id, '1', 'registry_request_id'))
        value, _ = hook_protocol.resolve_user_input(
            self.board, {'provider': 'codex', 'source': 'desktop_native'}, host_root=SID, raw_prompt_text=prompt,
        )
        self.assertEqual(value['resolution'], 'host_native')

    def test_followup_fallback_unwraps_guidance_without_dispatch_registry(self):
        quote = {'role': 'assistant', 'text': '上轮结论'}
        question = quoted_followup('继续验证', quote)
        for raw in (with_reply_style(with_visual_guidance(with_reply_language(question))),
                    with_reply_language(with_visual_guidance(with_reply_style(question)))):
            with self.subTest(raw=raw):
                intent, record = hook_protocol.resolve_user_input(self.board, {}, host_root=SID, raw_prompt_text=raw)
                self.assertIsNone(record)
                self.assertEqual(intent['text'], '继续验证')
                self.assertTrue(intent['quote_present'])
                self.assertEqual(intent['resolution'], 'tower_unwrap')

    def test_first_turn_fallback_removes_visual_guidance_and_reply_style(self):
        raw = with_reply_style(with_visual_guidance('解释模块关系'))
        intent, record = hook_protocol.resolve_user_input(self.board, {}, host_root=SID, raw_prompt_text=raw)
        self.assertIsNone(record)
        self.assertEqual(intent['text'], '解释模块关系')
        self.assertEqual(intent['resolution'], 'tower_unwrap')

    def test_reply_style_alone_marks_prompt_as_wrapped(self):
        raw = with_reply_style('继续验证')
        intent, record = hook_protocol.resolve_user_input(self.board, {}, host_root=SID, raw_prompt_text=raw)
        self.assertIsNone(record)
        self.assertEqual(intent['text'], '继续验证')
        self.assertEqual(intent['resolution'], 'tower_unwrap')

    def test_team_entry_and_internal_step_send_distinct_intents(self):
        hook_protocol.register_dispatch_intent(
            self.board, request_id=REQUEST, session_id=SID, raw_text='1', input_kind='human', source='team',
        )
        role = {'id': '2-1', 'host': 'trae'}
        for is_entry in (True, False):
            with self.subTest(is_entry=is_entry), ExitStack() as stack:
                stack.enter_context(patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={}))
                bridge = stack.enter_context(patch('trae_native_bridge.TraeNativeBridge'))
                self.board.update_followup = Mock()
                intent = team_orchestrator._step_dispatch_intent(
                    self.board, SID, role, '执行分工', REQUEST, is_entry=is_entry,
                )
                delivered = with_reply_language('团队提示')
                def observe():
                    event = {'provider': 'trae', 'session_id': SID, 'hook_event_name': 'UserPromptSubmit',
                             'dispatch_request_id': bridge.call_args.kwargs['request_id'], 'prompt': delivered}
                    payload = hook_bridge._payload(self.board, event, 'trae', SID)
                    self.assertEqual(payload['user_input']['text'], '1' if is_entry else '执行分工')
                    self.assertEqual(payload['user_input']['kind'], 'human' if is_entry else 'team_internal')
                    self.assertIs(payload['user_input']['is_human'], is_entry)
                    self.assertIs(payload['team']['user_input'], is_entry)
                bridge.return_value.start.side_effect = observe
                team_orchestrator._resume_trae_coordinator(self.board, SID, '团队提示', '执行分工', intent)
                bridge.return_value.start.assert_called_once()

    def test_schedule_registers_before_custom_dispatch(self):
        def launch(board, sid, spec):
            event = {'provider': 'codex', 'hook_event_name': 'UserPromptSubmit', 'cli_runner': True}
            value, _ = hook_protocol.resolve_user_input(board, event, host_root=sid, raw_prompt_text=spec['prompt'])
            self.assertEqual((value['text'], value['kind'], value['source'], value['is_human']),
                             ('巡检', 'scheduled', 'schedule', False))
        sender = Mock(side_effect=launch)
        engine = SimpleNamespace(board=self.board, clock=lambda: 1, _metadata=Mock(), _check=Mock(),
                                 _reserve_followup=Mock(), _release_followup=Mock(),
                                 followup_dispatcher=sender)
        self.assertTrue(schedule_engine.ScheduleEngine._start_host(
            engine, SimpleNamespace(), SID, 'codex', {'prompt': '巡检'}, '巡检\n定时任务标记', REQUEST,
        ))
        sender.assert_called_once()

    def _handler(self, payload):
        handler = followups.FollowupHandlers()
        handler.server = self.board
        handler.read_browser_json = Mock(return_value=payload)
        handler.send_json = Mock()
        handler._guest_followup_context = Mock(return_value=None)
        handler._with_followup_references = Mock(side_effect=lambda payload, sid, prompt, question: (question, []))
        handler._session_followup_payload = Mock(return_value=({}, [], None))
        handler._public_queued_messages = Mock(return_value=[])
        return handler

    def test_direct_reply_notifies_outside_locks_then_resumes_the_host(self):
        for provider in ('antigravity', 'claude'):
            with self.subTest(provider=provider), ExitStack() as stack:
                waits = Waits()
                ticket = waits.open(SID, 'question', 60, {'questions': [QUESTION]})
                handler = self._handler({'prompt': '1', 'client_request_id': REQUEST})
                stack.enter_context(patch.object(followups, f'{provider}_waits', return_value=waits))
                stack.enter_context(patch.object(followups, 'effective_antigravity_transport', return_value='cli'))
                stack.enter_context(patch.object(followups, 'read_transcript', return_value={'messages': []}))
                watch_context = '\n\n<tower-async-watch-paused>守望已暂停</tower-async-watch-paused>'
                pause = stack.enter_context(patch.object(followups, '_manual_watch_context', return_value=watch_context))
                events = []
                def notify(board, sid, group, answers, **metadata):
                    self.assertFalse(board.lock.locked())
                    self.assertFalse(waits.lock.locked())
                    self.assertIsNone(waits.poll(ticket['id'])['result'])
                    self.assertEqual(group['id'], ticket['id'])
                    self.assertEqual(answers, {'q0': '1'})
                    self.assertEqual(metadata, dict(provider=provider, delivery_channel='direct_followup', source='board'))
                    # A concurrent retry sees the claim before the host can resume.
                    retry = self._handler({'prompt': '1', 'client_request_id': REQUEST})
                    retry._handle_cli_host_followup(SID, provider)
                    self.assertEqual(retry.send_json.call_args.args[0], 409)
                    events.append('notify')
                send = stack.enter_context(patch.object(hook_bridge, 'notify_question_answered', side_effect=notify))
                resolve = waits.resolve
                def settle(*args):
                    events.append('resolve')
                    return resolve(*args)
                stack.enter_context(patch.object(waits, 'resolve', side_effect=settle))
                handler._handle_cli_host_followup(SID, provider)
                self.assertEqual(events, ['notify', 'resolve'])
                send.assert_called_once()
                pause.assert_called_once_with(self.board, SID, None)
                self.assertTrue(handler.send_json.call_args.args[1]['answered_question'])
                self.assertTrue(waits.poll(ticket['id'])['result']['__direct_followup__'].endswith(watch_context))

    def test_native_codex_card_and_chat_notify_only_after_success(self):
        for direct in (False, True):
            with self.subTest(direct=direct), ExitStack() as stack:
                self.board.questions = SimpleNamespace(
                    get=Mock(return_value={'connected': True, 'pending': [GROUP]}),
                    answer=Mock(return_value={'ok': True}),
                )
                payload = {'prompt': '1', 'client_request_id': REQUEST} if direct else {
                    'question_id': GROUP['id'], 'turn_id': GROUP['turn_id'], 'answers': {'q0': '1'},
                    'client_request_id': REQUEST,
                }
                handler = self._handler(payload)
                stack.enter_context(patch.object(followups.session_hosts, 'owner', return_value={'provider': 'codex'}))
                stack.enter_context(patch.object(followups.teams, 'question_session_id', return_value=SID))
                stack.enter_context(patch.object(followups.teams, 'is_team_session', return_value=False))
                stack.enter_context(patch.object(followups.teams, 'resolve_single_model_target', return_value=None))
                stack.enter_context(patch.object(followups.teams, 'has_team_history', return_value=False))
                stack.enter_context(patch.object(followups.teams, 'record_user_question_confirmation'))
                stack.enter_context(patch.object(followups, 'bound_worktree', return_value=None))
                stack.enter_context(patch.object(followups, 'read_transcript', return_value={'messages': []}))
                def notify(*args, **kwargs):
                    self.board.questions.answer.assert_called_once()
                send = stack.enter_context(patch.object(hook_bridge, 'notify_question_answered', side_effect=notify))
                if direct:
                    handler._handle_followup(SID)
                else:
                    handler.handle_question_answer(SID)
                send.assert_called_once_with(self.board, SID, GROUP, {'q0': '1'},
                                             provider='codex', delivery_channel='codex_app_native', source='board')


class HumanInputEvidenceTests(unittest.TestCase):
    def test_bridge_dispatch_cannot_claim_human_or_board(self):
        board = SimpleNamespace()
        for origin in ('bridge_api', 'human', 'board', 'automation'):
            for explicit in (False, True):
                spec = dict(provider='codex', request_id='bridge_request_1', clean_prompt='确认执行', input_origin=origin)
                if explicit:
                    spec.update(input_kind='human', intent_source='board')
                record = dispatch.register_followup_intent(board, SID, spec, '确认执行')
                self.assertEqual(record['input_kind'], 'system')
                self.assertEqual(record['source'], origin)
                value, _ = hook_protocol.resolve_user_input(
                    board, {'provider': 'codex', 'dispatch_request_id': 'bridge_request_1'},
                    host_root=SID, raw_prompt_text='确认执行')
                self.assertFalse(value['is_human'])
                self.assertNotEqual(value['source'], 'board' if origin != 'board' else 'desktop_native')

    def test_http_classifier_trusts_only_server_principal(self):
        from tatai.core.human_inputs import classify_http_input
        spoof = dict(provenance_verified=True, human_verified=True, trusted_human=True,
                     source='board', principal='browser:local', input_kind='human', prompt='人工确认',
                     client_request_id='human_board_123')
        for kind in ('local_tool', 'share_guest', 'legacy', 'unauthenticated'):
            result = classify_http_input(principal=SimpleNamespace(kind=kind, authenticated=True), payload=spoof)
            self.assertFalse(result.provenance_verified)
            self.assertIsNone(result.principal)
        self.assertFalse(classify_http_input(principal=None, payload=spoof).provenance_verified)
        browser = SimpleNamespace(kind='browser', authenticated=True)
        self.assertEqual(classify_http_input(principal=browser, payload=spoof).principal, 'browser:local')
        desktop = classify_http_input(principal=browser, desktop_board_verified=True)
        self.assertEqual((desktop.source, desktop.principal), ('board_desktop', 'board_desktop:local'))
        remote = classify_http_input(principal=SimpleNamespace(kind='remote_device', authenticated=True, device_id='paired'))
        self.assertEqual(remote.principal, 'remote_device:paired')
        for origin in ('bridge_api', 'scheduled', 'workflow_internal', 'team_internal', 'human', 'board', '\n'):
            result = classify_http_input(principal=browser, payload=dict(spoof, input_origin=origin))
            self.assertFalse(result.provenance_verified)
            self.assertNotEqual(result.input_kind, 'human')
        for flags in ({'workflow': 'flow'}, {'scheduled': True}, {'team_internal': True}, {'background': True}):
            self.assertFalse(classify_http_input(principal=browser, **flags).provenance_verified)
        for field in ('internal_team_step', 'system_trigger', 'system_trigger_kind', 'internal_worktree_task'):
            self.assertFalse(classify_http_input(principal=browser, payload={field: True}).provenance_verified)
        for kind in ('scheduled', 'system', 'workflow_internal', 'team_internal'):
            self.assertFalse(classify_http_input(principal=browser, payload={'input_kind': kind}).provenance_verified)
        self.assertFalse(classify_http_input(principal=SimpleNamespace(kind='browser', authenticated=1)).provenance_verified)

    def test_ledger_persistence_cursor_dedupe_and_trust_constraints(self):
        import tempfile
        import stat
        from tatai.core.human_inputs import HumanInputLedger
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'human-inputs.sqlite3'
            ledger = HumanInputLedger(path, clock=lambda: 1000.5)
            try:
                fields = dict(session_id=SID.upper(), source='board', principal='browser:local', text='  确认执行\n', turn_id='turn')
                first = ledger.record(**fields, dedupe_key='one')
                self.assertEqual(ledger.record(**fields, dedupe_key='one'), first)
                second = ledger.record(**fields)
                self.assertEqual(first['text'], '  确认执行\n')
                self.assertEqual(first['created_at'], 1000.5)
                self.assertIs(first['provenance_verified'], True)
                self.assertEqual(first['session_id'], SID)
                self.assertEqual(set(first), {'event_id', 'session_id', 'provenance_verified', 'input_kind',
                                             'source', 'principal', 'text', 'created_at', 'turn_id'})
                self.assertEqual(ledger.list_events(SID, after_event_id=first['event_id']), [second])
                self.assertEqual(ledger.list_events(SID, limit=1), [first])
                self.assertEqual(ledger.list_events(SID, after_event_id='hin_unknown'), [])
                other = ledger.record(**dict(fields, session_id='00000000-0000-0000-0000-000000000000'))
                self.assertEqual(ledger.list_events(SID, after_event_id=other['event_id']), [])
                for changes in ({'source': 'bridge_api'}, {'source': 'feishu'}, {'provenance_verified': 1},
                                {'provenance_verified': False}, {'input_kind': 'system'}, {'principal': ''},
                                {'text': ' \n'}, {'session_id': 'bad'}, {'created_at': float('nan')}):
                    with self.subTest(changes=changes), self.assertRaises(ValueError):
                        ledger.record(**dict(fields, **changes))
                with self.assertRaises(ValueError):
                    ledger.list_events(SID, after_event_id='bad cursor')
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            finally:
                ledger.close()
            recovered = HumanInputLedger(path)
            try:
                self.assertEqual(recovered.list_events(SID), [first, second])
            finally:
                recovered.close()

    def test_ledger_rejects_symlinks_and_lazy_test_boards(self):
        import tempfile
        from tatai.core.human_inputs import HumanInputLedger, board_human_inputs
        self.assertIsNone(board_human_inputs(SimpleNamespace()))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'target'
            target.write_text('untouched')
            link = Path(directory) / 'link'
            link.symlink_to(target)
            with self.assertRaises(ValueError):
                HumanInputLedger(link)
            self.assertEqual(target.read_text(), 'untouched')
            board = SimpleNamespace(data_dir=directory)
            ledger = board_human_inputs(board)
            self.assertIs(board_human_inputs(board), ledger)
            ledger.close()

    def test_ledger_database_constraints_reject_nonhuman_rows(self):
        import sqlite3
        import tempfile
        from tatai.core.human_inputs import HumanInputLedger
        with tempfile.TemporaryDirectory() as directory:
            ledger = HumanInputLedger(Path(directory) / 'inputs.sqlite3')
            try:
                for verified, kind, source in ((0, 'human', 'board'), (1, 'system', 'board'), (1, 'human', 'bridge_api')):
                    with self.subTest(verified=verified, kind=kind, source=source), self.assertRaises(sqlite3.IntegrityError):
                        with ledger._db:
                            ledger._db.execute("""INSERT INTO human_inputs
                                (event_id, session_id, provenance_verified, input_kind, source, principal, text, created_at)
                                VALUES ('hin_invalid', ?, ?, ?, ?, 'browser:local', '确认', 1000)""",
                                (SID, verified, kind, source))
                self.assertEqual(ledger.list_events(SID), [])
            finally:
                ledger.close()
