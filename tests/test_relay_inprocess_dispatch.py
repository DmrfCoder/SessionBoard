"""Keep the in-process request transport aligned with the socket handler."""
import gzip
import json
from pathlib import Path
import queue
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.remote.constants import ErrorCode
from tatai.remote.forward import LocalForwarder
from tatai.remote.share_store import ShareScope
from tatai.remote.wire import b64url_encode
from tatai.web import routes
from tatai.web.inprocess import ResponseTooLarge, dispatch_inprocess


TOKEN = 'test-connector-token'
PORT = 38573
SID = '11111111-2222-4333-8444-555555555555'
OTHER_SID = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
DEVICE = bytes(32)
PREFS = '/api/ui-preferences'


class InProcessDispatchTests(unittest.TestCase):
    def setUp(self):
        self.board = SimpleNamespace(server_port=PORT, token='test-board-token', connector_token=TOKEN,
                                     auth=SimpleNamespace(enforce=True))
        self.headers = [
            ('hOsT', f'{paths.HOST}:{PORT}'), ('X-Tatai-Principal', 'remote-device'),
            ('X-Tatai-Device-Id', b64url_encode(DEVICE)), ('X-Tatai-Connector-Token', TOKEN),
        ]
        self.payload = {'computer_order': ['x' * 2048]}
        self.load = self.enterContext(patch.object(routes, 'load_ui_preferences', return_value=self.payload))

    def dispatch(self, method, target=PREFS, headers=(), body=b'', **opts):
        return dispatch_inprocess(self.board, method, target, [*self.headers, *headers], body, **opts)

    def test_native_get_gzip_etag_and_head(self):
        get = self.dispatch('GET', headers=[('Accept-Encoding', 'gzip')])
        self.assertEqual(get.status, 200)
        self.assertEqual(get.headers['Content-Encoding'], 'gzip')
        self.assertEqual(json.loads(gzip.decompress(get.body)), self.payload)
        tag = get.headers['ETag']
        cached = self.dispatch('GET', headers=[('If-None-Match', tag)])
        self.assertEqual((cached.status, cached.headers['ETag'], cached.body), (304, tag, b''))
        head = self.dispatch('HEAD', headers=[('Accept-Encoding', 'gzip')])
        self.assertEqual((head.status, head.body), (200, b''))
        self.assertEqual(head.headers['Content-Length'], get.headers['Content-Length'])
        with self.assertRaises(ResponseTooLarge):
            self.dispatch('GET', max_response_bytes=64)

    def test_native_write_auth_origin_and_host(self):
        body = b'{"computer_order":[]}'
        headers = [('Content-Type', 'application/json'), ('Content-Length', str(len(body)))]
        with patch.object(routes, 'save_ui_preferences', return_value=True) as save:
            self.assertEqual(self.dispatch('POST', headers=headers, body=body).status, 200)
            self.assertEqual(self.dispatch('POST', headers=[*headers, ('Origin', 'https://example.invalid')],
                                           body=body).status, 403)
            self.assertEqual(self.dispatch('POST', headers=[*headers, ('X-Tatai-Connector-Token', TOKEN)],
                                           body=body).status, 403)
            save.assert_called_once_with(self.board, computer_order=[])
        self.headers[0] = ('Host', 'invalid.example')
        denied = self.dispatch('GET')
        self.assertEqual(denied.status, 403)
        self.assertIn(b'403', denied.body)

    def test_guest_scope_is_checked_by_handler(self):
        share = ShareScope(b'\x01' * 16, SID, 'read', 'readonly', 'Visitor')
        active = Mock(return_value=share)
        self.board.share_store = lambda: SimpleNamespace(get_active_by_id_str=active)
        with (
            patch.object(routes, '_session_question_sources', return_value=((), {})),
            patch.object(routes, '_session_questions', return_value={'pending': []}) as questions,
        ):
            path = f'/api/sessions/{OTHER_SID}/questions'
            self.assertEqual(self.dispatch('GET', path).status, 200)
            guest_headers = [self.headers[0], self.headers[-1], ('X-Tatai-Principal', 'share-guest'),
                             ('X-Tatai-Share-Id', share.share_id_str)]
            allowed = dispatch_inprocess(self.board, 'GET', f'/api/sessions/{SID}/questions', guest_headers, b'')
            self.assertEqual(allowed.status, 200)
            self.assertEqual(dispatch_inprocess(self.board, 'GET', path, guest_headers, b'').status, 403)
            active.return_value = None
            self.assertEqual(dispatch_inprocess(self.board, 'GET', f'/api/sessions/{SID}/questions',
                                                guest_headers, b'').status, 403)
            self.assertEqual(questions.call_count, 2)


class InProcessForwarderTests(unittest.TestCase):
    def setUp(self):
        self.connector = Mock()
        self.connector.pending_bytes.return_value = 0
        self.connector.respond.return_value = True
        self.connector.send_body.return_value = True
        self.callbacks = queue.Queue()
        self.board = SimpleNamespace(server_port=PORT, token='test-board-token', connector_token=TOKEN,
                                     auth=SimpleNamespace(enforce=True))
        self.forwarder = LocalForwarder(lambda: self.connector, self.callbacks.put, dict, paths.HOST, PORT,
                                       TOKEN, local_server=self.board, worker_pool_size=8)
        self.addCleanup(self.forwarder.shutdown)

    def request(self, stream_id, path=PREFS, method='GET', length=0, headers=()):
        self.forwarder.on_request(SimpleNamespace(conn_id=1, stream_id=stream_id, method=method, path=path,
                                                  headers=headers, device_id=DEVICE, body_length=length, version=2))

    def pump_until(self, done):
        end = time.monotonic() + 5
        while not done():
            run = self.callbacks.get(timeout=max(.001, end - time.monotonic()))
            run()
            self.forwarder.update_backpressure()

    def test_fifty_requests_reuse_eight_workers_and_no_loopback(self):
        occupied = threading.Barrier(9, timeout=5)
        release = threading.Event()
        workers = set()
        lock = threading.Lock()

        def load(*args, **kwargs):
            worker = threading.current_thread()
            with lock:
                first_call = worker not in workers
                workers.add(worker)
            if first_call:
                occupied.wait()
                release.wait(5)
            return {'computer_order': []}

        with (
            patch.object(routes, 'load_ui_preferences', side_effect=load),
            patch('tatai.remote.forward.http.client.HTTPConnection', side_effect=AssertionError('loopback')),
        ):
            try:
                for stream_id in range(1, 51):
                    self.request(stream_id)
                occupied.wait()
            finally:
                release.set()
            self.pump_until(lambda: self.forwarder.completed == 50)

        self.assertEqual(len(workers), 8)
        self.assertTrue(all(worker.name.startswith('tatai-relay-pool') for worker in workers))
        self.assertEqual(self.connector.respond.call_count, 50)
        self.assertTrue(all(item.args[2] == 200 for item in self.connector.respond.call_args_list))
        self.assertEqual(self.connector.send_body.call_count, 50)
        metrics = self.forwarder.route_metrics()
        self.assertEqual((metrics['in_process'], metrics['loopback'], metrics['pool_workers']), (50, 0, 8))
        counters = metrics['routes']['ui_preferences']
        self.assertEqual((counters['count'], counters['errors']), (50, 0))
        self.assertGreaterEqual(counters['total_ms'], counters['max_ms'])
        counters['count'] = 0
        self.assertEqual(self.forwarder.route_metrics()['routes']['ui_preferences']['count'], 50)

    def test_sse_uses_dedicated_worker_and_file_paths_remain_streamed(self):
        started = threading.Event()
        release = threading.Event()
        names = []

        def stream(exchange):
            names.append(threading.current_thread().name)
            started.set()
            release.wait(5)
            self.forwarder._posted_finish(exchange)

        with (
            patch.object(self.forwarder, '_work', side_effect=stream),
            patch.object(routes, 'load_ui_preferences', return_value={'computer_order': []}),
        ):
            try:
                self.request(1, '/api/events')
                self.assertTrue(started.wait(5))
                self.request(2)
                self.pump_until(lambda: self.forwarder.completed == 1)
                self.assertEqual(names, ['tatai-relay-forward'])
                self.assertEqual(self.forwarder.route_metrics()['loopback'], 1)
                self.assertEqual(self.forwarder.route_metrics()['in_process'], 1)
            finally:
                release.set()
            self.pump_until(lambda: self.forwarder.completed == 2)
        for path in (f'/api/sessions/{SID}/file-raw', f'/api/sessions/{SID}/uploads',
                     f'/api/drafts/{SID}/uploads', '/api/peers/agent/api/events'):
            self.assertFalse(self.forwarder._can_dispatch_inprocess(SimpleNamespace(target=path, body_length=0)))
        self.assertFalse(self.forwarder._can_dispatch_inprocess(
            SimpleNamespace(target=PREFS, body_length=2 * 1024 * 1024 + 1),
        ))

    def test_cancel_stops_running_response_and_queued_requests(self):
        self.forwarder.shutdown()
        self.forwarder = LocalForwarder(lambda: self.connector, self.callbacks.put, dict, paths.HOST, PORT,
                                       TOKEN, local_server=self.board, worker_pool_size=1)
        self.addCleanup(self.forwarder.shutdown)
        running, release = threading.Event(), threading.Event()

        def load(*args, **kwargs):
            running.set()
            release.wait(5)
            return {'computer_order': []}

        with patch.object(routes, 'load_ui_preferences', side_effect=load) as handler:
            try:
                self.request(1)
                self.assertTrue(running.wait(5))
                self.request(2)
                self.forwarder.on_cancel(1, 1)
                self.forwarder.on_cancel(1, 2)
            finally:
                release.set()
            self.pump_until(lambda: self.forwarder.completed == 2)
            handler.assert_called_once()
        self.connector.respond.assert_not_called()
        self.connector.send_body.assert_not_called()

    def test_write_body_returns_credit_and_overflow_cancels(self):
        body = b'{"computer_order":[]}'
        with (
            patch.object(routes, 'load_ui_preferences', return_value={'computer_order': []}),
            patch.object(routes, 'save_ui_preferences', return_value=True) as save,
        ):
            self.request(1, method='POST', length=len(body), headers=[('content-type', 'application/json')])
            for chunk in (body[:5], body[5:]):
                self.forwarder.on_data(SimpleNamespace(conn_id=1, stream_id=1, data=chunk))
            self.pump_until(lambda: self.forwarder.completed == 1)
            save.assert_called_once_with(self.board, computer_order=[])
        self.assertEqual([item.args[2] for item in self.connector.ack.call_args_list], [5, len(body) - 5])

        with (
            patch.object(routes, 'load_ui_preferences', return_value={'computer_order': ['x' * 100]}),
            patch('tatai.remote.forward.MAX_RESPONSE_BODY', 10),
        ):
            self.request(2)
            self.pump_until(lambda: self.forwarder.completed == 2)
        self.connector.cancel_stream.assert_called_once_with(1, 2, ErrorCode.MESSAGE_TOO_LARGE)

    def test_header_deadline_discards_late_results(self):
        started, release = threading.Event(), threading.Event()

        def load(*args, **kwargs):
            started.set()
            release.wait(5)
            return {'computer_order': []}

        with patch.object(routes, 'load_ui_preferences', side_effect=load):
            try:
                self.request(1)
                self.assertTrue(started.wait(5))
                self.forwarder._exchanges[(1, 1)].header_deadline = time.monotonic() - 1
                self.forwarder.update_backpressure()
            finally:
                release.set()
            self.pump_until(lambda: self.forwarder.completed == 1)
        self.assertEqual(self.connector.respond.call_count, 1)
        self.assertEqual(self.connector.respond.call_args.args[2], 504)
