"""Exercise the local reconciliation route and reply lifecycle wiring."""

from contextlib import closing
import http.client
import json
import unittest
from unittest.mock import patch

import test_board_http as board_http
import test_todo_sink_evaluator_service as sink_test

from tatai.web import auth

RECONCILE = '/api/todo-sink/reconcile'


class TodoSinkBoardWiringTest(unittest.TestCase):
    def test_reconcile_requires_local_auth_even_in_transition_mode(self):
        fixture = board_http.BoardHTTPTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        board = fixture.board
        remote = {
            auth.HEADER_CONNECTOR_TOKEN: board.connector_token,
            auth.HEADER_REMOTE_PRINCIPAL: auth.REMOTE_PRINCIPAL_VALUE,
            auth.HEADER_REMOTE_DEVICE_ID: 'A' * 43,
        }
        guest = {
            auth.HEADER_CONNECTOR_TOKEN: board.connector_token,
            auth.HEADER_REMOTE_PRINCIPAL: auth.SHARE_GUEST_PRINCIPAL_VALUE,
            auth.HEADER_SHARE_ID: board.share_store().create(
                board_http.SID, mode='chat', tool_policy='readonly',
            ).share_id_str,
        }

        def call(headers):
            with closing(http.client.HTTPConnection('127.0.0.1', fixture.port, timeout=3)) as connection:
                connection.request('POST', RECONCILE, headers=headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read())

        with patch.object(board_http.web_handler.BaseHandler, '_auth_enforce', return_value=False):
            self.assertEqual(call({})[0], 401)
            self.assertEqual(call(remote)[0], 403)
            self.assertEqual(call(guest)[0], 403)
            status, response = call({'X-Board-Token': board.token})
        self.assertEqual(status, 200)
        self.assertTrue(response['ok'])
        self.assertFalse(response['data']['enabled'])
        self.assertEqual(response['data']['disabled_reason'], 'config_missing')

    def test_user_reply_preserves_unsent_and_pushed_watching_todo(self):
        fixture = sink_test.TodoSinkTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.row('s')
        fixture.watches.return_value = [{'created_by_session_id': 's', 'status': 'active', 'created_at': fixture.now}]
        service = fixture.service
        service.notify_watch_changed('s', status='active')
        fixture.step(flush=False)
        service.notify_user_replied('s', occurred_at=fixture.now)
        fixture.step()
        self.assertEqual([event['trigger_reason'] for event in fixture.sent], ['async_watch'])

        service.notify_user_replied('s', occurred_at=fixture.now + 1)
        fixture.step(1)
        self.assertEqual(len(fixture.sent), 1)
        self.assertTrue(service.store.get_session_state('tower:mac:s')['pushed_active'])

        fixture.board.sessions['s']['needs_input'] = True
        service.notify_session_changed('s', reason='waiting_confirmation')
        fixture.step(2, flush=False)
        service.notify_user_replied('s', occurred_at=fixture.now + 3)
        fixture.step(3)
        self.assertEqual(fixture.sent[-1]['trigger_reason'], 'user_replied')
