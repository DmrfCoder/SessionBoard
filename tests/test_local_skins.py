"""Isolated HTTP, file loading, and CLI tests for local browser skins."""
from hashlib import sha256
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import stat
import subprocess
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

from tatai import identity, paths
from tatai.web import auth, local_skins
from tatai.web.handler import Handler
from tatai.web.static import PAGE


NAME = 'peach-cat'
SKIN = f'/skin/{NAME}'
ASSETS = f'/local-skins/{NAME}'
TASK = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
TASK_PAGE = f'/tasks/{TASK}'
CSS = b'html { color: #3b2338; }'
JS = b'document.documentElement.dataset.localTheme = "doodle-pink";'


class LocalSkinFilesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        data_patch = patch.object(paths, 'DATA_DIR', self.data_dir)
        data_patch.start()
        self.addCleanup(data_patch.stop)
        self.config = self.data_dir / 'local-ui.json'
        self.pack = self.data_dir / 'local-skins' / NAME
        self.pack.mkdir(parents=True)

    def test_rejects_unsafe_assets_and_names(self):
        css = self.pack / 'skin.css'
        css.write_bytes(CSS)
        self.assertTrue(local_skins.skin_exists(NAME))
        for name in ('../peach-cat', 'PEACH-CAT', 'peach-cat/..', 'a' * 41, 'peach-cat\n', None):
            with self.subTest(name=name):
                self.assertFalse(local_skins.skin_exists(name))
        self.assertIsNone(local_skins.read_skin_asset(NAME, '../skin.css'))

        css.unlink()
        css.mkdir()
        self.assertFalse(local_skins.skin_exists(NAME))
        css.rmdir()
        os.mkfifo(css)
        self.assertFalse(local_skins.skin_exists(NAME))
        css.unlink()
        for invalid in (b'\xff', b' ' * (local_skins.MAX_ASSET_BYTES + 1)):
            css.write_bytes(invalid)
            self.assertFalse(local_skins.skin_exists(NAME))
        css.write_bytes(b' ' * local_skins.MAX_ASSET_BYTES)
        self.assertTrue(local_skins.skin_exists(NAME))
        with patch.object(os, 'getuid', return_value=os.getuid() + 1):
            self.assertFalse(local_skins.skin_exists(NAME))

        other = self.data_dir / 'other'
        other.mkdir()
        (other / 'skin.css').write_bytes(CSS)
        css.unlink()
        css.symlink_to(other / 'skin.css')
        self.assertFalse(local_skins.skin_exists(NAME))
        css.unlink()
        self.pack.rmdir()
        self.pack.symlink_to(other, target_is_directory=True)
        self.assertFalse(local_skins.skin_exists(NAME))
        self.pack.unlink()
        self.pack.parent.rmdir()
        self.pack.parent.symlink_to(self.data_dir, target_is_directory=True)
        (self.data_dir / NAME).mkdir()
        (self.data_dir / NAME / 'skin.css').write_bytes(CSS)
        self.assertFalse(local_skins.skin_exists(NAME))

    def test_rejects_invalid_config_and_requires_boolean_options(self):
        (self.pack / 'skin.css').write_bytes(CSS)
        for raw in (b'{', b'[]', b'\xff', b'{"default_skin": "peach-cat", "invalid": NaN}',
                    b' ' * (local_skins.MAX_CONFIG_BYTES + 1),
                    b'[' * 3000 + b']' * 3000):
            with self.subTest(size=len(raw)):
                self.config.write_bytes(raw)
                self.config.chmod(0o600)
                self.assertEqual(local_skins.load_local_ui_config(), {})
                self.assertIsNone(local_skins.root_skin_name())
                self.assertIsNone(local_skins.default_open_path())

        self.config.write_text(json.dumps({
            'default_skin': NAME, 'apply_on_root': 'true', 'default_open_skin_url': 'true',
        }), encoding='utf-8')
        self.assertIsNone(local_skins.root_skin_name())
        self.assertIsNone(local_skins.default_open_path())
        self.config.write_text(json.dumps({'default_skin': NAME}), encoding='utf-8')
        self.assertEqual(local_skins.default_open_path(), SKIN)
        self.config.chmod(0o644)
        self.assertEqual(local_skins.load_local_ui_config(), {})
        valid_config = self.config.with_suffix('.real')
        self.config.rename(valid_config)
        valid_config.chmod(0o600)
        self.config.symlink_to(valid_config)
        self.assertEqual(local_skins.load_local_ui_config(), {})


class LocalSkinHTTPTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.pack = self.data_dir / 'local-skins' / NAME
        self.config = self.data_dir / 'local-ui.json'
        data_patch = patch.object(paths, 'DATA_DIR', self.data_dir)
        data_patch.start()
        self.addCleanup(data_patch.stop)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(self.server.server_close)
        self.server.token = 'test-board-token'
        self.server.connector_token = 'test-connector-token'
        self.server.auth = auth.AuthManager(
            board_token=self.server.token,
            connector_token=self.server.connector_token,
            data_dir=self.data_dir,
            enforce=False,
        )
        self.share_id = 'A' * 22
        self.share_store = Mock()
        self.share_store.get_active_by_id_str.side_effect = lambda share_id: (
            SimpleNamespace(session_id=TASK, mode='chat', tool_policy='owner_approval')
            if share_id == self.share_id else None
        )
        self.server.share_store = lambda: self.share_store
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def call(self, path, *, method='GET', headers=None, payload=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        request_headers = dict(headers or {})
        try:
            if payload is not None:
                request_headers['Content-Type'] = 'application/json'
            body = json.dumps(payload).encode() if payload is not None else None
            conn.request(method, path, body=body, headers=request_headers)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def install_pack(self):
        self.pack.mkdir(parents=True)
        (self.pack / 'skin.css').write_bytes(CSS)
        (self.pack / 'skin.js').write_bytes(JS)

    def configure(self, **options):
        config = {'default_skin': NAME, **options}
        self.config.write_text(json.dumps(config), encoding='utf-8')
        self.config.chmod(0o600)

    def bootstrap(self, payload=None):
        status, _, body = self.call(
            '/internal/auth/bootstrap-ticket', method='POST', payload=payload,
            headers={auth.HEADER_BOARD_TOKEN: self.server.token},
        )
        self.assertEqual(status, 200, body)
        url = urlsplit(json.loads(body)['url'])
        status, headers, _ = self.call(f'{url.path}?{url.query}')
        self.assertEqual(status, 302)
        return headers['Location'], headers['Set-Cookie'].split(';', 1)[0]

    def test_unconfigured_device_returns_original_dashboard(self):
        for path in ('/', TASK_PAGE):
            status, headers, body = self.call(path)
            self.assertEqual((status, body), (200, PAGE.encode()))
            self.assertEqual(headers['X-Frame-Options'], 'DENY')
        for path in (SKIN, SKIN + TASK_PAGE, ASSETS + '/skin.css', ASSETS + '/skin.js'):
            self.assertEqual(self.call(path)[0], 404, path)
        self.assertEqual(self.bootstrap()[0], '/')

    def test_skin_page_task_redirect_and_assets(self):
        self.install_pack()
        self.configure(apply_on_root=True)
        status, headers, body = self.call(SKIN)
        self.assertEqual(status, 200)
        self.assertEqual(headers['X-Frame-Options'], 'DENY')
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
        self.assertEqual(headers['Content-Type'], 'text/html; charset=utf-8')
        injected = '\n'.join((
            f'<meta name="tower-local-skin" content="{NAME}">',
            f'<meta name="tower-local-skin-route" content="{SKIN}">',
            f'<link rel="stylesheet" href="{ASSETS}/skin.css?v={sha256(CSS).hexdigest()[:12]}">',
            f'<script src="{ASSETS}/skin.js?v={sha256(JS).hexdigest()[:12]}"></script>',
            '</head>',
        ))
        self.assertEqual(body, PAGE.replace('</head>', injected, 1).encode())

        status, headers, body = self.call(SKIN + TASK_PAGE)
        self.assertEqual((status, headers['Location'], headers['Cache-Control'], body),
                         (302, f'{SKIN}?task={TASK}', 'no-store', b''))
        for filename, contents, mime in (
            ('skin.css', CSS, 'text/css; charset=utf-8'), ('skin.js', JS, 'text/javascript; charset=utf-8'),
        ):
            status, headers, body = self.call(f'{ASSETS}/{filename}?v=cache-buster')
            self.assertEqual((status, body), (200, contents))
            self.assertEqual(headers['Content-Type'], mime)
            self.assertEqual(headers['Cache-Control'], 'no-cache')
            self.assertEqual(headers['Referrer-Policy'], 'no-referrer')

        (self.pack / 'skin.js').unlink()
        self.assertNotIn(b'/skin.js?v=', self.call(SKIN)[2])
        self.assertEqual(self.call(ASSETS + '/skin.js')[0], 404)
        (self.pack / 'skin.css').unlink()
        self.assertEqual(self.call(SKIN)[0], 404)
        self.assertEqual(self.call(SKIN + TASK_PAGE)[0], 404)

    def test_root_classic_override_and_bootstrap_defaults(self):
        self.install_pack()
        self.assertEqual(self.call(SKIN)[0], 200)
        self.assertEqual(self.call('/')[2], PAGE.encode())
        self.assertEqual(self.bootstrap()[0], '/')

        self.configure(apply_on_root=False)
        self.assertEqual(self.call('/')[2], PAGE.encode())
        self.assertEqual(self.bootstrap()[0], SKIN)

        self.configure(apply_on_root=True, default_open_skin_url=False)
        self.assertEqual(self.bootstrap()[0], '/')
        for path in ('/', TASK_PAGE):
            body = self.call(path)[2]
            self.assertIn(b'<meta name="tower-local-skin" content="peach-cat">', body)
            self.assertNotIn(b'<meta name="tower-local-skin-route"', body)
            self.assertEqual(self.call(path + '?skin=peach-cat&skin=classic')[2], PAGE.encode())

        self.configure(apply_on_root=True, default_open_skin_url=True)
        for request in (None, {}, {'next': '/'}, {'next_path': '/'}):
            self.assertEqual(self.bootstrap(request)[0], SKIN)
        for request in ({'next': TASK_PAGE}, {'next_path': TASK_PAGE}):
            self.assertEqual(self.bootstrap(request)[0], TASK_PAGE)
        (self.pack / 'skin.css').unlink()
        (self.pack / 'skin.js').unlink()
        self.assertEqual(self.bootstrap()[0], '/')

    def test_remote_devices_and_share_guests_always_denied(self):
        self.install_pack()
        common = {auth.HEADER_CONNECTOR_TOKEN: self.server.connector_token}
        remote = {**common, auth.HEADER_REMOTE_PRINCIPAL: auth.REMOTE_PRINCIPAL_VALUE,
                  auth.HEADER_REMOTE_DEVICE_ID: 'A' * 43}
        guest = {**common, auth.HEADER_REMOTE_PRINCIPAL: auth.SHARE_GUEST_PRINCIPAL_VALUE,
                 auth.HEADER_SHARE_ID: self.share_id}
        for enforce in (False, True):
            self.server.auth.enforce = enforce
            for headers in (remote, guest):
                for method in ('GET', 'HEAD'):
                    for path in (SKIN, SKIN + TASK_PAGE, ASSETS + '/skin.css', ASSETS + '/skin.js'):
                        with self.subTest(enforce=enforce, method=method, path=path):
                            status, _, body = self.call(path, method=method, headers=headers)
                            self.assertEqual(status, 403)
                            if method == 'GET':
                                self.assertEqual(json.loads(body)['error'], 'forbidden')
        self.share_store.get_active_by_id_str.assert_called_with(self.share_id)

    def test_enforcement_requires_browser_cookie_for_get_and_head(self):
        self.install_pack()
        self.server.auth.enforce = True
        _, cookie = self.bootstrap()
        tool_headers = {auth.HEADER_BOARD_TOKEN: self.server.token}
        browser_headers = {'Cookie': cookie}
        for path, expected in ((SKIN, 200), (SKIN + TASK_PAGE, 302), (ASSETS + '/skin.css', 200),
                               (ASSETS + '/skin.js', 200)):
            for method in ('GET', 'HEAD'):
                with self.subTest(path=path, method=method):
                    status, headers, body = self.call(path, method=method)
                    self.assertEqual(status, 401)
                    self.assertEqual(self.call(path, method=method, headers=tool_headers)[0], 401)
                    if path.startswith(SKIN):
                        self.assertEqual(headers['Content-Type'], 'text/html; charset=utf-8')
                    else:
                        self.assertEqual(headers['Content-Type'], 'application/json; charset=utf-8')
                        if method == 'GET':
                            self.assertEqual(json.loads(body)['error'], 'authentication_required')
                    status, _, body = self.call(path, method=method, headers=browser_headers)
                    self.assertEqual(status, expected)
                    if method == 'HEAD':
                        self.assertEqual(body, b'')

    def test_invalid_paths_and_corrupt_config_fail_closed(self):
        self.install_pack()
        self.configure(apply_on_root=True)
        self.config.write_bytes(b'{bad json')
        self.assertEqual(self.call('/')[2], PAGE.encode())
        self.assertEqual(self.bootstrap()[0], '/')
        for path in ('/skin/PEACH-CAT', '/skin/../peach-cat', '/skin/%2e%2e/peach-cat',
                     SKIN + '/tasks/not-a-uuid', SKIN + '/preview-frame.html',
                     ASSETS + '/skin.html', ASSETS + '/../skin.css', ASSETS + '/visual-sandbox.html'):
            self.assertEqual(self.call(path)[0], 404, path)


class LocalSkinCLITest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.data_dir = self.folder / 'data'
        self.source = self.folder / NAME
        self.source.mkdir()
        self.config = self.data_dir / 'local-ui.json'

    def cli(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, str(ROOT / 'scripts' / 'local_skin.py'), *map(str, args),
             '--data-dir', str(self.data_dir)],
            env={**os.environ, identity.ENV_PORT: '50999'}, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        return result.stdout

    def test_install_enable_disable_status_and_permissions(self):
        (self.source / 'skin.css').write_bytes(CSS)
        (self.source / 'skin.js').write_bytes(JS)
        self.assertEqual(self.cli('install', self.source).strip(), f'http://127.0.0.1:50999{SKIN}')
        self.assertFalse(self.config.exists())
        self.assertEqual(json.loads(self.cli('status'))['installed_skins'], [NAME])
        self.cli('install', self.source, '--name', NAME, '--default', '--no-apply-on-root')
        self.assertEqual(local_skins.default_open_path(self.data_dir), SKIN)
        self.assertIsNone(local_skins.root_skin_name(self.data_dir))

        destination = self.data_dir / 'local-skins' / NAME
        for path in (self.data_dir, destination.parent, destination):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        for path in (self.config, destination / 'skin.css', destination / 'skin.js'):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual((destination / 'skin.css').read_bytes(), CSS)
        self.assertEqual((destination / 'skin.js').read_bytes(), JS)

        self.cli('enable', NAME, '--apply-on-root')
        status = json.loads(self.cli('status'))
        self.assertEqual(status['default_open_path'], SKIN)
        self.assertIs(status['apply_on_root'], True)
        self.cli('enable', NAME, '--no-apply-on-root')
        self.assertIsNone(local_skins.root_skin_name(self.data_dir))
        self.cli('install', self.source, '--default')
        self.assertEqual(local_skins.root_skin_name(self.data_dir), NAME)

        (self.source / 'skin.js').unlink()
        self.cli('install', self.source)
        self.assertFalse((destination / 'skin.js').exists())
        self.cli('disable')
        self.cli('disable')
        self.assertEqual(json.loads(self.cli('status')), {'installed_skins': [NAME], 'default_open_path': None})
        self.assertTrue(local_skins.skin_exists(NAME, self.data_dir))

    def test_install_rejects_invalid_source_without_creating_config(self):
        self.cli('install', self.source, '--default', success=False)
        (self.source / 'skin.js').write_bytes(JS)
        self.cli('install', self.source, '--name', '../bad', success=False)
        (self.source / 'skin.css').symlink_to(self.source / 'skin.js')
        self.cli('install', self.source, '--default', success=False)
        self.cli('enable', NAME, success=False)
        self.assertFalse(self.data_dir.exists())
