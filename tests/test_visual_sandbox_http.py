"""Loopback HTTP checks for the public visual sandbox."""
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.web.auth import AuthManager, HEADER_BOARD_TOKEN
from tatai.web.handler import Handler
from tatai.web.routes import get_visual_sandbox
from tatai.web.static import VISUAL_SANDBOX_HASHED_NAME


SANDBOX_PATHS = (
    '/visual-sandbox.html',
    '/tasks/01a13323-1f19-7ec2-af68-1fe2ce0cd6ae/visual-sandbox.html',
)
HASHED_PATHS = tuple(path.replace('visual-sandbox.html', VISUAL_SANDBOX_HASHED_NAME) for path in SANDBOX_PATHS)
META_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
    "font-src data:; connect-src 'none'; frame-src 'none'; child-src 'none'; object-src 'none'; "
    "media-src 'none'; form-action 'none'; base-uri 'none'"
)


class VisualSandboxHTTPTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.auth = AuthManager(board_token='test-token', enforce=True)
        self.port = self.server.server_port
        self.origins = f'http://127.0.0.1:{self.port} http://localhost:{self.port}'
        self.html = (paths.ASSETS_DIR / 'visual-sandbox.html').read_bytes()
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, method='GET', headers=None):
        with closing(HTTPConnection('127.0.0.1', self.port, timeout=3)) as conn:
            conn.request(method, path, headers=headers or {})
            response = conn.getresponse()
            # http.client discards HEAD bodies itself. Check the wire directly.
            body = response.fp.read() if method == 'HEAD' and response.fp else response.read()
            return response.status, response.headers, body

    def assert_sandbox_headers(self, headers, path):
        expected = {
            'Content-Type': 'text/html; charset=utf-8',
            'Content-Length': str(len(self.html)),
            'Content-Security-Policy': f'sandbox allow-scripts; {META_CSP}; frame-ancestors {self.origins}',
            'X-Frame-Options': 'SAMEORIGIN',
            'Referrer-Policy': 'no-referrer',
            'X-Content-Type-Options': 'nosniff',
            'Cache-Control': 'public, max-age=31536000, immutable' if path in HASHED_PATHS else 'no-cache',
        }
        for name, value in expected.items():
            with self.subTest(header=name):
                self.assertEqual(headers.get_all(name), [value])

    def test_public_get_serves_the_sandbox_and_strict_headers(self):
        self.assertEqual(self.request('/')[0], 401)
        for path in SANDBOX_PATHS + HASHED_PATHS:
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assert_sandbox_headers(headers, path)
                self.assertEqual(body, self.html)
                self.assertIn(f'http-equiv="Content-Security-Policy" content="{META_CSP}"'.encode(), body)

    def test_head_serves_the_same_headers_without_a_body(self):
        for path in SANDBOX_PATHS + HASHED_PATHS:
            status, headers, body = self.request(path, 'HEAD')
            self.assertEqual(status, 200, path)
            self.assert_sandbox_headers(headers, path)
            self.assertEqual(body, b'', path)

    def test_head_preserves_dashboard_cookie_requirement(self):
        cookie = self.server.auth.session_cookie_header().split(';', 1)[0]
        for headers, expected in (
            ({}, 401),
            ({HEADER_BOARD_TOKEN: 'test-token'}, 401),
            ({'Cookie': cookie}, 200),
        ):
            with self.subTest(expected=expected, credentials=tuple(headers)):
                status, get_headers, page = self.request('/', headers=headers)
                self.assertEqual(status, expected)
                status, head_headers, body = self.request('/', 'HEAD', headers)
                self.assertEqual(status, expected)
                self.assertEqual(head_headers['Content-Length'], get_headers['Content-Length'])
                self.assertEqual(int(get_headers['Content-Length']), len(page))
                if expected == 200:
                    filename = f'visual-sandbox-{sha256(self.html).hexdigest()[:16]}.html'
                    self.assertIn(f'<meta name="board-visual-sandbox" content="/{filename}">'.encode(), page)
                self.assertEqual(body, b'')

    def test_head_auth_and_route_errors_have_no_body(self):
        for path, headers, expected in (
            ('/api/visual-sandbox.html', {}, 401),
            ('/internal/visual-sandbox.html', {}, 403),
            ('/visual-sandbox.html', {'Host': 'example.com'}, 403),
            ('/visual-sandbox.html/extra', {}, 404),
        ):
            with self.subTest(path=path, expected=expected):
                status, _, body = self.request(path, 'HEAD', headers)
                self.assertEqual(status, expected)
                self.assertEqual(body, b'')

    def test_post_and_protected_prefixes_do_not_serve_the_sandbox(self):
        for path in SANDBOX_PATHS + HASHED_PATHS:
            with self.subTest(path=path):
                self.assertEqual(self.request(path, 'POST')[0], 404)
        for path, denied in (
            ('/api/visual-sandbox.html', 401),
            ('/internal/visual-sandbox.html', 403),
            ('/api/tasks/visual-sandbox.html', 401),
            ('/internal/tasks/visual-sandbox.html', 403),
            (f'/api/{VISUAL_SANDBOX_HASHED_NAME}', 401),
            (f'/internal/{VISUAL_SANDBOX_HASHED_NAME}', 403),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], denied)
                self.assertEqual(self.request(path, headers={HEADER_BOARD_TOKEN: 'test-token'})[0], 404)
        self.assertEqual(self.request('/visual-sandbox.html/extra')[0], 404)

    def test_unknown_hash_and_noncanonical_paths_are_not_served(self):
        wrong_hash = '0' * 16 if '0' * 16 not in VISUAL_SANDBOX_HASHED_NAME else '1' * 16
        for path in (
            f'/visual-sandbox-{wrong_hash}.html',
            HASHED_PATHS[1].replace(VISUAL_SANDBOX_HASHED_NAME, f'visual-sandbox-{wrong_hash}.html'),
            f'{HASHED_PATHS[0]}/extra',
            f'/other/{VISUAL_SANDBOX_HASHED_NAME}',
        ):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
                self.assertEqual(self.request(path, 'HEAD')[0], 404)

    def test_frame_ancestors_uses_only_valid_local_host(self):
        for host, extra in (
            ('tower.local:5312', ' http://tower.local:5312'),
            ('[::1]:5312', ' http://[::1]:5312'),
            ('example.com', ''),
            ('tower.local; script-src *', ''),
        ):
            with self.subTest(host=host):
                handler = Mock(headers={'Host': host}, server=self.server)
                get_visual_sandbox(handler, SANDBOX_PATHS[0], None)
                csp = handler.send_bytes.call_args[1]['extra_headers']['Content-Security-Policy']
                self.assertEqual(csp, f'sandbox allow-scripts; {META_CSP}; frame-ancestors {self.origins}{extra}')

    def test_authenticated_board_still_denies_framing(self):
        cookie = self.server.auth.session_cookie_header().split(';', 1)[0]
        status, headers, _ = self.request('/', headers={'Cookie': cookie})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('X-Frame-Options'), 'DENY')
        self.assertEqual(headers.get('Referrer-Policy'), 'no-referrer')
        self.assertEqual(headers.get('X-Content-Type-Options'), 'nosniff')


if __name__ == '__main__':
    unittest.main()
