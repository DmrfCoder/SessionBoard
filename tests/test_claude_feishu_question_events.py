"""Question receipts precede live host release across board and Feishu channels."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import hook_bridge, hook_protocol
from tatai.hosts.claude.state import claude_waits
from tatai.hosts.antigravity.state import antigravity_waits
from tatai.integrations.feishu.service import FeishuService
from tatai.web.handlers import claude


QUESTIONS = [{'question': '选择方案', 'options': ['A', 'B']}]


class QuestionEventsTests(unittest.TestCase):
    def setUp(self):
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={}, update_followup=Mock())
        self.board.sessions['sid'] = {'provider': 'claude'}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('tatai.core.teams.record_user_question_confirmation'))
        self.stack.enter_context(patch.object(claude, '_clear_settled_followup'))
        self.stack.enter_context(patch('tatai.integrations.feishu.service._clear_settled_followup'))

    def ticket(self, provider='claude'):
        waits = claude_waits(self.board) if provider == 'claude' else antigravity_waits(self.board)
        return waits, waits.open('sid', 'question', 60, {'questions': QUESTIONS})

    def handler(self, ticket):
        obj = SimpleNamespace(server=self.board, send_json=Mock(), read_browser_json=lambda limit: {
            'question_id': ticket['id'], 'turn_id': ticket['id'], 'answers': {'q0': 'A'},
        })
        return obj

    def test_claude_board_receipt_precedes_release_and_duplicate_is_rejected(self):
        waits, ticket = self.ticket()
        entered, release = threading.Event(), threading.Event()
        calls = []
        failures = []
        def notify(board, sid, group, answers, **kw):
            self.assertIsNone(waits.poll(ticket['id'])['result'])
            self.assertFalse(board.lock._is_owned())
            calls.append(kw)
            entered.set()
            self.assertTrue(release.wait(2))
        first = self.handler(ticket)
        def run():
            try:
                claude.ClaudeHandlers.handle_claude_answer(first, 'sid')
            except BaseException as exc:
                failures.append(exc)
        with patch.object(hook_bridge, 'notify_question_answered', side_effect=notify):
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                second = self.handler(ticket)
                claude.ClaudeHandlers.handle_claude_answer(second, 'sid')
                self.assertEqual(second.send_json.call_args.args[0], 409)
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(calls, [dict(provider='claude', delivery_channel='live_ticket', source='board')])
        self.assertEqual(first.send_json.call_args.args[0], 200)
        self.assertEqual(waits.poll(ticket['id'])['result'], {'选择方案': 'A'})

    def test_claude_notification_exception_clears_claim(self):
        waits, ticket = self.ticket()
        with patch.object(hook_bridge, 'notify_question_answered', side_effect=RuntimeError('transport')):
            with self.assertRaises(RuntimeError):
                claude.ClaudeHandlers.handle_claude_answer(self.handler(ticket), 'sid')
        self.assertNotIn('resolving', waits.poll(ticket['id']))
        self.assertIsNone(waits.poll(ticket['id'])['result'])

    def test_claude_failed_resolve_clears_claim(self):
        waits, ticket = self.ticket()
        handler = self.handler(ticket)
        with patch.object(hook_bridge, 'notify_question_answered'), patch.object(waits, 'resolve', return_value=False):
            claude.ClaudeHandlers.handle_claude_answer(handler, 'sid')
        self.assertEqual(handler.send_json.call_args.args[0], 409)
        self.assertNotIn('resolving', waits.poll(ticket['id']))

    def test_feishu_live_receipts_precede_release_and_share_claim(self):
        service = FeishuService(self.board)
        for provider in ('claude', 'antigravity'):
            with self.subTest(provider=provider):
                waits, ticket = self.ticket(provider)
                record = dict(provider=provider, session_id='sid', ticket_id=ticket['id'])
                def notify(board, sid, group, answers, **kw):
                    self.assertFalse(board.lock._is_owned())
                    self.assertIsNone(waits.poll(ticket['id'])['result'])
                    self.assertEqual(group['id'], ticket['id'])
                    self.assertEqual(answers, {'q0': 'A'})
                    self.assertEqual(kw, dict(provider=provider, delivery_channel='live_ticket', source='feishu'))
                    self.assertFalse(service._submit_question_answers(record, {'选择方案': 'B'}))
                with patch.object(hook_bridge, 'notify_question_answered', side_effect=notify) as called:
                    self.assertTrue(service._submit_question_answers(record, {'选择方案': 'A'}))
                    self.assertFalse(service._submit_question_answers(record, {'选择方案': 'B'}))
                self.assertEqual(called.call_count, 1)

    def test_feishu_native_codex_receipt_follows_success_only(self):
        service = FeishuService(self.board)
        record = dict(provider='codex', source='codex_app', session_id='sid', ticket_id='native-q',
                      q_specs=[dict(qid='q0', orig_question='选择方案', options=['A', 'B'])])
        self.board.questions = SimpleNamespace(answer=Mock(return_value={'ok': True}))
        with patch.object(hook_bridge, 'notify_question_answered') as notify:
            self.assertTrue(service._submit_question_answers(record, {'q0': 'A'}))
            self.assertEqual(notify.call_args.kwargs, dict(provider='codex', delivery_channel='codex_app_native', source='feishu'))
            self.assertEqual(notify.call_args.args[2]['questions'][0]['question'], '选择方案')
            self.board.questions.answer.return_value = {'ok': False}
            self.assertFalse(service._submit_question_answers(record, {'q0': 'B'}))
            self.assertEqual(notify.call_count, 1)

    def test_feishu_codex_bridge_source_reaches_sync_and_async_events(self):
        service = FeishuService(self.board)
        for kind in ('sync', 'async'):
            with self.subTest(kind=kind):
                group = dict(kind=kind, id='bridge-q', turn_id='turn', questions=[dict(id='q0', **QUESTIONS[0])])
                class Bridge:
                    def pending_questions(self):
                        return [group]
                    def answer_question(self, payload, *, before_sync_reply=None):
                        if kind == 'sync':
                            before_sync_reply(group, payload['answers'])
                        return {'ok': True}
                self.board.followups['sid'] = {'bridge': Bridge()}
                with patch('tatai.integrations.feishu.service._is_bridge_with_questions', return_value=True), \
                     patch.object(hook_bridge, 'notify_question_answered') as notify:
                    self.assertTrue(service._submit_question_answers(
                        dict(provider='codex', session_id='sid', ticket_id='bridge-q'), {'q0': 'A'}))
                self.assertEqual(notify.call_count, 1)
                self.assertEqual(notify.call_args.kwargs['source'], 'feishu')
                self.assertEqual(notify.call_args.kwargs['delivery_channel'], 'app_server_' + kind)

    def test_claude_new_session_registers_final_prompt_before_runner_starts(self):
        from tatai.web import routes
        calls = []
        runner = Mock()
        def register(board, **kw):
            calls.append('register')
            self.assertEqual(kw['raw_text'], '原文')
            self.assertEqual(kw['delivered_prompt'], '包装后的原文')
            self.assertEqual(kw['provider'], 'claude')
            self.assertEqual(kw['request_id'], 'req-new')
        runner.start.side_effect = lambda: calls.append('start')
        obj = SimpleNamespace(server=self.board, send_json=Mock())
        with ExitStack() as stack:
            for target, name, value in [
                (claude, 'draft_images', []), (claude, 'resolve_launch_references', []),
                (claude, 'chat_folder', '/tmp/test-project'),
                (claude.claude_launch, 'is_trusted', True), (claude.session_hosts, 'register', 'new-sid'),
                (claude, 'adopt_draft_images', []), (claude, 'build_referenced_sessions_context', ('', [])),
                (claude, 'append_referenced_sessions_prompt', '原文'),
                (claude, 'worktree_deploy_prompt', '包装后的原文'),
                (claude, 'board_permissions', Mock()), (claude, 'board_approvals', Mock()),
                (claude.cli_turn_runner, 'validate_model_effort', None),
                (claude.cli_turn_runner, 'build_claude_command', []),
                (claude.cli_turn_runner, 'clean_cli_env', {}),
                (claude.cli_turn_runner, 'CliTurnRunner', runner),
                (claude, 'persist_observed', None), (routes, '_notify_board_changed', None),
            ]:
                stack.enter_context(patch.object(target, name, return_value=value))
            stack.enter_context(patch.object(routes, '_with_session_summary', side_effect=lambda obj, body: body))
            stack.enter_context(patch.object(hook_protocol, 'register_dispatch_intent', side_effect=register))
            claude.ClaudeHandlers.handle_create_claude_session(obj, dict(prompt='原文', chat=True, client_request_id='req-new'))
        self.assertEqual(calls, ['register', 'start'])
        self.assertEqual(obj.send_json.call_args.args[0], 201)


if __name__ == '__main__':
    unittest.main()
