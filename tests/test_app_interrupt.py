from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from app_questions import QuestionError
from app_controls import interrupt_app_turn, StaleTurnError
import server
from tatai.core import board as core_board
from tatai.web import handler as web_handler
from tatai.web.handlers import followups as followup_handlers


class Client:
    def __init__(self):
        self.state = {'turns': [{'turnId': 'turn-1', 'status': 'inProgress'}]}
        self.calls = []
        self.reply = {'result': {'ok': True, 'interruptedTurnId': 'turn-1'}}
        self.error = None

    def __enter__(self): return self
    def __exit__(self, *args): pass
    def discover_owner(self, sid): return 'app-owner'
    def snapshot(self, sid): raise AssertionError('Stop must not download full conversation history')
    def request(self, method, params, version):
        self.calls.append((method, params, version))
        if self.error: raise self.error
        return self.reply


class AppInterruptTest(unittest.TestCase):
    def test_stop_targets_app_owner_and_exact_turn_with_guarded_protocol(self):
        c = Client()
        result = interrupt_app_turn('session', 'turn-1', lambda: c)
        self.assertEqual(result['status'], 'interrupted')
        self.assertEqual(c.calls, [('thread-follower-interrupt-turn', {
            'conversationId': 'session', 'mode': 'user-stop', 'expectedTurnId': 'turn-1'}, 4)])

    def test_empty_turn_never_sends_stop(self):
        c = Client()
        with self.assertRaises(StaleTurnError):
            interrupt_app_turn('session', '', lambda: c)
        self.assertEqual(c.calls, [])

    def test_app_race_returning_no_interruption_is_not_success(self):
        c = Client(); c.reply['result']['interruptedTurnId'] = None
        with self.assertRaises(StaleTurnError):
            interrupt_app_turn('session', 'turn-1', lambda: c)
        self.assertEqual(len(c.calls), 1)

    def test_uncertain_response_does_not_retry_or_fall_back(self):
        c = Client(); c.error = TimeoutError('socket timeout')
        with self.assertRaisesRegex(QuestionError, '未确认'):
            interrupt_app_turn('session', 'turn-1', lambda: c)
        self.assertEqual(len(c.calls), 1)

    def handler(self, payload=None):
        h = web_handler.Handler.__new__(web_handler.Handler)
        h.read_browser_json = Mock(return_value=payload if payload is not None else {'turn_id': 'turn-1'})
        h.send_json = Mock()
        h.server = SimpleNamespace(lock=threading.Lock(), sessions={
            'session': {'turn_id': 'turn-1', 'status': 'running'}}, followups={})
        return h

    def test_http_native_task_now_calls_app_instead_of_501(self):
        h = self.handler()
        with patch.object(followup_handlers, 'interrupt_app_turn', return_value={'ok': True}) as stop:
            h.handle_interrupt('session')
        stop.assert_called_once_with('session', 'turn-1')
        self.assertEqual(h.send_json.call_args.args[0], 200)

    def test_http_old_page_or_stale_turn_cannot_stop_new_work(self):
        for payload in [{}, {'turn_id': 'old-turn'}]:
            h = self.handler(payload)
            with patch.object(followup_handlers, 'interrupt_app_turn') as stop:
                h.handle_interrupt('session')
            stop.assert_not_called()
            self.assertEqual(h.send_json.call_args.args[0], 409)

    def test_http_origin_check_remains_before_any_control(self):
        h = self.handler(); h.read_browser_json.side_effect = PermissionError()
        with patch.object(followup_handlers, 'interrupt_app_turn') as stop:
            h.handle_interrupt('session')
        stop.assert_not_called()
        self.assertEqual(h.send_json.call_args.args[0], 403)

    def test_http_connection_failure_is_not_reported_as_stopped(self):
        h = self.handler()
        with patch.object(followup_handlers, 'interrupt_app_turn', side_effect=QuestionError('断开')):
            h.handle_interrupt('session')
        self.assertEqual(h.send_json.call_args.args[0], 503)

    def test_native_start_updates_board_to_the_actual_new_turn(self):
        board = SimpleNamespace(lock=threading.Lock(), sessions={'session': {'turn_id': 'old'}},
                                followups={'session': {}})
        core_board.Board.update_followup(board, 'session', status='running', turn_id='new')
        self.assertEqual(board.sessions['session']['turn_id'], 'new')


if __name__ == '__main__': unittest.main()
