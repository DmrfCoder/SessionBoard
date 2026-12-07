from contextlib import closing, suppress
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import archive_bridge, teams, worktree_integrator
from tatai.web import routes
from tatai.web.auth import Principal
from tatai.web.handler import Handler


SID = '11111111-2222-4333-8444-555555555555'
NATIVE_SID = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
TEAM_SID = '55555555-4444-4333-8222-111111111111'
TOKEN = 'binding-test-token'
UNBOUND = {'ok': True, 'bound': False, 'binding': None}
BOUND = {'ok': True, 'bound': True, 'binding': {'title': 'Tower 档案', 'url': 'https://example.test/archive'}}


class BindingTestCase(unittest.TestCase):
    def start_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def serve(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(close)
        return server

    def extension_server(self, respond):
        requests = []

        class ExtensionHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append((self.path, self.headers))
                status, headers, body = respond(self.path)
                raw = body if isinstance(body, bytes) else json.dumps(body).encode('utf-8')
                with suppress(BrokenPipeError, ConnectionResetError):
                    self.send_response(status)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

        server = self.serve(ExtensionHandler)
        return f'http://127.0.0.1:{server.server_port}', requests


class ArchiveBridgeBindingTest(BindingTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.token_file = self.directory / 'token'
        self.token_file.write_text(TOKEN, encoding='utf-8')
        self.start_patch(patch.dict(os.environ, {
            'TOWER_HOOK_EXTENSIONS_DIR': str(self.directory),
            'LARKAI_DATA_DIR': str(self.directory / 'legacy'),
            'LARKAI_BRIDGE_DISABLED': '',
        }))
        self.now = 100.0
        self.start_patch(patch.object(archive_bridge, 'monotonic', lambda: self.now))
        archive_bridge.clear_binding_cache()
        self.addCleanup(archive_bridge.clear_binding_cache)

    def manifest(self, backend, extension_id='binding-test', **overrides):
        config = {'v': 1, 'id': extension_id, 'backend_url': backend,
                  'token_file': self.token_file.name, 'capabilities': ['archive_bridge']}
        config.update(overrides)
        (self.directory / f'{extension_id}.json').write_text(json.dumps(config), encoding='utf-8')

    def test_priority_and_custom_route_with_authenticated_get(self):
        preferred, earlier = self.extension_server(lambda _: (200, {}, UNBOUND))
        backend, requests = self.extension_server(lambda _: (200, {}, BOUND))
        self.manifest(backend, priority=20, archive_bridge_paths={'binding': '/custom/binding?format=json'})
        self.manifest(preferred, 'preferred', priority=10)
        self.manifest(preferred, 'disabled', priority=0, enabled=False)
        self.manifest(preferred, 'policy-only', priority=0, capabilities=['hook_policy'])
        with patch.dict(os.environ, {'http_proxy': preferred, 'no_proxy': ''}):
            self.assertEqual(archive_bridge.fetch_session_binding(SID), BOUND['binding'])
        self.assertEqual([path for path, _ in earlier], [f'/api/internal/binding?session_id={SID}'])
        [(path, headers)] = requests
        self.assertEqual(path, f'/custom/binding?format=json&session_id={SID}')
        self.assertEqual(headers['X-Board-Token'], TOKEN)
        self.assertEqual(headers['X-Tower-Extension-Id'], 'binding-test')
        self.assertIsNone(headers['Origin'])

    def test_missing_token_and_disabled_bridge_do_not_request_or_return_cached_data(self):
        backend, requests = self.extension_server(lambda _: (200, {}, BOUND))
        self.manifest(backend)
        self.assertEqual(archive_bridge.fetch_session_binding(SID), BOUND['binding'])
        with patch.dict(os.environ, {'LARKAI_BRIDGE_DISABLED': 'yes'}):
            self.assertIsNone(archive_bridge.fetch_session_binding(SID))
        self.token_file.unlink()
        self.assertIsNone(archive_bridge.fetch_session_binding(SID))
        self.assertEqual(len(requests), 1)

    def test_non_loopback_and_invalid_route_are_rejected_before_http(self):
        backend, _ = self.extension_server(lambda _: (200, {}, BOUND))
        self.manifest(backend, archive_bridge_paths={'binding': '//example.test/internal/binding'})
        self.manifest('https://example.test', 'external')
        [legacy] = archive_bridge.hook_extensions()
        self.assertIsNone(legacy.id)
        extension = archive_bridge.HookExtension('external', 'external', 'https://example.test',
                                                 self.token_file, frozenset({'archive_bridge'}))
        with patch.object(archive_bridge.urllib_request, 'build_opener') as build_opener:
            self.assertIsNone(archive_bridge._get_json('/api/internal/binding', extension=extension))
            build_opener.assert_not_called()

    def test_redirect_does_not_forward_request(self):
        destination, redirected = self.extension_server(lambda _: (200, {}, BOUND))
        backend, requests = self.extension_server(lambda _: (302, {'Location': destination + '/capture'}, b''))
        self.manifest(backend)
        self.assertIsNone(archive_bridge.fetch_session_binding(SID))
        self.assertEqual(len(requests), 1)
        self.assertEqual(redirected, [])

    def test_binding_cleanup_and_response_limits(self):
        payload = {'binding': {'title': ' \x00Tower\n\t档案\u200b ' + '长' * 200, 'doc_url': ''}}
        backend, _ = self.extension_server(lambda _: (200, {}, payload))
        self.manifest(backend)
        for url, expected in (('javascript:alert(1)', None), ('file:///tmp/a', None),
                              ('https:///missing-host', None), ('https://example.test:bad/x', None),
                              ('https://example.test/archive', 'https://example.test/archive')):
            with self.subTest(url=url):
                payload['binding']['doc_url'] = url
                self.assertEqual(archive_bridge.fetch_session_binding(SID, use_cache=False),
                                 {'title': 'Tower 档案' + ' ' + '长' * 191, 'url': expected})
        payload['binding'] = {'title': '\u0000 \t\u200b', 'url': BOUND['binding']['url']}
        self.assertIsNone(archive_bridge.fetch_session_binding(SID, use_cache=False))
        payload['binding']['title'] = 'fallback URL'
        self.assertEqual(archive_bridge.fetch_session_binding(SID, use_cache=False)['url'], BOUND['binding']['url'])
        with patch.object(archive_bridge, '_MAX_RESPONSE_BYTES', 20):
            self.assertIsNone(archive_bridge.fetch_session_binding(SID, use_cache=False))

    def test_invalid_json_fails_open_and_later_candidate_can_bind(self):
        def respond(path):
            sid = parse_qs(urlsplit(path).query)['session_id'][0]
            return 200, {}, b'{bad json' if sid == SID else BOUND

        backend, requests = self.extension_server(respond)
        self.manifest(backend)
        self.assertIsNone(archive_bridge.fetch_session_binding(SID))
        self.assertEqual(archive_bridge.fetch_session_binding(SID, candidate_ids=(TEAM_SID,)), BOUND['binding'])
        self.assertEqual(len(requests), 3)

    def test_binding_and_miss_cache_ttls_and_clear(self):
        response = BOUND
        backend, requests = self.extension_server(lambda _: (200, {}, response))
        self.manifest(backend)
        binding = archive_bridge.fetch_session_binding(SID)
        self.assertEqual(binding, BOUND['binding'])
        binding['title'] = 'changed by caller'
        response = UNBOUND
        self.now += 9
        self.assertEqual(archive_bridge.fetch_session_binding(SID), BOUND['binding'])
        self.assertEqual(len(requests), 1)
        self.now += 1
        self.assertIsNone(archive_bridge.fetch_session_binding(SID))
        response = BOUND
        self.now += 2
        self.assertIsNone(archive_bridge.fetch_session_binding(SID))
        self.assertEqual(len(requests), 2)
        self.now += 1
        self.assertEqual(archive_bridge.fetch_session_binding(SID), BOUND['binding'])
        self.manifest(backend, archive_bridge_paths={'binding': '/other/binding'})
        self.assertEqual(archive_bridge.fetch_session_binding(SID), BOUND['binding'])
        self.assertTrue(requests[-1][0].startswith('/other/binding?'))
        archive_bridge.clear_binding_cache()
        self.assertEqual(archive_bridge.fetch_session_binding(SID), BOUND['binding'])
        self.assertEqual(len(requests), 5)

    def test_candidate_ids_are_ordered_encoded_unique_and_limited(self):
        backend, requests = self.extension_server(lambda _: (200, {}, UNBOUND))
        self.manifest(backend)
        candidates = (SID, ' first ', '', 'first', 'a&b', 'third', 'skipped')
        self.assertIsNone(archive_bridge.fetch_session_binding(SID, candidate_ids=candidates))
        self.assertEqual([parse_qs(urlsplit(path).query) for path, _ in requests],
                         [{'session_id': [sid]} for sid in (SID, 'first', 'a&b', 'third')])

    def test_binding_cache_evicts_the_least_recently_used_entry(self):
        backend, requests = self.extension_server(lambda _: (200, {}, UNBOUND))
        self.manifest(backend)
        with patch.object(archive_bridge, '_BINDING_CACHE_LIMIT', 2):
            for sid in (SID, NATIVE_SID, SID, TEAM_SID, SID, NATIVE_SID):
                self.assertIsNone(archive_bridge.fetch_session_binding(sid))
        self.assertEqual([parse_qs(urlsplit(path).query)['session_id'][0] for path, _ in requests],
                         [SID, NATIVE_SID, TEAM_SID, NATIVE_SID])

    def test_http_errors_back_off_per_backend_but_continue_other_extensions(self):
        for status in (404, 405, 500, 503):
            with self.subTest(status=status):
                backend, requests = self.extension_server(lambda _: (status, {}, {}))
                fallback, fallback_requests = self.extension_server(lambda _: (200, {}, BOUND))
                self.manifest(backend, priority=10)
                self.manifest(backend, 'same-backend', priority=11)
                self.manifest(fallback, 'fallback', priority=20)
                self.assertEqual(archive_bridge.fetch_session_binding(SID, candidate_ids=(TEAM_SID,)), BOUND['binding'])
                self.now += 14
                self.assertEqual(archive_bridge.fetch_session_binding(NATIVE_SID), BOUND['binding'])
                self.assertEqual(len(requests), 1)
                self.now += 1
                self.assertEqual(archive_bridge.fetch_session_binding(SID), BOUND['binding'])
                self.assertEqual(len(requests), 2)
                self.assertEqual(len(fallback_requests), 3)

    def test_timeout_fails_open_then_retries_at_backoff_deadline(self):
        release = threading.Event()

        def respond(_):
            release.wait(1)
            return 200, {}, BOUND

        backend, requests = self.extension_server(respond)
        self.addCleanup(release.set)
        self.manifest(backend)
        self.assertIsNone(archive_bridge.fetch_session_binding(SID, timeout=0.1))
        release.set()
        self.now += 14
        self.assertIsNone(archive_bridge.fetch_session_binding(SID))
        self.assertEqual(len(requests), 1)
        self.now += 1
        self.assertEqual(archive_bridge.fetch_session_binding(SID), BOUND['binding'])

    def test_connection_refused_backs_off_and_clear_allows_retries(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.manifest(f'http://127.0.0.1:{sock.getsockname()[1]}')
            with patch.object(archive_bridge, '_get_json_with_status', wraps=archive_bridge._get_json_with_status) as get:
                self.assertIsNone(archive_bridge.fetch_session_binding(SID))
                self.assertIsNone(archive_bridge.fetch_session_binding(TEAM_SID))
                self.assertEqual(get.call_count, 1)
                archive_bridge.clear_binding_cache()
                self.assertIsNone(archive_bridge.fetch_session_binding(SID))
                self.assertEqual(get.call_count, 2)


class ArchiveBindingRouteTest(BindingTestCase):
    def setUp(self):
        self.board = self.serve(Handler)
        self.board.auth = SimpleNamespace(enforce=True)
        self.board.token = TOKEN
        self.board.connector_token = 'binding-test-connector'
        self.board.lock = threading.Lock()
        self.board.sessions = {}
        self.integrator_row = self.start_patch(patch.object(worktree_integrator, 'integrator_row', return_value=None))
        self.has_history = self.start_patch(patch.object(teams, 'has_team_history', return_value=False))
        self.target = self.start_patch(patch.object(teams, 'resolve_single_model_target', return_value=None))

    def get_binding(self):
        with closing(http.client.HTTPConnection('127.0.0.1', self.board.server_port, timeout=2)) as conn:
            conn.request('GET', f'/api/sessions/{SID}/archive-binding', headers={'X-Board-Token': TOKEN})
            response = conn.getresponse()
            return response.status, json.load(response)

    def test_observed_session_looks_up_aliases_outside_board_lock(self):
        self.board.sessions[SID] = {'native_session_id': NATIVE_SID}
        self.target.return_value = TEAM_SID
        archive_bridge.clear_binding_cache()
        self.addCleanup(archive_bridge.clear_binding_cache)
        extension = archive_bridge.HookExtension('test', 'test', 'http://127.0.0.1:1', None,
                                                 frozenset({'archive_bridge'}))
        queried = []

        def get(_path, params, _timeout, **_kwargs):
            self.assertTrue(self.board.lock.acquire(blocking=False))
            self.board.lock.release()
            sid = params['session_id']
            queried.append(sid)
            return (BOUND if sid == bound_sid else UNBOUND), False

        with patch.object(archive_bridge, 'hook_extensions', return_value=[extension]), \
                patch.object(archive_bridge, '_read_token', return_value=TOKEN), \
                patch.object(archive_bridge, '_get_json_with_status', side_effect=get):
            for bound_sid, expected in ((TEAM_SID, [SID, TEAM_SID]),
                                        (NATIVE_SID, [SID, TEAM_SID, NATIVE_SID])):
                archive_bridge.clear_binding_cache()
                queried.clear()
                self.assertEqual(self.get_binding(), (200, BOUND))
                self.assertEqual(queried, expected)

    def test_unknown_and_synthetic_sessions_skip_the_bridge(self):
        with patch.object(archive_bridge, 'fetch_session_binding') as fetch:
            self.assertEqual(self.get_binding(), (404, {'error': 'task not observed'}))
            self.board.sessions[SID] = {'is_repo_integrator': True}
            self.assertEqual(self.get_binding(), (200, UNBOUND))
            del self.board.sessions[SID]
            self.integrator_row.return_value = {'session_id': SID}
            self.assertEqual(self.get_binding(), (200, UNBOUND))
            fetch.assert_not_called()

    def test_unobserved_session_with_team_history_returns_binding_state(self):
        self.has_history.return_value = True
        self.target.return_value = TEAM_SID
        with patch.object(archive_bridge, 'fetch_session_binding', return_value=None) as fetch:
            self.assertEqual(self.get_binding(), (200, UNBOUND))
            fetch.assert_called_once_with(SID, candidate_ids=(TEAM_SID,))

    def test_guest_denied_at_http_and_handler_boundaries(self):
        guest = Principal(kind='share_guest', authenticated=True, is_local=False, via='remote',
                          device_id=None, share_session_id=SID, share_mode='view')
        with patch.object(Handler, '_resolve_current_principal', return_value=(guest, None)), \
                patch.object(archive_bridge, 'fetch_session_binding') as fetch:
            status, body = self.get_binding()
            self.assertEqual((status, body['error']), (403, 'forbidden'))
            handler = SimpleNamespace(current_principal=lambda: guest, send_json=lambda *args: replies.append(args))
            replies = []
            routes.get_archive_binding(handler, None, None)
            self.assertEqual(replies, [(403, {'error': 'forbidden'})])
            fetch.assert_not_called()
