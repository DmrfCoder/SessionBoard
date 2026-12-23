from contextlib import closing, suppress
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tests.test_session_archive_binding import BindingTestCase, SID
from tatai.core import archive_bridge
from tatai.remote.forward import ForwardTimeouts
from tatai.web.auth import Principal
from tatai.web.handler import Handler
from tatai.web.handlers.peers import PeerHandlers


BASE = '/api/extensions/panels'
PAGE = BASE + '/example-panel/page'
RPC = BASE + '/example-panel/rpc'
PANEL = {'title': '示例面板', 'page_path': '/api/panel/page', 'api_prefix': '/api/actions/'}
OWNER_TOKEN = 'fixture-owner-token'
EXTENSION_TOKEN = 'fixture-loopback-extension-secret'
HTML = '<!DOCTYPE html><title>Example</title>'


class ExtensionPanelsTest(BindingTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.token_file = self.directory / 'token'
        self.token_file.write_text(EXTENSION_TOKEN, encoding='utf-8')
        self.start_patch(patch.dict(os.environ, {'TOWER_HOOK_EXTENSIONS_DIR': directory.name}))
        archive_bridge.clear_binding_cache()
        self.addCleanup(archive_bridge.clear_binding_cache)
        self.calls = []
        self.upstream = self.serve_upstream()
        self.url = f'http://127.0.0.1:{self.upstream.server_port}'
        self.manifest()
        self.board = self.serve(Handler)
        self.board.auth = SimpleNamespace(enforce=False)
        self.board.token = OWNER_TOKEN
        self.board.connector_token = 'fixture-connector-token'

    def manifest(self, **overrides):
        config = {'v': 1, 'id': 'example-panel', 'backend_url': self.url, 'token_file': 'token',
                  'capabilities': ['hook_policy', 'archive_bridge', 'ui_panel'], 'ui_panel': PANEL}
        config.update(overrides)
        (self.directory / 'test.json').write_text(json.dumps(config), encoding='utf-8')

    def serve_upstream(self):
        self.respond = lambda *_: (200, {}, {'html': HTML, 'version': 'v2', 'ignored': 'private'})
        calls = self.calls
        def reply(*args):
            return self.respond(*args)

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_panel(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                calls.append((self.command, self.path, self.headers, body))
                status, headers, response = reply(self.command, self.path, body)
                raw = response if isinstance(response, bytes) else json.dumps(response).encode('utf-8')
                with suppress(OSError):
                    self.send_response(status)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            do_GET = do_POST = handle_panel

        return self.serve(Upstream)

    def request(self, method, path, *, payload=None, authenticated=True, origin=None, raw=None,
                declared_length=None):
        headers = {'User-Agent': 'fixture-browser'}
        if authenticated:
            headers['X-Board-Token'] = OWNER_TOKEN
        if origin is not None:
            headers['Origin'] = origin
        if payload is not None or raw is not None:
            headers['Content-Type'] = 'application/json'
            raw = json.dumps(payload) if raw is None else raw
        if declared_length is not None:
            headers['Content-Length'] = str(declared_length)
        with closing(http.client.HTTPConnection('127.0.0.1', self.board.server_port, timeout=5)) as conn:
            conn.request(method, path, body=raw, headers=headers)
            response = conn.getresponse()
            return response.status, json.load(response)

    def rpc(self, **overrides):
        payload = {'method': 'GET', 'path': 'status', 'timeout_ms': 1000}
        payload.update(overrides)
        return self.request('POST', RPC, payload=payload)

    def test_manifest_validation_and_list(self):
        self.manifest(ui_panel={**PANEL, 'title': ' \x00示例面板\u200b '})
        self.assertEqual(self.request('GET', BASE), (200, {'ok': True, 'panels': [
            {'id': 'example-panel', 'title': '示例面板', 'icon': 'panel'},
        ]}))
        for change in (
            {'ui_panel': None}, {'id': '_bad'}, {'id': ' padded '}, {'id': 'a' * 65},
            *({'ui_panel': {**PANEL, key: value}} for key, value in (
                ('title', '\n '), ('title', 'x' * 41), ('icon', 'Bad'),
                ('page_path', '/panel?x=1'), ('page_path', '/api/../page'),
                ('api_prefix', '/other/'), ('api_prefix', '/api/actions'),
                ('api_prefix', '/api//actions/'), ('api_prefix', '/api/../'),
                ('api_prefix', '/api/%2e%2e/'),
            )),
        ):
            with self.subTest(change=change):
                self.manifest(**change)
                [extension] = archive_bridge.hook_extensions()
                self.assertIsNone(extension.ui_panel)
                self.assertEqual(extension.capabilities, frozenset({'hook_policy', 'archive_bridge'}))
                self.assertEqual(archive_bridge.list_ui_panels(), [])
        for change in ({'backend_url': 'https://example.test'}, {'token_file': 'missing'}, {'enabled': False},
                       {'capabilities': ['hook_policy']}):
            with self.subTest(change=change):
                self.manifest(**change)
                self.assertEqual(archive_bridge.list_ui_panels(), [])
                self.assertEqual(self.request('GET', PAGE)[0], 404)
        self.manifest()
        self.token_file.write_text('', encoding='utf-8')
        self.assertEqual(archive_bridge.list_ui_panels(), [])
        self.assertEqual(self.rpc()[0], 404)
        self.assertEqual(self.calls, [])

    def test_page_and_rpc_transport(self):
        with patch.dict(os.environ, {'http_proxy': 'http://127.0.0.1:1', 'no_proxy': ''}):
            status, page = self.request('GET', PAGE)
        self.assertEqual((status, page), (200, {
            'ok': True, 'id': 'example-panel', 'title': PANEL['title'], 'icon': 'panel',
            'html': HTML, 'version': 'v2',
        }))
        self.respond = lambda *_: (201, {}, ['result'])
        self.assertEqual(self.rpc(query={'q': '例 &+', 'page': '2'}, body={}),
                         (200, {'ok': True, 'status': 201, 'data': ['result']}))
        self.respond = lambda *_: (200, {}, {'done': True})
        self.assertEqual(self.rpc(method='POST', path='operation/run', body={'enabled': True}),
                         (200, {'ok': True, 'status': 200, 'data': {'done': True}}))
        self.assertEqual(self.rpc(method='POST')[0], 200)
        self.assertEqual([(method, urlsplit(path).path) for method, path, _, _ in self.calls], [
            ('GET', PANEL['page_path']), ('GET', '/api/actions/status'),
            ('POST', '/api/actions/operation/run'), ('POST', '/api/actions/status'),
        ])
        for _, _, headers, _ in self.calls:
            self.assertEqual(headers['X-Board-Token'], EXTENSION_TOKEN)
            self.assertEqual(headers['X-Tower-Extension-Id'], 'example-panel')
            self.assertIsNone(headers['Origin'])
        self.assertEqual(parse_qs(urlsplit(self.calls[1][1]).query), {'q': ['例 &+'], 'page': ['2']})
        self.assertEqual(self.calls[1][3], b'')
        self.assertEqual(json.loads(self.calls[2][3]), {'enabled': True})
        self.assertEqual(json.loads(self.calls[3][3]), {})

    def test_rpc_rejects_bad_arguments_before_contacting_extension(self):
        invalid = [{'path': path} for path in ('../x', 'x/..', 'a/./b', 'a//b', '/abs', 'x?y', 'x#y',
                                                '%2e%2e/x', 'x' * 257)]
        invalid += [{'query': query} for query in (
            [], {'a b': 'x'}, {'k' * 65: 'x'}, {'q': 1}, {'q': 'a\x00b'}, {'q': 'a\rb'}, {'q': 'a\nb'},
            {'q': 'x' * 1025}, {str(i): '' for i in range(17)},
        )]
        invalid += [{'method': 'PUT'}, {'method': []}, {'body': {'write': True}}, {'method': 'POST', 'body': []},
                    *({'timeout_ms': timeout} for timeout in (999, 120001, True, '1000'))]
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                self.assertEqual(self.rpc(**overrides)[0], 400)
        for raw in ('[]', '{'):
            self.assertEqual(self.request('POST', RPC, raw=raw)[0], 400)
        self.assertEqual(self.request('POST', RPC, raw='', declared_length=512 * 1024 + 1)[0], 400)
        self.assertEqual(self.calls, [])

    def test_http_errors_preserve_status_and_bound_the_body(self):
        for status in (400, 404, 503):
            self.respond = lambda *_, code=status: (code, {}, {'error': 'extension error', 'details': ['example']})
            self.assertEqual(self.rpc(), (200, {'ok': False, 'status': status,
                                               'data': {'error': 'extension error', 'details': ['example']},
                                               'error': 'extension error'}))
            self.assertEqual(self.request('GET', PAGE)[0], 502)
        for invalid in (b'<html>bad</html>', [], {'error': 'x' * (64 * 1024)}):
            self.respond = lambda *_, body=invalid: (500, {}, body)
            self.assertEqual(self.rpc(), (200, {'ok': False, 'status': 500, 'data': {}, 'error': 'HTTP 500'}))

    def test_redirects_invalid_payloads_and_credential_echo_fail_closed(self):
        self.respond = lambda *_: (302, {'Location': '/capture'}, b'')
        self.assertEqual(self.request('GET', PAGE)[0], 502)
        self.assertEqual(self.rpc(method='POST')[0], 502)
        self.assertEqual(len(self.calls), 2)
        for data in ({}, {'html': ' '}, {'html': 3}):
            self.respond = lambda *_, body=data: (200, {}, body)
            self.assertEqual(self.request('GET', PAGE)[0], 502)
        for data in (b'{', {'html': EXTENSION_TOKEN}, {'text': '\ud800'}):
            self.respond = lambda *_, body=data: (200, {}, body)
            status, response = self.rpc()
            self.assertEqual(status, 502)
            self.assertNotIn(EXTENSION_TOKEN, json.dumps(response))
        with patch.object(archive_bridge, '_MAX_PANEL_RESPONSE_BYTES', 10):
            self.respond = lambda *_: (200, {}, {'html': HTML})
            self.assertEqual(self.request('GET', PAGE)[0], 502)
            self.assertEqual(self.rpc()[0], 502)

    def test_timeout_and_connection_refused(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def wait_for_release(*_):
            release.wait(4)
            return 200, {}, {'html': HTML}

        self.respond = wait_for_release
        self.assertEqual(self.rpc()[0], 504)
        self.assertEqual(archive_bridge.fetch_extension_panel_page('example-panel', timeout=0.05).error_kind,
                         'timeout')
        release.set()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.manifest(backend_url=f'http://127.0.0.1:{sock.getsockname()[1]}')
        self.assertEqual(self.request('GET', PAGE)[0], 502)
        self.assertEqual(self.rpc()[0], 502)

    def test_strict_auth_guest_guards_and_browser_csrf(self):
        endpoints = [('GET', BASE), ('GET', PAGE), ('POST', RPC)]
        guest = Principal(kind='share_guest', authenticated=True, is_local=False, via='remote',
                          device_id=None, share_session_id=SID, share_mode='chat')
        for method, path in endpoints:
            self.assertEqual(self.request(method, path, authenticated=False)[0], 401)
            peer_path = '/api/peers/' + 'x' * 43 + path
            self.assertEqual(self.request(method, peer_path, authenticated=False)[0], 401)
            with patch.object(Handler, '_resolve_current_principal', return_value=(guest, None)):
                self.assertEqual(self.request(method, path)[0], 403)
        with patch.object(Handler, '_resolve_current_principal', return_value=(guest, None)), \
                patch('tatai.web.handler.authorize_request', return_value=None):
            for method, path in endpoints:
                self.assertEqual(self.request(method, path)[0], 403)
        browser = Principal(kind='browser', authenticated=True, is_local=True, via='local', device_id=None)
        with patch.object(Handler, '_resolve_current_principal', return_value=(browser, None)):
            payload = {'method': 'GET', 'path': 'status'}
            for origin in (None, 'https://example.test'):
                self.assertEqual(self.request('POST', RPC, payload=payload, origin=origin)[0], 403)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.request('POST', RPC, payload=payload,
                                          origin=f'http://127.0.0.1:{self.board.server_port}')[0], 200)

    def test_binding_navigation_and_cache_compatibility(self):
        binding = {'title': 'Example', 'item_id': 'bad/path', 'topic_id': 'node.1'}
        self.respond = lambda *_: (200, {}, {'binding': binding})
        legacy = {'title': 'Example', 'url': None}
        self.assertEqual(archive_bridge._normalize_binding({'binding': binding}), legacy)
        [extension] = archive_bridge.hook_extensions()
        direct = {**legacy, 'panel_id': 'example-panel', 'item_id': 'node.1'}
        self.assertEqual(archive_bridge.fetch_session_binding(SID), direct)
        self.assertEqual(archive_bridge._normalize_binding({'binding': {**binding, 'topic_id': 'x' * 129}}, extension),
                         legacy)
        self.assertEqual(archive_bridge._normalize_binding({'binding': {**binding, 'item_id': 'preferred'}},
                                                           extension)['item_id'], 'preferred')
        self.manifest(ui_panel=None)
        self.assertEqual(archive_bridge.fetch_session_binding(SID), legacy)

    def test_relay_and_peer_rpc_timeouts(self):
        self.assertEqual(ForwardTimeouts().header_for('POST', RPC), 120.0)
        self.assertEqual(ForwardTimeouts(header=121).header_for('POST', RPC), 121)
        self.assertEqual(ForwardTimeouts(header=0.1, slow_header=0.2).header_for('POST', RPC), 0.2)
        self.assertEqual(ForwardTimeouts().header_for('GET', PAGE), 30.0)
        hub = Mock()
        hub.proxy_http.return_value = (200, [], b'{}')
        peer = SimpleNamespace(_require_local_peer_admin=lambda: True, valid_write_origin=lambda: True,
                               path=RPC, headers={}, server=SimpleNamespace(peer_hub=lambda: hub),
                               send_bytes=Mock())
        PeerHandlers.handle_peer_proxy(peer, 'POST', 'fixture-peer', RPC)
        hub.proxy_http.assert_called_once_with('fixture-peer', 'POST', RPC, headers=[], body=b'', timeout=120.0)
