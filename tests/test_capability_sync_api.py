import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core.board import Board
from tatai.remote import routes
from tatai.web.auth import Principal
from tatai.web.handler import Handler
from tatai.web.handlers.capability_sync import _POSTS


_PREFIX = '/api/capability-sync/'
_HANDLER_MODULE = 'tatai.web.handlers.capability_sync'
_READS = ('status', 'devices', 'assets', 'history')
_SID = '0f8fad5b-d9cb-469f-a165-70867728950e'


class _AuthenticatedHandler(Handler):
    def _resolve_current_principal(self):
        kind = self.headers.get('X-Test-Principal', 'legacy')
        return Principal(kind=kind, is_local=kind in ('browser', 'local_tool', 'legacy'),
                         via='local', device_id=None, authenticated=kind != 'legacy',
                         share_session_id=_SID, share_mode='chat'), None

    def _auth_enforce(self):
        return False


class CapabilitySyncHTTPTests(unittest.TestCase):
    def test_quarantine_waiver_requires_boolean_and_passes_explicit_consent(self):
        path = 'quarantine/resolve'
        for payload in (
            {'name': 'demo', 'scope': 'company', 'allow_heuristic_waiver': True},
            {'name': 'demo', 'action': {'scope': 'company', 'allow_heuristic_waiver': True}},
            {'name': 'demo', 'action': {'scope': 'company'}, 'allow_heuristic_waiver': True},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.request('POST', path, payload)[0], 200)
                self.service.resolve_quarantine.assert_called_with(
                    'demo', {'scope': 'company', 'allow_heuristic_waiver': True})
        for value in ('true', 1, None):
            self.assertEqual(self.request('POST', path, {
                'name': 'demo', 'scope': 'company', 'allow_heuristic_waiver': value,
            })[0], 400)
            self.assertEqual(self.request('POST', path, {
                'name': 'demo', 'action': {'scope': 'company', 'allow_heuristic_waiver': value},
            })[0], 400)

    def setUp(self):
        self.service = Mock()
        for name in ('get_status', 'get_devices', 'get_assets', 'update_config', 'probe_repo',
                     'init_preview', 'init_apply', 'sync_now', 'dedup_now', 'create_skill',
                     'resolve_quarantine', 'resolve_conflict', 'reconcile_clis', 'rollback', 'uninstall'):
            getattr(self.service, name).return_value = {'ok': True, 'called': name}
        self.service.list_history.return_value = [{'commit': 'a' * 40}]
        self.enterContext(patch(f'{_HANDLER_MODULE}.board_capability_sync', return_value=self.service))
        self.server = ThreadingHTTPServer((paths.HOST, 0), _AuthenticatedHandler)
        self.server._capability_sync_lock = threading.RLock()
        self.server.start_capability_sync = Mock()
        worker = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02},
                                  daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f'http://{paths.HOST}:{self.server.server_port}'

    def request(self, method, endpoint, data=None, *, principal='browser', origin='local', raw=None,
                declared_length=None):
        headers = {'X-Test-Principal': principal}
        if origin is not None:
            headers['Origin'] = self.origin if origin == 'local' else origin
        if data is not None or raw is not None:
            headers['Content-Type'] = 'application/json'
        if declared_length is not None:
            headers['Content-Length'] = str(declared_length)
        conn = http.client.HTTPConnection(paths.HOST, self.server.server_port, timeout=5)
        try:
            conn.request(method, _PREFIX + endpoint, json.dumps(data) if raw is None and data is not None else raw,
                         headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_remote_device_complete_read_routes(self):
        for route in _READS[:-1]:
            status, body = self.request('GET', route, principal='remote_device', origin=None)
            self.assertEqual((status, body['called']), (200, 'get_' + route))
        status, body = self.request('GET', 'history?scope=personal&limit=100',
                                    principal='remote_device', origin=None)
        self.assertEqual(status, 200)
        self.assertEqual(body['scope'], 'personal')
        self.service.list_history.assert_called_once_with('personal', limit=100)
        status, body = self.request('GET', 'history', principal='remote_device', origin=None)
        self.assertEqual(status, 200)
        self.assertEqual(set(body['history']), {'company', 'personal'})

    def test_complete_write_routes_and_arguments(self):
        cases = [
            ('PUT', 'config', {'enabled': True}, 'update_config', ({'enabled': True},), {}),
            ('POST', 'repos/probe', {'url': 'git@example.test:assets', 'branch': 'sync', 'scope': 'personal'},
             'probe_repo', ('git@example.test:assets',), {'sync_branch': 'sync'}),
            ('POST', 'inventory/scan', {}, 'init_preview', (), {}),
            ('POST', 'initialize', {'repos': {'personal': {'enabled': True, 'url': 'git@example.test:assets'}},
                                    'assignments': [{'scope': 'personal', 'name': 'test', 'kind': 'skill'}]},
             'init_apply', None, {}),
            ('POST', 'sync', {'scope': 'company'}, 'sync_now', (), {'trigger': 'manual'}),
            ('POST', 'dedup', {'adopt_divergent': True}, 'dedup_now', (), {'adopt_divergent': True}),
            ('POST', 'skills/create', {'name': 'test', 'scope': 'company', 'content': '# Test', 'files': {'a.txt': 'a'}},
             'create_skill', ('test', 'company', '# Test'), {'files': {'a.txt': 'a'}}),
            ('POST', 'quarantine/resolve', {'name': 'test', 'scope': 'personal'},
             'resolve_quarantine', ('test', {'scope': 'personal'}), {}),
            ('POST', 'conflicts/resolve', {'scope': 'personal', 'asset': 'skills/test', 'strategy': 'remote'},
             'resolve_conflict', ('personal', 'skills/test', 'remote'), {}),
            ('POST', 'cli/align', {'scope': 'personal', 'name': 'gh', 'apply_changes': False},
             'reconcile_clis', (), {'apply_changes': False}),
            ('POST', 'rollback', {'scope': 'personal', 'commit_sha': 'a' * 40}, 'rollback', ('personal', 'a' * 40), {}),
            ('POST', 'uninstall', {'confirmed': True, 'restore_backup_dir': '/tmp/example'},
             'uninstall', (), {'restore_backup_dir': '/tmp/example'}),
        ]
        for principal, origin in (('browser', 'local'), ('remote_device', None)):
            self.service.reset_mock()
            self.server.start_capability_sync.reset_mock()
            for method, endpoint, data, called, args, kwargs in cases:
                with self.subTest(endpoint=endpoint, principal=principal):
                    status, result = self.request(method, endpoint, data, principal=principal, origin=origin)
                    self.assertEqual((status, result.get('called')), (200, called))
                    getattr(self.service, called).assert_called_once_with(
                        *(args if args is not None else (data,)), **kwargs)
            self.assertEqual(self.server.start_capability_sync.call_count, 3)

    def test_rejects_visitors_and_unauthenticated_requests(self):
        for endpoint in _READS:
            self.assertEqual(self.request('GET', endpoint, principal='share_guest')[0], 403)
            self.assertEqual(self.request('GET', endpoint, principal='legacy')[0], 401)
        for method, endpoint in [('PUT', 'config'), *(('POST', item) for item in _POSTS)]:
            for principal, expected in [('share_guest', 403), ('legacy', 401)]:
                with self.subTest(endpoint=endpoint, principal=principal):
                    self.assertEqual(self.request(method, endpoint, {}, principal=principal)[0], expected)
        self.assertEqual(self.service.mock_calls, [])

    def test_requires_browser_origin_and_allows_authenticated_local_tool(self):
        for method, endpoint in [('PUT', 'config'), *(('POST', item) for item in _POSTS)]:
            for origin in (None, 'https://other.example.test'):
                with self.subTest(endpoint=endpoint, origin=origin):
                    status, result = self.request(method, endpoint, {}, origin=origin)
                    self.assertEqual((status, result['error']), (403, 'invalid_origin'))
        self.assertEqual(self.service.mock_calls, [])
        status, _ = self.request('POST', 'inventory/scan', {}, principal='local_tool', origin=None)
        self.assertEqual(status, 200)

    def test_sync_mode_settings_and_pull_only_conflict(self):
        patch = {'repos': {'company': {'sync_mode': 'pull_only'},
                           'personal': {'sync_mode': 'bidirectional'}}}
        self.assertEqual(self.request('PUT', 'config', patch)[0], 200)
        self.service.update_config.assert_called_once_with(patch)
        for invalid in (None, [], 'push_only'):
            with self.subTest(invalid=invalid):
                status, response = self.request('PUT', 'config', {
                    'repos': {'company': {'sync_mode': invalid}}})
                self.assertEqual((status, response['error']), (400, 'invalid_parameters'))
        self.service.update_config.assert_called_once_with(patch)
        self.service.create_skill.return_value = {'ok': False, 'error': 'repo_pull_only', 'scope': 'company'}
        status, response = self.request('POST', 'skills/create', {
            'name': 'fixture', 'scope': 'company', 'content': '# Skill'})
        self.assertEqual((status, response['error'], response['scope']), (409, 'repo_pull_only', 'company'))

    def test_validation_limits_and_business_errors(self):
        for endpoint in ('history?scope=other', 'history?limit=0', 'history?limit=101',
                         'history?scope=personal&scope=company', 'status?scope=company'):
            self.assertEqual(self.request('GET', endpoint)[0], 400)
        for endpoint, raw in [('dedup', b'{"adopt_divergent": "false"}'), ('dedup', b'[]'),
                              ('dedup', b'{"adopt_divergent":false,"adopt_divergent":true}'),
                              ('rollback', b'{"scope":"company","commit_sha":"HEAD"}')]:
            self.assertEqual(self.request('POST', endpoint, raw=raw)[0], 400)
        self.assertEqual(self.request('POST', 'dedup', raw=b'', declared_length=64 * 1024 + 1)[0], 413)
        self.assertEqual(self.request('POST', 'initialize', raw=b'', declared_length=512 * 1024 + 1)[0], 413)
        self.assertEqual(self.request('POST', 'skills/create', {
            'name': 'large', 'scope': 'personal', 'content': 'x' * 100_000})[0], 200)
        self.service.resolve_conflict.return_value = {'ok': False, 'error': 'unknown_conflict'}
        self.assertEqual(self.request('POST', 'conflicts/resolve', {
            'scope': 'personal', 'asset': 'skills/test', 'strategy': 'remote'})[0], 404)
        self.service.sync_now.return_value = {'ok': False, 'repos': {'personal': {'error': 'safety_gate'}}}
        status, result = self.request('POST', 'sync', {})
        self.assertEqual((status, result['error']), (409, 'safety_gate'))
        self.assertTrue(result['message'])


class CapabilitySyncBoundaryTests(unittest.TestCase):
    def test_relay_allowlist_allows_owner_reads_and_writes(self):
        for endpoint in _READS:
            path = _PREFIX + endpoint
            self.assertTrue(routes.check_request('GET', path, [], 0, {}).allowed)
            for mode in ('view', 'chat'):
                guest = SimpleNamespace(mode=mode, session_id=_SID)
                self.assertEqual(routes.check_share_request('GET', path, [], 0, guest).status, 403)
        self.assertTrue(routes.check_request('GET', _PREFIX + 'history?scope=personal&limit=100', [], 0, {}).allowed)
        self.assertEqual(routes.check_request('GET', _PREFIX + 'history?limit=101', [], 0, {}).status, 400)
        for method, endpoint in [('PUT', 'config'), *(('POST', item) for item in _POSTS)]:
            with self.subTest(endpoint=endpoint):
                path = _PREFIX + endpoint
                headers = [('content-type', 'application/json')]
                self.assertTrue(routes.check_request(method, path, headers, 2, {}).allowed)
                for mode in ('view', 'chat'):
                    guest = SimpleNamespace(mode=mode, session_id=_SID)
                    self.assertEqual(routes.check_share_request(method, path, headers, 2, guest).status, 403)

    def test_board_starts_only_when_enabled_and_stops_attached_service(self):
        board = Board.__new__(Board)
        board._capability_sync_lock = threading.RLock()
        with patch('tatai.core.capability_sync.models.load_config') as load, patch(
            'tatai.core.capability_sync.board_capability_sync'
        ) as attach:
            load.return_value = {'enabled': False}
            board.start_capability_sync()
            attach.assert_not_called()
            service = Mock()
            board.capability_sync = service
            attach.return_value = service
            load.return_value = {'enabled': True}
            board.start_capability_sync()
            service.start.assert_called_once_with()
            load.return_value = {'enabled': False}
            board.start_capability_sync()
            service.stop.assert_called_once_with()
