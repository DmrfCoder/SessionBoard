"""Exercise cloud acceptance against a disposable HTTP server and a test OTA key."""
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from scripts import publish_runtime_update as publisher
from scripts import verify_cloud_deploy as verifier
from tatai.core import ed25519_sig, runtime_updater

ROOT = Path(__file__).resolve().parents[1]
NORMAL_CSP = 'sandbox allow-scripts; frame-ancestors https://jofun.net'
SHELL_CSP = "default-src 'none'; object-src 'none'; media-src 'self' blob:"
TEST_SEED = bytes(range(32))
TEST_PUBLIC_KEY = ed25519_sig.public_key_from_seed(TEST_SEED).hex()


class VerifyCloudDeployTests(unittest.TestCase):
    def setUp(self):
        self.html = (b'<meta name="board-base-path" content="/tower">'
                     b'<meta name="board-visual-sandbox" content="sandbox.html">')
        self.headers = {'Content-Security-Policy': NORMAL_CSP}
        self.shell_headers = {'Content-Security-Policy': SHELL_CSP}
        self.shell = {'index.html': self.html, 'files.json': b'{}\n', 'SHA256SUMS': b'fixture checksum\n'}
        self.manifest = {
            'version': '1.1.94', 'build': 1095, 'content_hash': 'a' * 64,
            'archive_sha256': 'b' * 64, 'archive_name': 'payload.tar.gz', 'archive_size': 32,
        }
        self.manifest['signature'] = ed25519_sig.sign_manifest(TEST_SEED, self.manifest)
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/tower/sandbox.html':
                    self.respond(b'<p>Sandbox</p>', test.headers)
                elif self.path == '/tower/releases/latest.json':
                    self.respond(json.dumps(test.manifest).encode())
                elif self.path in {'/tower/', '/tower/files.json', '/tower/SHA256SUMS'}:
                    self.respond(test.shell[self.path.rsplit('/', 1)[1] or 'index.html'],
                                 test.shell_headers if self.path == '/tower/' else None)
                else:
                    self.send_error(404)

            def respond(self, body, headers=None):
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.base = f'http://127.0.0.1:{server.server_port}/tower/'
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, body in self.shell.items():
            (self.dir / name).write_bytes(body)

    def verify(self, *args):
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            result = verifier.main(['--base-url', self.base, '--skip-browser', *args])
        return result, output.getvalue(), errors.getvalue()

    def test_shell_hashes_and_valid_sandbox(self):
        result, output, errors = self.verify('--shell-dir', str(self.dir))
        self.assertEqual((result, errors), (0, ''))
        self.assertIn('SHA-256 一致', output)
        self.assertIn('云端沙箱：HTTP 200', output)

    def test_missing_or_unsafe_shell_csp_fails(self):
        for policy in (None, "default-src 'none'; object-src 'none'",
                       SHELL_CSP.replace(" 'self'", ''), SHELL_CSP.replace(' blob:', ''),
                       SHELL_CSP.replace("default-src 'none'", "default-src 'self'"),
                       SHELL_CSP.replace("object-src 'none'", "object-src 'self'")):
            with self.subTest(policy=policy):
                self.shell_headers = {} if policy is None else {'Content-Security-Policy': policy}
                result, _, error = self.verify()
                self.assertEqual(result, 1)
                self.assertIn('CSP' if policy else 'Content-Security-Policy', error)

    def test_each_shell_file_hash_mismatch_fails(self):
        for name, body in self.shell.items():
            with self.subTest(name=name):
                (self.dir / name).write_bytes(b'changed')
                result, _, error = self.verify('--shell-dir', str(self.dir))
                self.assertEqual(result, 1)
                self.assertIn(f'SHA-256 不一致：{name}', error)
                (self.dir / name).write_bytes(body)

    def test_wrong_base_path_and_missing_sandbox_fail(self):
        for original, replacement in ((b'content="/tower"', b'content="/"'),
                                      (b'board-visual-sandbox', b'other')):
            with self.subTest(original=original):
                self.shell['index.html'] = self.html.replace(original, replacement)
                self.assertEqual(self.verify()[0], 1)

    def test_absolute_sandbox_url_is_accepted(self):
        self.shell['index.html'] = self.html.replace(b'"sandbox.html"', f'"{self.base}sandbox.html"'.encode())
        self.assertEqual(self.verify()[0], 0)

    def test_non_200_sandbox_fails(self):
        self.shell['index.html'] = self.html.replace(b'sandbox.html', b'missing.html')
        result, _, error = self.verify()
        self.assertEqual(result, 1)
        self.assertIn('404', error)

    def test_unsafe_sandbox_headers_fail(self):
        for headers, message in [
            ({'Content-Security-Policy': 'sandbox; frame-ancestors https://jofun.net'}, 'allow-scripts'),
            ({'Content-Security-Policy': NORMAL_CSP, 'X-Frame-Options': 'DENY'}, 'X-Frame-Options: DENY'),
            ({'Content-Security-Policy': "sandbox allow-scripts; frame-ancestors 'none'"}, "frame-ancestors 'none'"),
            ({'Content-Security-Policy': 'sandbox allow-scripts; frame-ancestors https://other.invalid'},
             'frame-ancestors 放行'),
        ]:
            with self.subTest(headers=headers):
                self.headers = headers
                result, _, error = self.verify()
                self.assertEqual(result, 1)
                self.assertIn(message, error)

    def test_signed_ota_and_release_identity(self):
        args = ('--verify-ota-url', self.base + 'releases/latest.json')
        # The test pin reaches the production validator even with an environment override.
        self.enterContext(patch.object(runtime_updater, 'PINNED_UPDATE_PUBLIC_KEY_HEX', TEST_PUBLIC_KEY))
        self.enterContext(patch.dict(os.environ, {'TOWER_UPDATE_ALLOW_LOCAL_HTTP': '1',
                                                  'TOWER_UPDATE_PUBLIC_KEY': '0' * 64}))
        result, output, errors = self.verify(*args, '--verify-ota-version', '1.1.94',
                                             '--verify-ota-build', '1095')
        self.assertEqual((result, errors), (0, ''))
        self.assertIn('固定公钥验签通过', output)
        for option, wrong, detail in [('--verify-ota-version', '1.1.95', 'OTA 版本不一致'),
                                      ('--verify-ota-build', '1096', 'OTA build 不一致')]:
            with self.subTest(option=option):
                result, _, error = self.verify(*args, option, wrong)
                self.assertEqual(result, 1)
                self.assertIn(detail, error)

    def test_tampered_ota_signature_is_rejected(self):
        self.enterContext(patch.object(runtime_updater, 'PINNED_UPDATE_PUBLIC_KEY_HEX', TEST_PUBLIC_KEY))
        self.enterContext(patch.dict(os.environ, {'TOWER_UPDATE_ALLOW_LOCAL_HTTP': '1'}))
        signature = self.manifest['signature']
        self.manifest['signature'] = ('A' if signature[0] != 'A' else 'B') + signature[1:]
        result, _, error = self.verify('--verify-ota-url', self.base + 'releases/latest.json')
        self.assertEqual(result, 1)
        self.assertIn('数字签名校验失败', error)

    def test_deploy_requires_cloud_acceptance_before_the_restart_receipt(self):
        script = ROOT / '.tower' / 'deploy.sh'
        subprocess.run(['bash', '-n', str(script)], check=True)
        self.assertTrue(os.access(script, os.X_OK))
        source = script.read_text(encoding='utf-8')
        self.assertIn('sync_nginx_snippet()', source)
        security = 'sync_nginx_snippet deploy/tower-security-headers.conf /etc/nginx/snippets/tower-security-headers.conf'
        routes = 'sync_nginx_snippet deploy/jofun-tower.conf /etc/nginx/snippets/jofun-tower.conf'
        self.assertLess(source.index(security), source.index(routes))
        steps = ['make build-check', 'macos/scripts/build-release-dmg.sh', '--base-path /tower',
                 "--exclude '/releases/'", 'scripts/publish_runtime_update.py',
                 'scripts/verify_cloud_deploy.py', 'macos/scripts/install-app.sh']
        positions = [source.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))

    def test_ota_publish_rejects_wrong_key_before_build_or_upload(self):
        self.enterContext(patch.object(runtime_updater, 'PINNED_UPDATE_PUBLIC_KEY_HEX', TEST_PUBLIC_KEY))
        self.enterContext(patch.object(publisher, '_read_seed', return_value=bytes(reversed(TEST_SEED))))
        build = self.enterContext(patch.object(publisher, 'build_signed_runtime_release'))
        upload = self.enterContext(patch.object(publisher, 'publish_to_remote'))
        with self.assertRaisesRegex(SystemExit, '固定公钥不一致'):
            publisher.main(['--build', '--version', '1.1.94', '--publish-remote', 'test:/releases'])
        build.assert_not_called()
        upload.assert_not_called()
