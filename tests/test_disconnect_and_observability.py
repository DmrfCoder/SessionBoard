"""Exercise HTTP disconnect handling, workflow lock scope and safe relay diagnostics."""
from contextlib import ExitStack, redirect_stderr
import gzip
import http.client
from http.server import BaseHTTPRequestHandler
import io
from pathlib import Path
import queue
import socket
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core.board import Board
from tatai.remote import agent, forward
from tatai.remote.service import RelayService
from tatai.remote.constants import ErrorCode
from tatai.web.handler import BaseHandler
from tatai.web.handlers import workflow


class ClientDisconnectTests(unittest.TestCase):
    def setUp(self):
        self.board = Board(('127.0.0.1', 0), BaseHandler)
        self.addCleanup(self.board.server_close)
        self.handler = BaseHandler.__new__(BaseHandler)
        self.handler.server = self.board
        self.handler.command = 'GET'
        self.handler.send_response = Mock()
        self.handler.send_header = Mock()
        self.handler.end_headers = Mock()
        self.handler.wfile = Mock()

    def test_writes_and_server_fallback_count_disconnects_without_traceback(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertNoLogs('tatai.core.board'):
            for count, error in enumerate((BrokenPipeError, ConnectionResetError, ConnectionAbortedError), 1):
                with self.subTest(error=error):
                    self.handler.close_connection = False
                    self.handler.wfile.write.side_effect = error
                    self.handler.send_bytes(200, b'ok', 'text/plain')
                    self.assertTrue(self.handler.close_connection)
                    self.assertEqual(self.board._client_disconnect_count, 2 * count - 1)
                    try:
                        raise error('client closed')
                    except error:
                        self.board.handle_error(None, ('127.0.0.1', 0))
                    self.assertEqual(self.board._client_disconnect_count, 2 * count)
        self.assertEqual(stderr.getvalue(), '')

    def test_304_and_request_loop_count_disconnects(self):
        self.handler.close_connection = False
        self.handler.end_headers.side_effect = BrokenPipeError
        self.handler._send_not_modified('"tag"', 'no-cache', {})
        self.assertTrue(self.handler.close_connection)
        self.assertEqual(self.board._client_disconnect_count, 1)

        self.handler.close_connection = False
        with patch.object(BaseHTTPRequestHandler, 'handle_one_request', side_effect=ConnectionResetError):
            self.handler.handle_one_request()
        self.assertTrue(self.handler.close_connection)
        self.assertEqual(self.board._client_disconnect_count, 2)

    def test_unexpected_errors_propagate_and_get_logged_with_timestamp(self):
        self.handler.end_headers.side_effect = OSError('unexpected write failure')
        with self.assertRaisesRegex(OSError, 'unexpected write failure'):
            self.handler.send_bytes(200, b'ok', 'text/plain')
        with self.assertLogs('tatai.core.board', 'ERROR') as logged:
            try:
                raise RuntimeError('server failure')
            except RuntimeError:
                self.board.handle_error(None, ('127.0.0.1', 0))
        self.assertRegex(logged.records[0].getMessage(), r'event=http_request_error at=\d{4}-\d{2}-\d{2}T')
        self.assertIs(logged.records[0].exc_info[0], RuntimeError)
        self.assertEqual(self.board._client_disconnect_count, 0)


class NonReentrantLockProbe:
    held = False

    def __enter__(self):
        if self.held:
            raise AssertionError('board.lock was reacquired')
        self.held = True

    def __exit__(self, *exc):
        self.held = False


class WorkflowStatusLockTests(unittest.TestCase):
    def test_alias_team_target_and_pending_receipt_queries_run_outside_board_lock(self):
        request_id = 'pending-delivery'
        delivery_id = workflow._delivery_id(request_id)
        board = SimpleNamespace(
            lock=NonReentrantLockProbe(),
            sessions={'worker': {'native_session_id': 'alias'}, 'root': {'status': 'completed', 'cwd': '/workspace'}},
            followups={'root': {'client_request_id': delivery_id, 'status': 'waiting_relay'}},
        )
        handler = Mock(server=board, client_address=('127.0.0.1', 0), valid_local_tool=Mock(return_value=True),
                       path=f'/internal/workflow/session-status?session_id=alias&request_id={request_id}')

        def outside(result):
            def checked(*args, **kwargs):
                self.assertFalse(board.lock.held)
                return result
            return checked

        real_busy = workflow.session_busy

        def busy(locked_board, sid):
            self.assertTrue(board.lock.held)
            return real_busy(locked_board, sid)

        with ExitStack() as stack:
            probes = {}
            for module, name, result in (
                (workflow.session_hosts, 'owner', {'provider': 'claude'}),
                (workflow.cli_continuations, 'root_for_child', 'continued'),
                (workflow.teams, 'root_for_worker_session', 'root'),
                (workflow.teams, 'is_team_session', True),
                (workflow.teams, 'get_team_session', {'config': {}, 'state': {'status': 'idle'}}),
                (workflow.teams, 'resolve_single_model_target', 'single-target'),
                (workflow.followup_outbox, 'request_status', {'status': 'queued', 'landed': False}),
            ):
                probes[name] = stack.enter_context(patch.object(module, name, side_effect=outside(result)))
            stack.enter_context(patch.object(workflow, 'session_busy', side_effect=busy))
            workflow.session_status(handler, '', None)
        self.assertEqual([call.args for call in probes['owner'].call_args_list], [('worker',), ('root',)])
        probes['root_for_child'].assert_called_once_with('worker', 'claude')
        probes['root_for_worker_session'].assert_called_once_with('continued')
        probes['is_team_session'].assert_called_once_with('root')
        probes['get_team_session'].assert_called_once_with('root', copy_result=False)
        probes['resolve_single_model_target'].assert_called_once_with('worker')
        probes['request_status'].assert_called_once_with('root', delivery_id)
        handler.send_json.assert_called_once_with(200, {
            'exists': True, 'session_id': 'root', 'provider': 'claude', 'native_session_id': 'root',
            'cwd': '/workspace', 'status': 'completed', 'busy': True, 'team_enabled': True,
            'team_status': 'idle', 'team_root_session_id': 'root',
            'request': {'status': 'waiting_relay', 'landed': False, 'client_request_id': delivery_id},
        })


class RelayDiagnosticsTests(unittest.TestCase):
    def exchange(self, *, body=b'', status=200, encoding=None, request_body=b'', elapsed=0,
                 cancel=False, event_stream=False, declared_length=None, connect_error=None,
                 header_error=None, body_error=None, upload_missing=False):
        connector = Mock()
        connector.respond.return_value = True
        connector.send_body.return_value = True
        connector.pending_bytes.return_value = 0
        posted = queue.Queue()
        relay = forward.LocalForwarder(lambda: connector, posted.put, dict, '127.0.0.1', 0, 'private-token')
        method, target = 'GET', '/api/folders?path=%2Fprivate-query'
        if event_stream:
            target = '/api/events'
        elif request_body:
            method, target = 'POST', '/api/sessions/0f8fad5b-d9cb-469f-a165-70867728950e/followup'
        event = SimpleNamespace(conn_id=1, stream_id=1, device_id=b'relay-device', method=method, path=target,
                                version=2, headers=[('content-type', 'application/json')] if request_body else [],
                                body_length=len(request_body))
        if cancel:
            def cancel_on_response(*args):
                if cancel == 'conn_ended':
                    relay.on_connection_ended(event.conn_id)
                elif cancel == 'shutdown':
                    relay.abort_all()
                else:
                    relay.on_cancel(event.conn_id, event.stream_id)
                return True
            connector.respond.side_effect = cancel_on_response

        size = len(body) if declared_length is None else declared_length
        content_type = 'text/event-stream' if event_stream else 'application/json'
        head = f'HTTP/1.1 {status} Reply\r\nContent-Length: {size}\r\nContent-Type: {content_type}\r\n'
        if encoding:
            head += f'Content-Encoding: {encoding}\r\n'
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(head.encode() + b'\r\n' + body)
        response = http.client.HTTPResponse(sock)
        response.begin()
        connection = Mock(sock=sock)
        connection.getresponse.return_value = response
        connection.connect.side_effect = connect_error
        connection.getresponse.side_effect = header_error
        if body_error:
            response.read1 = Mock(side_effect=body_error)
        relay.timeouts.upload_idle = 0.01
        with patch.object(forward.http.client, 'HTTPConnection', return_value=connection), \
                self.assertLogs(forward.LOG, 'INFO') as logs:
            relay.on_request(event)
            relay._exchanges[(event.conn_id, event.stream_id)].started -= elapsed
            if request_body and not upload_missing:
                relay.on_data(SimpleNamespace(conn_id=event.conn_id, stream_id=event.stream_id, data=request_body))
            while not relay.completed:
                posted.get(timeout=3)()
        self.assertEqual(relay.active, 0)
        self.assertTrue(any(record.msg.startswith('remote request:') for record in logs.records))
        for private in (target, 'private-query', 'private-prompt', 'private-token', 'private-response', 'private-encoding'):
            self.assertNotIn(private, '\n'.join(logs.output))
        warnings = [record.getMessage() for record in logs.records if record.levelname == 'WARNING']
        return connector, warnings

    def test_slow_large_and_5xx_responses_emit_sanitized_warnings(self):
        for options, expected in (
            ({'body': gzip.compress(b'private-response'), 'encoding': 'GZip', 'elapsed': 1,
              'request_body': b'{"prompt":"private-prompt"}'}, ('method=POST', 'status=200', 'encoding=gzip', 'route=session_followup', 'conn=1 stream=1')),
            ({'body': b'x' * (256 * 1024), 'encoding': 'private-encoding'}, ('status=200', 'out=262144', 'encoding=identity')),
            ({'status': 500}, ('status=500', 'out=0', 'encoding=identity')),
        ):
            with self.subTest(expected=expected):
                _, warnings = self.exchange(**options)
                self.assertEqual(len(warnings), 1)
                for item in (*expected, 'aborted=false', 'ms=', 'device='):
                    self.assertIn(item, warnings[0])

    def test_cancel_and_truncated_body_warn_but_normal_or_sse_responses_do_not(self):
        _, warnings = self.exchange(body=b'private-response', cancel=True)
        self.assertEqual(len(warnings), 1)
        self.assertIn('aborted=true', warnings[0])
        self.assertIn('route=folders conn=1 stream=1 abort_reason=client_cancel', warnings[0])
        connector, warnings = self.exchange(body=b'private-response', declared_length=100)
        connector.cancel_stream.assert_called_once_with(1, 1, ErrorCode.INTERNAL_ERROR)
        self.assertIn('abort_reason=local_error', warnings[0])
        self.assertEqual(len(warnings), 1)
        self.assertIn('aborted=true', warnings[0])
        self.assertEqual(self.exchange(body=b'{}')[1], [])
        self.assertEqual(self.exchange(body=b'event: ping\n\n', elapsed=10, event_stream=True, cancel=True)[1], [])


    def test_timeout_transport_shutdown_and_size_have_distinct_reasons(self):
        cases = (
            ({'connect_error': OSError('private-query')}, 'local_connect_error'),
            ({'header_error': socket.timeout('private-query')}, 'header_timeout'),
            ({'body': b'x', 'body_error': socket.timeout('private-query')}, 'body_timeout'),
            ({'request_body': b'{}', 'upload_missing': True}, 'upload_timeout'),
            ({'body': b'x', 'cancel': 'conn_ended'}, 'conn_ended'),
            ({'body': b'x', 'cancel': 'shutdown'}, 'shutdown'),
            ({'body': b'xx'}, 'too_large'),
        )
        for options, reason in cases:
            with self.subTest(reason=reason), patch.object(forward, 'MAX_RESPONSE_BODY', 1):
                _, warnings = self.exchange(**options)
                self.assertEqual(len(warnings), 1)
                self.assertIn('abort_reason=' + reason, warnings[0])

    def test_connector_logs_lifecycle_without_full_device_or_share_identity(self):
        svc = RelayService.__new__(RelayService)
        svc._forwarder = Mock()
        svc._registry = Mock()
        svc._notify = Mock()
        svc._sessions = {}
        svc._share_sessions = {}
        device = b'device-identity-private'
        share = SimpleNamespace(share_id_str='public00private-share-details')
        with self.assertLogs('tatai.remote.service', 'INFO') as logged:
            svc._on_events([
                agent.SessionOpened(12, device),
                agent.ShareSessionOpened(13, share),
                agent.ConnectionEnded(12, device, ErrorCode.TIMEOUT, True),
                agent.ConnectionEnded(13, None, ErrorCode.SHUTDOWN, False),
                agent.LinkFailed(ErrorCode.SHUTDOWN),
            ])
        lines = '\n'.join(logged.output)
        self.assertIn('conn=12 device=', lines)
        self.assertIn('conn=13 device=share:public00', lines)
        self.assertIn('reason=timeout by_peer=True', lines)
        self.assertIn('relay link failed: code=', lines)
        self.assertNotIn('private-share-details', lines)
        self.assertNotIn(forward.b64url_encode(device), lines)
