"""Unit and HTTP integration tests for local interface authentication (M2-1, D8)."""
import base64
from dataclasses import FrozenInstanceError
import http.client
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import open_board_url
import session_hosts
from tatai import identity, paths
from tatai.core import board as core_board
from tatai.remote.constants import METHODS
from tatai.remote.forward import LocalForwarder
from tatai.remote.wire import b64url_encode
from tatai.web import auth as web_auth
from tatai.web import handler as web_handler
from tatai.web import routes as web_routes
from tatai.web.handlers import antigravity as antigravity_handlers
from tatai.web.handlers import claude as claude_handlers
from tatai.web.handlers import followups as followup_handlers

SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
CLAUDE_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6af'
RAW_DEVICE_ID = bytes(range(32))
DEVICE_ID_B64 = b64url_encode(RAW_DEVICE_ID)
PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7n8AAAAASUVORK5CYII='
)


class AuthUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)

    def test_principal_is_immutable_and_serializes(self):
        principal = web_auth.Principal(kind='remote_device', is_local=False, via='remote', device_id=DEVICE_ID_B64)
        with self.assertRaises(FrozenInstanceError):
            principal.is_local = True
        self.assertEqual(
            principal.to_dict(),
            {
                'kind': 'remote_device',
                'is_local': False,
                'via': 'remote',
                'device_id': DEVICE_ID_B64,
                'authenticated': True,
            },
        )

    def test_connector_token_create_reload_permissions_and_symlink_rejection(self):
        token = web_auth.load_or_create_connector_token(self.data_dir)
        token_file = self.data_dir / 'connector-token'
        self.assertGreaterEqual(len(token), 64)
        self.assertTrue(web_auth.valid_connector_token(token))
        self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)
        # Reloading returns the same persisted token.
        self.assertEqual(web_auth.load_or_create_connector_token(self.data_dir), token)

        # Wide permissions trigger rotation back to 0600.
        os.chmod(token_file, 0o644)
        rotated = web_auth.load_or_create_connector_token(self.data_dir)
        self.assertNotEqual(rotated, token)
        self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)

        # Corrupt / short content triggers rotation.
        token_file.write_text('short', encoding='utf-8')
        os.chmod(token_file, 0o600)
        repaired = web_auth.load_or_create_connector_token(self.data_dir)
        self.assertNotEqual(repaired, 'short')
        self.assertTrue(web_auth.valid_connector_token(repaired))

        # Symlink is refused.
        other = self.data_dir / 'other'
        other.write_text(rotated, encoding='utf-8')
        os.chmod(other, 0o600)
        token_file.unlink()
        os.symlink(other, token_file)
        with self.assertRaises(PermissionError):
            web_auth.load_or_create_connector_token(self.data_dir)

    def test_session_secret_storage_reuse_repair_and_rejection(self):
        secret = web_auth.load_or_create_session_secret(self.data_dir)
        target = self.data_dir / web_auth.SESSION_SECRET_FILENAME
        self.assertEqual(len(secret), 32)
        self.assertEqual(target.read_text(), secret.hex())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(web_auth.load_or_create_session_secret(self.data_dir), secret)
        os.chmod(target, 0o644)
        repaired = web_auth.load_or_create_session_secret(self.data_dir)
        self.assertNotEqual(repaired, secret)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        for damaged in (b'short', b'f' * 65, b'g' * 64, b'\xff', b'a' * 4097):
            target.write_bytes(damaged)
            new_secret = web_auth.load_or_create_session_secret(self.data_dir)
            self.assertEqual(len(new_secret), 32)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        decoy = self.data_dir / 'decoy'
        decoy.write_text('a' * 64)
        target.unlink()
        target.symlink_to(decoy)
        for loader in (web_auth.load_or_create_session_secret, web_auth.rotate_session_secret):
            with self.assertRaises(PermissionError):
                loader(self.data_dir)
        self.assertEqual(decoy.read_text(), 'a' * 64)
        target.unlink()
        target.write_text('a' * 64)
        os.chmod(target, 0o600)
        with patch.object(web_auth.os, 'getuid', return_value=os.getuid() + 1):
            with self.assertRaises(PermissionError):
                web_auth.load_or_create_session_secret(self.data_dir)

    def test_expiring_cookie_format_tampering_headers_and_rotation(self):
        now = [1000000]
        auth = web_auth.AuthManager(data_dir=self.data_dir, wall_clock=lambda: now[0])
        token = auth.issue_session_cookie_value()
        version, exp, nonce, mac = token.split('.')
        self.assertEqual(version, 'v1')
        self.assertEqual(int(exp), now[0] + 2592000)
        self.assertTrue(auth.verify_session_cookie(token))
        for fragment in ('Max-Age=2592000', 'HttpOnly', 'SameSite=Strict', 'Path=/'):
            self.assertIn(fragment, auth.session_cookie_header(token))
        for bad in (f'v1.{int(exp) + 1}.{nonce}.{mac}', f'{nonce}.{mac}',
                    f'v2.{exp}.{nonce}.{mac}', f'v1.0{exp}.{nonce}.{mac}',
                    f'v1.-1.{nonce}.{mac}', f'v1.{exp}.!.{mac}', token + '.extra',
                    f'v1.{"9" * 5000}.{nonce}.{mac}'):
            self.assertFalse(auth.verify_session_cookie(bad))
        now[0] = int(exp)
        self.assertFalse(auth.verify_session_cookie(token))
        now[0] -= 1
        auth.rotate_session_secret()
        self.assertFalse(auth.verify_session_cookie(token))
        fresh = auth.issue_session_cookie_value()
        restarted = web_auth.AuthManager(data_dir=self.data_dir, wall_clock=lambda: now[0])
        self.assertTrue(restarted.verify_session_cookie(fresh))
        self.assertNotIn(auth._session_secret.hex(), repr(auth))

    def test_explicit_secret_and_isolated_no_disk_instances(self):
        for value in (b'a' * 32, bytearray(b'a' * 32), (b'a' * 32).hex()):
            auth = web_auth.AuthManager(session_secret=value)
            self.assertEqual(auth._session_secret, b'a' * 32)
        for bad in (b'a' * 31, 'a' * 63, 'a' * 65, 123):
            with self.assertRaises(ValueError):
                web_auth.AuthManager(session_secret=bad)
        with patch.object(web_auth, 'load_or_create_session_secret', side_effect=AssertionError('disk read')), \
                patch.object(web_auth, 'write_private_text', side_effect=AssertionError('disk write')):
            first, second = web_auth.AuthManager(), web_auth.AuthManager()
            token = first.issue_session_cookie_value()
            self.assertFalse(second.verify_session_cookie(token))
            first.rotate_session_secret()
            self.assertFalse(first.verify_session_cookie(token))

    def test_refresh_uses_first_valid_cookie_across_duplicate_headers(self):
        from email.message import Message
        now = [1000000]
        auth = web_auth.AuthManager(wall_clock=lambda: now[0])
        token = auth.issue_session_cookie_value()
        headers = Message()
        headers.add_header('Cookie', f'{identity.COOKIE_SESSION}=invalid')
        headers.add_header('Cookie', f'other=bad; {identity.COOKIE_SESSION}={token}')
        self.assertIsNone(auth.refresh_cookie_header_if_needed(headers))
        now[0] += 15 * 24 * 3600
        self.assertIsNotNone(auth.refresh_cookie_header_if_needed(headers))
        now[0] += 15 * 24 * 3600
        self.assertIsNone(auth.refresh_cookie_header_if_needed(headers))

    def test_auth_enforce_default_file_and_env_precedence(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(identity.ENV_AUTH_ENFORCE, None)
            self.assertFalse(web_auth.read_auth_enforce(self.data_dir))
            web_auth.set_auth_enforce(True, data_dir=self.data_dir)
            settings_path = self.data_dir / 'auth-settings.json'
            self.assertEqual(stat.S_IMODE(settings_path.stat().st_mode), 0o600)
            self.assertTrue(web_auth.read_auth_enforce(self.data_dir))

            with patch.dict(os.environ, {identity.ENV_AUTH_ENFORCE: '0'}):
                self.assertFalse(web_auth.read_auth_enforce(self.data_dir))
            with patch.dict(os.environ, {identity.ENV_AUTH_ENFORCE: 'false'}):
                self.assertFalse(web_auth.read_auth_enforce(self.data_dir))

            web_auth.set_auth_enforce(False, data_dir=self.data_dir)
            self.assertFalse(web_auth.read_auth_enforce(self.data_dir))
            with patch.dict(os.environ, {identity.ENV_AUTH_ENFORCE: '1'}):
                self.assertTrue(web_auth.read_auth_enforce(self.data_dir))
            with patch.dict(os.environ, {identity.ENV_AUTH_ENFORCE: 'true'}):
                self.assertTrue(web_auth.read_auth_enforce(self.data_dir))

        with self.assertRaises(ValueError):
            web_auth.set_auth_enforce('yes', data_dir=self.data_dir)

    def test_device_id_and_next_path_validation(self):
        self.assertTrue(web_auth.valid_device_id(DEVICE_ID_B64))
        for bad_id in ['', 'abc', DEVICE_ID_B64 + '=', DEVICE_ID_B64[:-1] + 'B', '!' * 43, 'A' * 42]:
            # Mutate last char to non-canonical bit pattern (32 bytes -> 256 bits, 43*6=258 bits, last 2 bits must be 0).
            self.assertFalse(web_auth.valid_device_id(bad_id), bad_id)

        for good_next in ['/', f'/tasks/{SID}', '/?tab=settings', f'/tasks/{SID}?x=1']:
            self.assertEqual(web_auth.validate_next_path(good_next), good_next)

        for bad_next in [
            '',
            '//evil.com',
            '///evil.com',
            'https://evil.com',
            'http://127.0.0.1:50544/',
            '/\\evil.com',
            'javascript:alert(1)',
            'evil.com/path',
            '/ok\r\nSet-Cookie: bad=1',
            '/has space',
            '/中文',
            '/auth/bootstrap',
        ]:
            with self.assertRaises(ValueError, msg=bad_next):
                web_auth.validate_next_path(bad_next)

    def test_auth_manager_ticket_single_use_expiry_capacity_and_cookie_signing(self):
        now = [100.0]
        auth = web_auth.AuthManager(
            board_token='board-secret-token',
            connector_token='a' * 64,
            enforce=True,
            clock=lambda: now[0],
            max_tickets=3,
        )
        self.assertNotIn('board-secret-token', repr(auth))
        self.assertNotIn('a' * 64, repr(auth))

        t1 = auth.issue_bootstrap_ticket(ttl=10, next_path='/')
        self.assertEqual(auth.consume_bootstrap_ticket(t1), '/')
        # Single use: second consumption fails.
        self.assertIsNone(auth.consume_bootstrap_ticket(t1))

        # Expiry.
        t_exp = auth.issue_bootstrap_ticket(ttl=5, next_path=f'/tasks/{SID}')
        now[0] += 5.1
        self.assertIsNone(auth.consume_bootstrap_ticket(t_exp))

        # Bounded capacity evicts oldest ticket.
        issued = [auth.issue_bootstrap_ticket(ttl=60, next_path='/') for _ in range(4)]
        self.assertEqual(auth.pending_ticket_count(), 3)
        self.assertIsNone(auth.consume_bootstrap_ticket(issued[0]))
        self.assertEqual(auth.consume_bootstrap_ticket(issued[1]), '/')

        # Cookie signing is bound to this instance's in-memory secret.
        cookie_val = auth.issue_session_cookie_value()
        self.assertTrue(auth.verify_session_cookie(cookie_val))
        self.assertFalse(auth.verify_session_cookie(cookie_val[:-1] + ('0' if cookie_val[-1] != '0' else '1')))
        other = web_auth.AuthManager(board_token='board-secret-token', connector_token='a' * 64, enforce=True)
        self.assertFalse(other.verify_session_cookie(cookie_val))


class LocalAuthHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        values = {
            'DATA_DIR': self.folder,
            'READ_MARKERS_FILE': self.folder / 'read-markers.json',
            'ARCHIVED_FILE': self.folder / 'archived-sessions.json',
            'FOLLOWUP_REQUESTS_FILE': self.folder / 'followup-requests.json',
            'CREATED_THREADS_FILE': self.folder / 'created-threads.json',
            'UPLOADS_DIR': self.folder / 'uploads',
            'DRAFTS_DIR': self.folder / 'uploads' / '.drafts',
        }
        for name, value in values.items():
            item = patch.object(paths, name, value)
            item.start()
            self.addCleanup(item.stop)
        for item in [
            patch.object(session_hosts, 'DATA_DIR', self.folder),
            patch.object(session_hosts, 'DB', self.folder / 'hosts.sqlite3'),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(
                session_hosts,
                'owner',
                side_effect=lambda sid: {'provider': 'claude'} if sid == CLAUDE_SID else {'provider': 'codex'},
            ),
            patch.object(session_hosts, 'status', return_value={}),
            patch.object(core_board, 'observation_boundary', return_value=1),
            patch.object(web_routes, 'RUNTIME', {'pid': os.getpid(), 'version': 'test', 'data_dir': str(self.folder)}),
            patch.object(web_routes, 'relay_health', return_value={'connected': False}),
            patch.object(web_routes, 'relay_connected', return_value=False),
            patch.object(web_routes, 'read_enabled', return_value=False),
            patch.object(followup_handlers, 'read_enabled', return_value=False),
            patch.object(claude_handlers, 'read_enabled', return_value=False),
            patch.object(antigravity_handlers, 'read_enabled', return_value=False),
            patch.object(web_routes.folder_picker, 'list_folders', return_value={'path': str(self.folder), 'folders': []}),
            patch.object(web_routes.claude_launch, 'is_trusted', return_value=True),
        ]:
            item.start()
            self.addCleanup(item.stop)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        port_patch = patch.object(paths, 'PORT', self.port)
        port_patch.start()
        self.addCleanup(port_patch.stop)

        self.board.sessions[SID] = {
            'session_id': SID,
            'provider': 'codex',
            'native_session_id': SID,
            'title': '鉴权测试会话',
            'cwd': str(self.folder),
            'status': 'completed',
            'updated_at': 1,
            'last_activity_at': 1,
            'created_by_board': True,
            'observed_by_board': True,
            'app_unread': True,
        }
        self.board.sessions[CLAUDE_SID] = {
            'session_id': CLAUDE_SID,
            'provider': 'claude',
            'native_session_id': CLAUDE_SID,
            'title': 'Claude 鉴权会话',
            'cwd': str(self.folder),
            'status': 'completed',
            'updated_at': 2,
            'last_activity_at': 2,
            'created_by_board': True,
            'observed_by_board': True,
        }
        self.board.available_models = Mock(return_value=[{'id': 'test-model', 'efforts': ['high'], 'default_effort': 'high'}])
        self.board.questions = Mock()
        self.board.questions.get.return_value = {'connected': True, 'pending': []}
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=2)

    def call(self, method, path, body=None, headers=None, content_type='application/json'):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        req_headers = {'Host': f'127.0.0.1:{self.port}'}
        raw = None
        if body is not None:
            if content_type == 'application/json' and not isinstance(body, (bytes, bytearray)):
                raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
            else:
                raw = body
            req_headers['Content-Type'] = content_type
            req_headers['Content-Length'] = str(len(raw))
        if headers:
            req_headers.update(headers)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for key, value in req_headers.items():
                if isinstance(value, list):
                    for item in value:
                        conn.putheader(key, item)
                else:
                    conn.putheader(key, value)
            conn.endheaders()
            if raw is not None:
                conn.send(raw)
            response = conn.getresponse()
            data = response.read()
            return response.status, response.msg, data
        finally:
            conn.close()

    def remote_headers(self, *, token=None, principal='remote-device', device_id=DEVICE_ID_B64, extra=None):
        hdrs = {}
        if principal is not None:
            hdrs['X-Tatai-Principal'] = principal
        if device_id is not None:
            hdrs['X-Tatai-Device-Id'] = device_id
        if token is not None:
            hdrs['X-Tatai-Connector-Token'] = token
        if extra:
            hdrs.update(extra)
        return hdrs

    def bootstrap_cookie(self, next_path='/'):
        status, _, data = self.call(
            'POST',
            '/internal/auth/bootstrap-ticket',
            {'next': next_path} if next_path != '/' else {},
            headers={'X-Board-Token': self.board.token},
        )
        self.assertEqual(status, 200, data)
        payload = json.loads(data)
        self.assertTrue(payload['ok'])
        parts = urlsplit(payload['url'])
        self.assertEqual(parts.path, '/auth/bootstrap')
        status, resp_headers, _ = self.call('GET', f'{parts.path}?{parts.query}')
        self.assertEqual(status, 302)
        set_cookie = resp_headers.get('Set-Cookie', '')
        cookie_pair = set_cookie.split(';', 1)[0]
        return cookie_pair, set_cookie, resp_headers

    def test_board_creates_0600_connector_token_file(self):
        token_file = self.folder / 'connector-token'
        self.assertTrue(token_file.is_file())
        self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)
        self.assertEqual(token_file.read_text(encoding='utf-8').strip(), self.board.connector_token)
        self.assertGreaterEqual(len(self.board.connector_token), 64)

    def test_browser_cookie_survives_board_restart(self):
        web_auth.set_auth_enforce(True, data_dir=self.folder)
        cookie, _, _ = self.bootstrap_cookie()
        secret = self.board.session_secret
        sessions = dict(self.board.sessions)
        self.stop()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        self.board.sessions.update(sessions)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.assertEqual(self.board.session_secret, secret)
        with patch.object(paths, 'PORT', self.port):
            for page in (f'/?task={SID}', f'/tasks/{SID}', '/api/sessions'):
                status, _, body = self.call('GET', page, headers={'Cookie': cookie})
                self.assertEqual(status, 200, (page, body))

    def test_page_cookie_sliding_refresh_and_head(self):
        web_auth.set_auth_enforce(True, data_dir=self.folder)
        now = [1000000]
        self.board.auth._wall_clock = lambda: now[0]
        cookie, header, _ = self.bootstrap_cookie()
        self.assertIn('Max-Age=2592000', header)
        status, headers, _ = self.call('GET', '/', headers={'Cookie': cookie})
        self.assertEqual(status, 200)
        self.assertIsNone(headers.get('Set-Cookie'))
        now[0] += 15 * 24 * 3600
        for page in ('/', f'/tasks/{SID}'):
            status, headers, _ = self.call('GET', page, headers={'Cookie': cookie})
            self.assertEqual(status, 200)
            refreshed = headers.get('Set-Cookie')
            self.assertIsNotNone(refreshed)
            self.assertTrue(self.board.auth.verify_session_cookie(refreshed.split(';')[0].split('=', 1)[1]))
            self.assertEqual(headers.get('X-Frame-Options'), 'DENY')
            self.assertEqual(headers.get('Referrer-Policy'), 'no-referrer')
            self.assertEqual(headers.get('Cache-Control'), 'no-store')
        for method, page in (('HEAD', '/'), ('GET', '/api/sessions')):
            status, headers, _ = self.call(method, page, headers={'Cookie': cookie})
            self.assertEqual(status, 200)
            self.assertIsNone(headers.get('Set-Cookie'))
        self.board.auth.rotate_session_secret()
        self.assertEqual(self.call('GET', '/', headers={'Cookie': cookie})[0], 401)

    def test_enforce_true_blocks_unauthenticated_api_writes_pages_and_internal(self):
        web_auth.set_auth_enforce(True, data_dir=self.folder)
        self.assertTrue(self.board.auth.enforce)

        # /health and /assets/* remain locally reachable.
        self.assertEqual(self.call('GET', '/health')[0], 200)
        self.assertEqual(self.call('GET', '/health?scope=runtime')[0], 200)
        self.assertEqual(self.call('GET', '/assets/vendor/marked.umd.js')[0], 200)

        # HTML entry returns 401 guide page instead of dashboard HTML.
        for page in ['/', f'/tasks/{SID}']:
            status, headers, body = self.call('GET', page, headers={'User-Agent': 'Mozilla/5.0'})
            self.assertEqual(status, 401, page)
            self.assertIn('text/html', headers.get('Content-Type', ''))
            self.assertIn('菜单栏', body.decode('utf-8'))

        # All /api/* reads and writes require an authenticated principal (401 JSON).
        unauth_api_cases = [
            ('GET', '/api/sessions', None, 'application/json'),
            ('GET', '/api/models', None, 'application/json'),
            ('GET', '/api/events', None, 'application/json'),
            ('POST', '/api/threads', {'projectId': SID, 'prompt': 'hi'}, 'application/json'),
            ('POST', f'/api/sessions/{SID}/read', {}, 'application/json'),
            ('POST', f'/api/sessions/{SID}/uploads', PNG, 'image/png'),
            ('PUT', f'/api/sessions/{SID}/confirmation', {'enabled': True}, 'application/json'),
            ('POST', '/api/hook', {'event': 'Stop', 'session_id': SID}, 'application/json'),
        ]
        for method, path, body, ctype in unauth_api_cases:
            status, _, raw = self.call(
                method,
                path,
                body,
                headers={'Origin': self.origin, 'User-Agent': 'Mozilla/5.0'},
                content_type=ctype,
            )
            self.assertEqual(status, 401, (method, path))
            self.assertEqual(json.loads(raw)['error'], 'authentication_required')

        # All /internal/* paths reject unauthenticated callers with 403.
        for path in ['/internal/board-hooks', '/internal/claude-hooks', '/internal/auth/bootstrap-ticket', '/internal/unknown']:
            status, _, _ = self.call('POST', path, {}, headers={'Origin': self.origin})
            self.assertEqual(status, 403, path)

    def test_bootstrap_ticket_cookie_flow_replay_expiry_and_open_redirect_protection(self):
        web_auth.set_auth_enforce(True, data_dir=self.folder)

        # Issuing ticket requires local_tool (no Origin, valid X-Board-Token).
        self.assertEqual(self.call('POST', '/internal/auth/bootstrap-ticket', {})[0], 403)
        self.assertEqual(
            self.call('POST', '/internal/auth/bootstrap-ticket', {}, headers={'X-Board-Token': 'wrong'})[0],
            403,
        )
        self.assertEqual(
            self.call(
                'POST',
                '/internal/auth/bootstrap-ticket',
                {},
                headers={'X-Board-Token': self.board.token, 'Origin': self.origin},
            )[0],
            403,
        )

        # Open redirect in POST payload is rejected.
        for bad_next in ['//evil.com', 'https://evil.com', '/\\evil.com', 'javascript:alert(1)']:
            status, _, _ = self.call(
                'POST',
                '/internal/auth/bootstrap-ticket',
                {'next': bad_next},
                headers={'X-Board-Token': self.board.token},
            )
            self.assertEqual(status, 400, bad_next)

        # Issue valid ticket via API (also verify empty POST body works).
        status, _, data = self.call(
            'POST',
            '/internal/auth/bootstrap-ticket',
            None,
            headers={'X-Board-Token': self.board.token},
        )
        self.assertEqual(status, 200)
        issued = json.loads(data)
        self.assertTrue(issued['ok'])
        self.assertEqual(issued['expires_in'], 300)
        url_parts = urlsplit(issued['url'])
        self.assertEqual(url_parts.scheme, 'http')
        self.assertEqual(url_parts.netloc, f'127.0.0.1:{self.port}')
        self.assertEqual(url_parts.path, '/auth/bootstrap')

        # Open redirect via ?next= query param is rejected BEFORE consuming the ticket.
        for bad_next in ['//evil.com', 'https://evil.com', '/%5cevil.com', 'javascript:alert(1)']:
            status, headers, _ = self.call('GET', f'{url_parts.path}?{url_parts.query}&next={bad_next}')
            self.assertEqual(status, 400, bad_next)
            self.assertIsNone(headers.get('Set-Cookie'))
            self.assertIsNone(headers.get('Location'))

        # Redeem the ticket once -> 302 + HttpOnly; SameSite=Strict; Path=/ cookie.
        status, headers, _ = self.call('GET', f'{url_parts.path}?{url_parts.query}')
        self.assertEqual(status, 302)
        self.assertEqual(headers.get('Location'), '/')
        self.assertEqual(headers.get('Cache-Control'), 'no-store')
        self.assertEqual(headers.get('Referrer-Policy'), 'no-referrer')
        set_cookie = headers.get('Set-Cookie', '')
        self.assertIn(f'{identity.COOKIE_SESSION}=', set_cookie)
        self.assertIn('HttpOnly', set_cookie)
        self.assertIn('SameSite=Strict', set_cookie)
        self.assertIn('Path=/', set_cookie)

        # Second use of the same ticket is rejected with 403 Chinese explanation.
        status2, headers2, body2 = self.call('GET', f'{url_parts.path}?{url_parts.query}')
        self.assertEqual(status2, 403)
        self.assertIsNone(headers2.get('Set-Cookie'))
        self.assertIn('菜单栏', body2.decode('utf-8'))

        # Cookie works for page + read/write APIs even WITHOUT User-Agent (and alongside foreign cookies).
        cookie_pair = set_cookie.split(';', 1)[0]
        cookie_hdr = f'other_app="weird;cookie"; {cookie_pair}; another=1'
        self.assertEqual(self.call('GET', '/', headers={'Cookie': cookie_hdr})[0], 200)
        self.assertEqual(self.call('GET', f'/tasks/{SID}', headers={'Cookie': cookie_hdr})[0], 200)

        status, _, body = self.call('GET', '/api/sessions', headers={'Cookie': cookie_hdr})
        self.assertEqual(status, 200)
        sessions = json.loads(body)['sessions']
        codex_row = next(row for row in sessions if row['session_id'] == SID)
        self.assertIn('resume_command', codex_row)

        status, _, body = self.call('GET', '/api/folders', headers={'Cookie': cookie_hdr})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)['local'])

        # Browser write requires matching Origin (CSRF defense kept intact).
        self.assertEqual(
            self.call('POST', f'/api/sessions/{SID}/read', {}, headers={'Cookie': cookie_hdr, 'Origin': self.origin})[0],
            200,
        )
        self.assertEqual(
            self.call('POST', f'/api/sessions/{SID}/read', {}, headers={'Cookie': cookie_hdr})[0],
            403,
        )
        self.assertEqual(
            self.call(
                'POST',
                f'/api/sessions/{SID}/uploads',
                PNG,
                headers={'Cookie': cookie_hdr, 'Origin': self.origin},
                content_type='image/png',
            )[0],
            201,
        )
        self.assertEqual(
            self.call(
                'POST',
                f'/api/sessions/{SID}/uploads',
                PNG,
                headers={'Cookie': cookie_hdr},
                content_type='image/png',
            )[0],
            403,
        )

        # Browser cookie cannot access /internal/* or /api/hook.
        self.assertEqual(self.call('POST', '/internal/board-hooks', {}, headers={'Cookie': cookie_hdr})[0], 403)
        self.assertEqual(self.call('POST', '/internal/auth/bootstrap-ticket', {}, headers={'Cookie': cookie_hdr})[0], 403)
        self.assertEqual(
            self.call('POST', '/api/hook', {'event': 'Stop', 'session_id': SID}, headers={'Cookie': cookie_hdr})[0],
            403,
        )

        # Safe custom next path redirects to /tasks/<SID>.
        _, _, redirect_headers = self.bootstrap_cookie(next_path=f'/tasks/{SID}')
        self.assertEqual(redirect_headers.get('Location'), f'/tasks/{SID}')

        # Expired ticket is rejected with 403.
        fake_now = [1000.0]
        self.board.auth._clock = lambda: fake_now[0]
        expired_ticket = self.board.auth.issue_bootstrap_ticket(ttl=10, next_path='/')
        fake_now[0] += 11.0
        status, headers, body = self.call('GET', f'/auth/bootstrap?ticket={expired_ticket}')
        self.assertEqual(status, 403)
        self.assertIsNone(headers.get('Set-Cookie'))
        self.assertIn('菜单栏', body.decode('utf-8'))

    def test_local_tool_access_and_constant_time_token_check(self):
        web_auth.set_auth_enforce(True, data_dir=self.folder)

        # Menu bar / local tool reading /api/sessions with X-Board-Token (no User-Agent, no Origin).
        with patch.object(web_auth.hmac, 'compare_digest', wraps=web_auth.hmac.compare_digest) as cmp_spy:
            status, _, body = self.call('GET', '/api/sessions', headers={'X-Board-Token': self.board.token})
            self.assertEqual(status, 200)
            self.assertGreaterEqual(cmp_spy.call_count, 1)
        codex_row = next(row for row in json.loads(body)['sessions'] if row['session_id'] == SID)
        self.assertIn('resume_command', codex_row)

        # Valid X-Board-Token passes /api/hook and /internal/auth/bootstrap-ticket.
        status, _, body = self.call(
            'POST',
            '/api/hook',
            {'event': 'Stop', 'session_id': SID},
            headers={'X-Board-Token': self.board.token},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self.call('POST', '/internal/auth/bootstrap-ticket', {}, headers={'X-Board-Token': self.board.token})[0],
            200,
        )

        # Wrong token is rejected everywhere.
        self.assertEqual(self.call('GET', '/api/sessions', headers={'X-Board-Token': 'wrong-token'})[0], 401)
        self.assertEqual(
            self.call('POST', '/api/hook', {'event': 'Stop', 'session_id': SID}, headers={'X-Board-Token': 'wrong-token'})[0],
            401,
        )
        self.assertEqual(
            self.call('POST', '/internal/auth/bootstrap-ticket', {}, headers={'X-Board-Token': 'wrong-token'})[0],
            403,
        )

        # Origin header disqualifies X-Board-Token from being local_tool.
        self.assertEqual(
            self.call(
                'POST',
                '/api/hook',
                {'event': 'Stop', 'session_id': SID},
                headers={'X-Board-Token': self.board.token, 'Origin': self.origin},
            )[0],
            401,
        )
        self.assertEqual(
            self.call(
                'POST',
                '/internal/auth/bootstrap-ticket',
                {},
                headers={'X-Board-Token': self.board.token, 'Origin': self.origin},
            )[0],
            403,
        )

    def test_remote_device_headers_without_origin_or_user_agent_and_spoof_blocking(self):
        # Hard anti-spoofing and path blocking rules must hold in BOTH enforce=False and enforce=True.
        for enforce in (False, True):
            self.board.auth.enforce = enforce

            # Forged / malformed X-Tatai-* headers always return 403.
            spoof_cases = [
                self.remote_headers(token=None),                              # missing connector token
                self.remote_headers(token='0' * 64),                          # wrong connector token
                self.remote_headers(token=self.board.connector_token, principal='local'),
                self.remote_headers(token=self.board.connector_token, principal=None),
                self.remote_headers(token=self.board.connector_token, device_id='not-valid-id'),
                self.remote_headers(token=self.board.connector_token, device_id=None),
                self.remote_headers(token=self.board.connector_token, extra={'X-Tatai-Extra': '1'}),
                self.remote_headers(token=self.board.connector_token, extra={'X-Board-Token': self.board.token}),
                {'X-Tatai-Device-Id': DEVICE_ID_B64},                         # lone device id
                self.remote_headers(token=[self.board.connector_token, self.board.connector_token]),  # duplicate header
            ]
            for hdrs in spoof_cases:
                status, _, _ = self.call('GET', '/api/sessions', headers=hdrs)
                self.assertEqual(status, 403, (enforce, hdrs))

            # Valid remote_device is ALWAYS blocked (403) from /internal/*, /api/hook, /auth/*, /health, /, /assets/*, /api/claude-launch/*.
            valid = self.remote_headers(token=self.board.connector_token)
            forbidden_paths = [
                ('POST', '/internal/board-hooks', {}),
                ('POST', '/internal/claude-hooks', {}),
                ('POST', '/internal/auth/bootstrap-ticket', {}),
                ('POST', '/api/hook', {'event': 'Stop', 'session_id': SID}),
                ('GET', '/auth/bootstrap?ticket=abc', None),
                ('GET', '/health', None),
                ('GET', '/', None),
                ('GET', f'/tasks/{SID}', None),
                ('GET', '/assets/vendor/marked.umd.js', None),
                ('GET', f'/api/claude-launch/{SID}', None),
            ]
            for method, path, body in forbidden_paths:
                status, _, _ = self.call(method, path, body, headers=valid)
                self.assertEqual(status, 403, (enforce, method, path))

        # With enforce=True and legacy_forwarding_headers=False (NO Origin, NO User-Agent), remote_device works cleanly.
        self.board.auth.enforce = True
        valid = self.remote_headers(token=self.board.connector_token)

        seen_principals = []
        original_get_folders = web_routes.get_folders

        def spy_folders(handler, path, match):
            seen_principals.append((handler.current_principal(), handler.from_local_browser()))
            return original_get_folders(handler, path, match)

        with patch.object(web_routes, 'get_folders', side_effect=spy_folders):
            # Replace target in GET_ROUTES tuple for this assertion.
            idx = next(i for i, (_, fn) in enumerate(web_routes.GET_ROUTES) if fn is original_get_folders)
            old_entry = web_routes.GET_ROUTES[idx]
            web_routes.GET_ROUTES[idx] = (old_entry[0], spy_folders)
            try:
                # Even if someone sends a browser-like User-Agent alongside valid remote headers, principal stays remote!
                status, _, body = self.call(
                    'GET',
                    '/api/folders',
                    headers=self.remote_headers(token=self.board.connector_token, extra={'User-Agent': 'Mozilla/5.0'}),
                )
            finally:
                web_routes.GET_ROUTES[idx] = old_entry
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['local'])
        self.assertEqual(len(seen_principals), 1)
        principal, is_local_flag = seen_principals[0]
        self.assertFalse(is_local_flag)
        self.assertEqual(
            principal,
            web_auth.Principal(
                kind='remote_device',
                is_local=False,
                via='remote',
                device_id=DEVICE_ID_B64,
                authenticated=True,
            ),
        )

        # Remote GET /api/sessions omits local-only resume_command.
        status, _, body = self.call('GET', '/api/sessions', headers=valid)
        self.assertEqual(status, 200)
        codex_row = next(row for row in json.loads(body)['sessions'] if row['session_id'] == SID)
        self.assertNotIn('resume_command', codex_row)

        # Remote GET /api/sessions/<claude_sid>/confirmation reports local=False.
        status, _, body = self.call('GET', f'/api/sessions/{CLAUDE_SID}/confirmation', headers=valid)
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['local'])

        # Remote POST JSON & image upload succeed WITHOUT Origin or User-Agent!
        self.assertEqual(self.call('POST', f'/api/sessions/{SID}/read', {}, headers=valid)[0], 200)
        status, _, body = self.call(
            'POST',
            f'/api/sessions/{SID}/uploads',
            PNG,
            headers=valid,
            content_type='image/png',
        )
        self.assertEqual(status, 201, body)

        # Remote write with a foreign Origin is still rejected.
        self.assertEqual(
            self.call(
                'POST',
                f'/api/sessions/{SID}/read',
                {},
                headers=self.remote_headers(token=self.board.connector_token, extra={'Origin': 'https://evil.com'}),
            )[0],
            403,
        )

    def test_real_local_forwarder_end_to_end_with_legacy_headers_disabled(self):
        """Drive actual tatai.remote.forward.LocalForwarder against live Board with auth.enforce=True."""
        self.board.auth.enforce = True

        class _StubConnector:
            def __init__(self):
                self.lock = threading.Lock()
                self.done = {}
                self.responses = {}

            def respond(self, conn_id, stream_id, status, headers, end_stream=False):
                key = (conn_id, stream_id)
                with self.lock:
                    self.responses[key] = {'status': status, 'headers': dict(headers), 'body': bytearray()}
                    if end_stream:
                        self.done.setdefault(key, threading.Event()).set()
                return True

            def send_body(self, conn_id, stream_id, data, end_stream=False):
                key = (conn_id, stream_id)
                with self.lock:
                    self.responses[key]['body'].extend(data)
                    if end_stream:
                        self.done.setdefault(key, threading.Event()).set()

            def cancel_stream(self, conn_id, stream_id, code):
                key = (conn_id, stream_id)
                with self.lock:
                    self.responses[key] = {'cancelled': code}
                    self.done.setdefault(key, threading.Event()).set()

            def ack(self, conn_id, stream_id, size):
                return None

            def pending_bytes(self, conn_id, stream_id):
                return 0

            def wait(self, conn_id, stream_id, timeout=5.0):
                key = (conn_id, stream_id)
                with self.lock:
                    ev = self.done.setdefault(key, threading.Event())
                if not ev.wait(timeout):
                    raise AssertionError(f'timed out waiting for stream {key}')
                with self.lock:
                    return self.responses[key]

        stub = _StubConnector()
        forwarder = LocalForwarder(
            connector=lambda: stub,
            post=lambda fn: fn(),
            capabilities=lambda: {'remote.allow_folder_browse': True, 'remote.allow_global_settings': False},
            local_host='127.0.0.1',
            local_port=self.port,
            token=self.board.connector_token,
            legacy_headers=False,  # No Origin and no User-Agent!
        )

        def forward_req(stream_id, method, path, headers=(), body=b''):
            forwarder.on_request(
                SimpleNamespace(
                    conn_id=1,
                    stream_id=stream_id,
                    device_id=RAW_DEVICE_ID,
                    method=method,
                    path=path,
                    headers=list(headers),
                    body_length=len(body),
                )
            )
            if body:
                forwarder.on_data(SimpleNamespace(conn_id=1, stream_id=stream_id, data=body, end_stream=True))
            return stub.wait(1, stream_id)

        # GET /api/sessions -> 200, no resume_command (remote principal).
        res = forward_req(1, METHODS['GET'], '/api/sessions', [('accept', 'application/json')])
        self.assertEqual(res['status'], 200)
        sessions = json.loads(bytes(res['body']))['sessions']
        codex_row = next(row for row in sessions if row['session_id'] == SID)
        self.assertNotIn('resume_command', codex_row)

        # GET /api/folders -> 200, local=False.
        res = forward_req(2, METHODS['GET'], '/api/folders', [('accept', 'application/json')])
        self.assertEqual(res['status'], 200)
        self.assertFalse(json.loads(bytes(res['body']))['local'])

        # POST /api/sessions/<sid>/read without Origin -> 200.
        res = forward_req(3, METHODS['POST'], f'/api/sessions/{SID}/read', [('content-type', 'application/json')], b'{}')
        self.assertEqual(res['status'], 200)
        self.assertTrue(json.loads(bytes(res['body']))['ok'])

        # POST /api/sessions/<sid>/uploads without Origin -> 201.
        res = forward_req(4, METHODS['POST'], f'/api/sessions/{SID}/uploads', [('content-type', 'image/png')], PNG)
        self.assertEqual(res['status'], 201)
        self.assertIn('image_id', json.loads(bytes(res['body'])))

        # Also works when legacy_headers=True (with local Origin).
        forwarder.legacy_headers = True
        res = forward_req(5, METHODS['POST'], f'/api/sessions/{SID}/read', [('content-type', 'application/json')], b'{}')
        self.assertEqual(res['status'], 200)

    def test_transition_mode_preserves_legacy_ua_fallback_only_when_unauthenticated(self):
        self.board.auth.enforce = False
        # Unauthenticated with User-Agent -> legacy local.
        status, _, body = self.call('GET', '/api/folders', headers={'User-Agent': 'Mozilla/5.0'})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)['local'])

        # Unauthenticated without User-Agent -> legacy remote.
        status, _, body = self.call('GET', '/api/folders')
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['local'])

        # Authenticated browser cookie WITHOUT User-Agent -> local=True (no UA dependency!).
        cookie_pair, _, _ = self.bootstrap_cookie()
        status, _, body = self.call('GET', '/api/folders', headers={'Cookie': cookie_pair})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)['local'])

        # Authenticated remote_device WITH User-Agent -> local=False (no UA dependency!).
        status, _, body = self.call(
            'GET',
            '/api/folders',
            headers=self.remote_headers(token=self.board.connector_token, extra={'User-Agent': 'Mozilla/5.0'}),
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['local'])

    def test_open_board_url_cli_helper_prints_working_bootstrap_url(self):
        web_auth.set_auth_enforce(True, data_dir=self.folder)
        web_auth.write_private_text(self.folder / 'token', self.board.token)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sys, 'stdout', stdout), patch.object(sys, 'stderr', stderr):
            rc = open_board_url.main(['--data-dir', str(self.folder), '--port', str(self.port), '--next', f'/tasks/{SID}'])
        self.assertEqual(rc, 0, stderr.getvalue())
        printed_url = stdout.getvalue().strip()
        parts = urlsplit(printed_url)
        self.assertEqual(parts.path, '/auth/bootstrap')

        # Follow the printed URL -> 302 to /tasks/<SID> + working cookie.
        status, headers, _ = self.call('GET', f'{parts.path}?{parts.query}')
        self.assertEqual(status, 302)
        self.assertEqual(headers.get('Location'), f'/tasks/{SID}')
        cookie_pair = headers.get('Set-Cookie', '').split(';', 1)[0]
        self.assertEqual(self.call('GET', '/api/sessions', headers={'Cookie': cookie_pair})[0], 200)

        # Missing token file prints clear Chinese error and exits non-zero.
        missing_dir = self.folder / 'empty'
        missing_dir.mkdir()
        err_buf = io.StringIO()
        with patch.object(sys, 'stderr', err_buf):
            rc = open_board_url.main(['--data-dir', str(missing_dir), '--port', str(self.port)])
        self.assertNotEqual(rc, 0)
        self.assertIn('令牌', err_buf.getvalue())

    def test_host_validation_duplicate_headers_and_bootstrap_ticket_in_transition_mode(self):
        # Host check rejects foreign or duplicated Host headers even with valid credentials.
        self.board.auth.enforce = True
        cookie_pair, _, _ = self.bootstrap_cookie()
        for bad_host in ['evil.com', [f'127.0.0.1:{self.port}', 'evil.com']]:
            self.assertEqual(self.call('GET', '/health', headers={'Host': bad_host})[0], 403)
            self.assertEqual(self.call('GET', '/api/sessions', headers={'Host': bad_host, 'Cookie': cookie_pair})[0], 403)
            self.assertEqual(
                self.call('GET', '/api/sessions', headers={'Host': bad_host, 'X-Board-Token': self.board.token})[0],
                403,
            )

        # Duplicate Origin headers on browser writes are rejected.
        self.assertEqual(
            self.call(
                'POST',
                f'/api/sessions/{SID}/read',
                {},
                headers={'Cookie': cookie_pair, 'Origin': [self.origin, 'https://evil.com']},
            )[0],
            403,
        )

        # Even in enforce=False transition mode, POST /internal/auth/bootstrap-ticket requires local_tool.
        self.board.auth.enforce = False
        self.assertEqual(self.call('POST', '/internal/auth/bootstrap-ticket', {})[0], 403)
        self.assertEqual(self.call('POST', '/internal/auth/bootstrap-ticket', {}, headers={'Cookie': cookie_pair})[0], 403)
        self.assertEqual(
            self.call('POST', '/internal/auth/bootstrap-ticket', {}, headers={'X-Board-Token': self.board.token})[0],
            200,
        )

        # Authenticated browser cookie can open /api/events under enforce=True.
        self.board.auth.enforce = True
        with patch.object(web_handler, 'EVENT_STREAM_SECONDS', 0.05), patch.object(web_handler, 'EVENT_PING', 0.05):
            status, headers, body = self.call('GET', '/api/events', headers={'Cookie': cookie_pair})
        self.assertEqual(status, 200)
        self.assertIn('text/event-stream', headers.get('Content-Type', ''))
        self.assertIn(b'data:', body)


if __name__ == '__main__':
    unittest.main()
