"""Tests for zero-dependency Ed25519 signing, OTA runtime updater, publisher CLI, anti-downgrade, rollback, and admin HTTP endpoints."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import publish_runtime_update
from tatai import identity, paths, storage
from tatai.core import board as core_board, ed25519_sig, runtime_updater, teams
from tatai.install import app_installer, rename_switch
from tatai.web import handler as web_handler, routes as web_routes

REMOTE_DEVICE_ID = 'B' * 43


def _make_fake_project(root: Path, marker_text: str) -> Path:
    """Create a minimal valid Tower project tree accepted by `app_installer.assemble_bundle_payload`."""
    for rel, content in [
        ('README.md', f'Tower {marker_text}\n'),
        ('scripts/server.py', f'MARKER = {marker_text!r}\n'),
        ('scripts/service_control.py', f'# control {marker_text}\n'),
        ('scripts/service_runtime.py', 'VERSION = "1.0"\n'),
        ('tatai/__init__.py', ''),
        ('tatai/identity.py', (ROOT / 'tatai/identity.py').read_text(encoding='utf-8')),
        ('macos/Sources/TataiKit/Identity.swift', (ROOT / 'macos/Sources/TataiKit/Identity.swift').read_text(encoding='utf-8')),
        ('tatai/core/__init__.py', ''),
        ('tatai/core/sample.py', f'DATA = {marker_text!r}\n'),
        ('assets/dashboard.html', f'<html><body>{marker_text}</body></html>\n'),
        ('plugins/session-board/.codex-plugin/plugin.json', '{"name": "session-board", "version": "1.0.0"}\n'),
        ('plugins/session-board/hooks/hooks.json', '{"hooks": {}}\n'),
        ('plugins/session-board/scripts/run-python.sh', '#!/bin/sh\nexit 0\n'),
    ]:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding='utf-8')
    os.chmod(root / 'plugins' / 'session-board' / 'scripts' / 'run-python.sh', 0o755)
    return root


def _make_fake_bundle(bundle_resources: Path, project_root: Path, *, app_version: str = '1.0.0', py_tag: str = 'py-v1') -> tuple[Path, Path]:
    """Build a fake `Contents/Resources/` tree using `app_installer.assemble_bundle`."""
    app_installer.assemble_bundle(
        project_root,
        bundle_resources,
        app_version=app_version,
        use_local_python_shim=True,
        shim_python=sys.executable,
    )
    return bundle_resources / 'payload', bundle_resources / 'python' / 'bin' / 'python3'


class _StaticReleaseServer:
    """Loopback HTTP server serving `latest.json` and `.tar.gz` files from a temp directory."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.requests: list[str] = []

        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append(self.path)
                rel = self.path.lstrip('/').split('?', 1)[0]
                target = (outer.directory / rel).resolve()
                if outer.directory.resolve() not in target.parents and target != outer.directory.resolve():
                    self.send_response(403)
                    self.end_headers()
                    return
                if not target.is_file():
                    self.send_response(404)
                    self.end_headers()
                    return
                body = target.read_bytes()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        self.server = HTTPServer(('127.0.0.1', 0), _Handler)
        self.port = self.server.server_port
        self.base_url = f'http://127.0.0.1:{self.port}/'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class Ed25519Test(unittest.TestCase):
    def test_rfc8032_official_vectors(self):
        # RFC 8032 Section 7.1 TEST 1 (empty message)
        sk1 = bytes.fromhex('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60')
        pk1 = bytes.fromhex('d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a')
        sig1 = bytes.fromhex(
            'e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155'
            '5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b'
        )
        self.assertEqual(ed25519_sig.public_key_from_seed(sk1), pk1)
        self.assertEqual(ed25519_sig.sign(sk1, b''), sig1)
        self.assertTrue(ed25519_sig.verify(pk1, b'', sig1))
        self.assertFalse(ed25519_sig.verify(pk1, b'x', sig1))

        # RFC 8032 Section 7.1 TEST 2 (1-byte message 0x72)
        sk2 = bytes.fromhex('4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb')
        pk2 = bytes.fromhex('3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c')
        sig2 = bytes.fromhex(
            '92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da'
            '085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00'
        )
        self.assertEqual(ed25519_sig.public_key_from_seed(sk2), pk2)
        self.assertEqual(ed25519_sig.sign(sk2, b'\x72'), sig2)
        self.assertTrue(ed25519_sig.verify(pk2, b'\x72', sig2))

        # RFC 8032 Section 7.1 TEST 3 (2-byte message 0xaf82)
        sk3 = bytes.fromhex('c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7')
        pk3 = bytes.fromhex('fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025')
        sig3 = bytes.fromhex(
            '6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac'
            '18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a'
        )
        self.assertEqual(ed25519_sig.public_key_from_seed(sk3), pk3)
        self.assertEqual(ed25519_sig.sign(sk3, b'\xaf\x82'), sig3)
        self.assertTrue(ed25519_sig.verify(pk3, b'\xaf\x82', sig3))

    def test_manifest_sign_verify_and_tamper_rejection(self):
        seed, pub = ed25519_sig.generate_keypair()
        manifest = {
            'schema': 1,
            'channel': 'stable',
            'version': '2.1.0',
            'build': 42,
            'content_hash': 'a' * 64,
        }
        signed = dict(manifest, signature=ed25519_sig.sign_manifest(seed, manifest))
        self.assertTrue(ed25519_sig.verify_manifest(pub, signed))
        tampered = dict(signed, version='2.1.1')
        self.assertFalse(ed25519_sig.verify_manifest(pub, tampered))
        _, other_pub = ed25519_sig.generate_keypair()
        self.assertFalse(ed25519_sig.verify_manifest(other_pub, signed))


class RuntimeUpdaterEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='tatai-ota-test-')
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / 'data'
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.seed, self.pub = ed25519_sig.generate_keypair()

        # Install initial bundle v1.0.0 into data_dir
        tower = patch.object(app_installer, 'identity', SimpleNamespace(**rename_switch.TOWER_TARGET_IDENTITY))
        tower.start()
        self.addCleanup(tower.stop)
        self.proj_v1 = _make_fake_project(self.root / 'proj_v1', 'release-v1')
        rename_switch.apply_identity_profile(self.proj_v1, profile='tower')
        self.bundle_v1 = self.root / 'App1.app' / 'Contents' / 'Resources'
        _, self.py_v1 = _make_fake_bundle(self.bundle_v1, self.proj_v1)
        self.v1_install = app_installer.install_or_upgrade_from_bundle(
            self.bundle_v1,
            self.data_dir,
            installed_by='1.0.0',
        )

        # Mark bundled app mode via env for updater tests (must precede local-HTTP manifest self-verify)
        self.env_patch = patch.dict(os.environ, {
            'TOWER_UPDATE_ALLOW_LOCAL_HTTP': '1',
            'TOWER_APP_MODE': 'bundled',
            'TOWER_APP_SHELL_VERSION': '1.0.0',
        })
        self.env_patch.start()

        # Build signed OTA release v1.1.0 into release_dir
        self.proj_v2 = _make_fake_project(self.root / 'proj_v2', 'release-v2')
        self.release_dir = self.root / 'releases'
        self.release_dir.mkdir(parents=True, exist_ok=True)
        self.http_srv = _StaticReleaseServer(self.release_dir)
        self.feed_url = self.http_srv.base_url + 'latest.json'
        self.v2_built = publish_runtime_update.build_signed_runtime_release(
            project_root=self.proj_v2,
            out_dir=self.release_dir,
            seed=self.seed,
            version='1.1.0',
            build_number=2026121101,
            cdn_base=self.http_srv.base_url.rstrip('/'),
            min_shell_version='1.0.0',
            min_python_version='3.9.0',
            dmg_url='https://jofun.net/tower/releases/Tower-latest.dmg',
            notes='自动热更新测试版',
        )

    def tearDown(self):
        self.env_patch.stop()
        self.http_srv.close()
        self.tmp.cleanup()

    def test_publisher_converts_source_and_plugins_without_editing_checkout(self):
        src = self.proj_v2 / 'tatai/identity.py'
        self.assertEqual(src.read_bytes(), (ROOT / 'tatai/identity.py').read_bytes())
        self.assertTrue((self.proj_v2 / 'plugins/session-board').is_dir())
        with tarfile.open(self.v2_built['archive_path']) as archive:
            payload = archive.extractfile('payload/tatai/identity.py').read()
            self.assertEqual(payload, (self.proj_v1 / 'tatai/identity.py').read_bytes())
            plugin = json.load(archive.extractfile('plugins/tower/.codex-plugin/plugin.json'))
            self.assertEqual(plugin['name'], 'tower')
            self.assertFalse(any(name.startswith('plugins/session-board') for name in archive.getnames()))

    def test_wrong_identity_cannot_replace_live_runtime_even_with_valid_manifest(self):
        stage = self.root / 'wrong-profile'
        info = app_installer.assemble_bundle_payload(self.proj_v2, stage / 'payload')
        locator = self.data_dir / 'runtime-location.json'
        before = locator.read_bytes()
        with self.assertRaisesRegex(app_installer.AppInstallError, 'SERVICE'):
            app_installer.stage_and_activate_ota_runtime(
                stage, self.data_dir, expected_content_hash=info['manifest_hash'], release_version='1.1.0',
            )
        self.assertEqual(locator.read_bytes(), before)
        self.assertFalse((self.data_dir / 'runtime/pending-ota-switch.json').exists())

    def test_bad_cached_package_is_not_offered_for_switch(self):
        updater = runtime_updater.RuntimeUpdater(
            data_dir=self.data_dir, runtime_info={'root': self.v1_install['release_root']},
            feed_url=self.feed_url, public_key=self.pub,
        )
        stage = self.root / 'legacy'
        app_installer.assemble_bundle_payload(self.proj_v2, stage / 'payload')
        with patch.object(updater, '_stage_verified_archive', return_value=stage):
            result = updater.check_now(auto_apply_if_idle=False)
        self.assertEqual(result['state'], 'error')
        self.assertIn('SERVICE', result['error'])
        self.assertFalse(result['ready_to_apply'])

    def test_relaunch_rejects_newer_ota_with_legacy_identity(self):
        data = self.data_dir
        stage = self.root / 'legacy'
        info = app_installer.assemble_bundle_payload(self.proj_v2, stage / 'payload')
        root = data / 'runtime/releases' / info['manifest_hash']
        (stage / 'payload').rename(root)
        path = data / 'runtime-location.json'
        locator = json.loads(path.read_text())
        locator.update(source='ota', version='1.1.0', root=str(root), content_hash=root.name)
        path.write_text(json.dumps(locator))
        result = app_installer.install_or_upgrade_from_bundle(self.bundle_v1, data, installed_by='1.0.0')
        self.assertFalse(result.get('preserved_ota'))
        self.assertEqual(json.loads(path.read_text())['root'], self.v1_install['release_root'])

    def test_url_rejects_non_https_without_test_flag(self):
        with patch.dict(os.environ, {'TOWER_UPDATE_ALLOW_LOCAL_HTTP': '0'}):
            with self.assertRaises(runtime_updater.RuntimeUpdateError):
                runtime_updater.validate_release_url('http://127.0.0.1:8080/latest.json')
            with self.assertRaises(runtime_updater.RuntimeUpdateError):
                runtime_updater.validate_release_url('http://jofun.net/tower/releases/latest.json')
            self.assertEqual(
                runtime_updater.validate_release_url('https://jofun.net/tower/releases/latest.json'),
                'https://jofun.net/tower/releases/latest.json',
            )

    def test_fail_closed_without_public_key_and_on_bad_signature(self):
        updater_no_key = runtime_updater.RuntimeUpdater(
            data_dir=self.data_dir,
            runtime_info={'root': self.v1_install['release_root'], 'version': '1.0.0'},
            feed_url=self.feed_url,
            public_key=None,
        )
        with patch.object(runtime_updater, 'PINNED_UPDATE_PUBLIC_KEY_HEX', ''):
            with patch.dict(os.environ, {'TOWER_UPDATE_PUBLIC_KEY': ''}):
                res = updater_no_key.check_now()
        self.assertEqual(res['state'], 'unconfigured')
        self.assertEqual(self.http_srv.requests, [])

        _, wrong_pub = ed25519_sig.generate_keypair()
        updater_wrong = runtime_updater.RuntimeUpdater(
            data_dir=self.data_dir,
            runtime_info={'root': self.v1_install['release_root'], 'version': '1.0.0'},
            feed_url=self.feed_url,
            public_key=wrong_pub,
        )
        res = updater_wrong.check_now()
        self.assertEqual(res['state'], 'error')
        self.assertIn('签名', res['error'])

    def test_rejects_tampered_archive_and_unsafe_tar_members(self):
        # Corrupt the archive after manifest signing
        archive_path = Path(self.v2_built['archive_path'])
        original = archive_path.read_bytes()
        archive_path.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))
        updater = runtime_updater.RuntimeUpdater(
            data_dir=self.data_dir,
            runtime_info={'root': self.v1_install['release_root'], 'version': '1.0.0'},
            feed_url=self.feed_url,
            public_key=self.pub,
        )
        res = updater.check_now()
        self.assertEqual(res['state'], 'error')
        self.assertIn('SHA-256', res['error'])
        archive_path.write_bytes(original)

        # Unsafe tar with symlink and path traversal
        for bad_kind in ('traversal', 'symlink'):
            bad_tar = self.root / f'bad-{bad_kind}.tar.gz'
            with tarfile.open(bad_tar, 'w:gz') as tf:
                if bad_kind == 'traversal':
                    info = tarfile.TarInfo('../evil.txt')
                    info.size = 3
                    tf.addfile(info, io.BytesIO(b'bad'))
                else:
                    info = tarfile.TarInfo('payload/link')
                    info.type = tarfile.SYMTYPE
                    info.linkname = '/etc/passwd'
                    tf.addfile(info)
            with self.assertRaises(runtime_updater.RuntimeUpdateError):
                runtime_updater._safe_extract_tar_gz(bad_tar, self.root / f'out-{bad_kind}')

    def test_shell_upgrade_required_never_hot_applies(self):
        with patch.dict(os.environ, {'TOWER_APP_SHELL_VERSION': '0.9.0'}):
            updater = runtime_updater.RuntimeUpdater(
                data_dir=self.data_dir,
                runtime_info={'root': self.v1_install['release_root'], 'version': '1.0.0'},
                feed_url=self.feed_url,
                public_key=self.pub,
            )
            res = updater.check_now(auto_apply_if_idle=True)
        self.assertEqual(res['state'], 'shell_upgrade_required')
        self.assertTrue(res['shell_upgrade_required'])
        self.assertEqual(res['dmg_url'], 'https://jofun.net/tower/releases/Tower-latest.dmg')
        self.assertFalse((self.data_dir / 'runtime' / 'pending-ota-switch.json').exists())
        locator = json.loads((self.data_dir / 'runtime-location.json').read_text(encoding='utf-8'))
        self.assertEqual(locator['content_hash'], self.v1_install['content_hash'])

    def test_idle_guard_defers_while_active_team_then_applies_preserves_ota_and_rolls_back(self):
        updater = runtime_updater.RuntimeUpdater(
            data_dir=self.data_dir,
            runtime_info={'root': self.v1_install['release_root'], 'version': '1.0.0'},
            feed_url=self.feed_url,
            public_key=self.pub,
        )
        # Simulate an active multi-agent team run blocking idle switch
        fake_active = [{'session_id': 'sess-1', 'title': 'Team Run', 'active_role_id': 'coder', 'active_role_name': 'Coder'}]
        with patch.object(runtime_updater.install_guards, 'list_active_team_runs', return_value=fake_active):
            busy_res = updater.check_now(auto_apply_if_idle=True)
        self.assertEqual(busy_res['state'], 'waiting_idle')
        self.assertTrue(busy_res['ready_to_apply'])
        self.assertIn('多 Agent', busy_res['busy_reason'])
        self.assertFalse((self.data_dir / 'runtime' / 'pending-ota-switch.json').exists())

        # Once idle, try_apply_staged activates OTA release cleanly
        with patch.object(runtime_updater.install_guards, 'list_active_team_runs', return_value=[]):
            applied = updater.try_apply_staged(force=False)
        self.assertEqual(applied['state'], 'restarting')

        locator = json.loads((self.data_dir / 'runtime-location.json').read_text(encoding='utf-8'))
        self.assertEqual(locator['source'], 'ota')
        self.assertEqual(locator['version'], '1.1.0')
        self.assertEqual(locator['content_hash'], self.v2_built['content_hash'])

        pending = runtime_updater.read_pending_runtime_switch(
            self.data_dir, current_root=self.v1_install['release_root'],
        )
        self.assertIsNotNone(pending)
        self.assertEqual(pending['version'], '1.1.0')
        self.assertEqual(pending['content_hash'], self.v2_built['content_hash'])
        self.assertTrue(Path(pending['report_dir']).is_dir())

        # Anti-downgrade: relaunching Tower.app v1.0.0 must preserve the newer OTA v1.1.0 release!
        relaunch = app_installer.install_or_upgrade_from_bundle(
            self.bundle_v1,
            self.data_dir,
            installed_by='1.0.0',
        )
        self.assertEqual(relaunch['content_hash'], self.v2_built['content_hash'])
        self.assertTrue(relaunch.get('preserved_ota'))

        # Clearing pending switch once the new release boots
        self.assertTrue(
            runtime_updater.clear_pending_switch_if_active(self.data_dir, current_root=pending['runtime_root'])
        )
        self.assertIsNone(runtime_updater.read_pending_runtime_switch(self.data_dir))

        # Rollback using the standard -app-install backup report restores v1.0.0 cleanly!
        rb = app_installer.rollback_app_runtime(self.data_dir, report_dir=Path(pending['report_dir']))
        self.assertEqual(rb['release_root'], self.v1_install['release_root'])
        locator_after_rb = json.loads((self.data_dir / 'runtime-location.json').read_text(encoding='utf-8'))
        self.assertEqual(locator_after_rb['content_hash'], self.v1_install['content_hash'])

        # Upgrading to a newer .app bundle (v2.0.0) cleanly replaces any older OTA release
        proj_v3 = _make_fake_project(self.root / 'proj_v3', 'release-v3')
        rename_switch.apply_identity_profile(proj_v3, profile='tower')
        bundle_v3 = self.root / 'App3.app' / 'Contents' / 'Resources'
        _make_fake_bundle(bundle_v3, proj_v3, app_version='2.0.0')
        upgraded_bundle = app_installer.install_or_upgrade_from_bundle(
            bundle_v3, self.data_dir, installed_by='2.0.0',
        )
        self.assertNotEqual(upgraded_bundle['content_hash'], self.v1_install['content_hash'])
        self.assertFalse(upgraded_bundle.get('preserved_ota', False))
        marker = self.data_dir / 'runtime/pending-ota-switch.json'
        marker.write_text(json.dumps({'release_root': pending['runtime_root'], 'python': pending['python']}))
        self.assertIsNone(runtime_updater.read_pending_runtime_switch(self.data_dir))


class RuntimeUpdaterHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='tatai-ota-http-')
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / 'data'
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.seed, self.pub = ed25519_sig.generate_keypair()

        tower = patch.object(app_installer, 'identity', SimpleNamespace(**rename_switch.TOWER_TARGET_IDENTITY))
        tower.start()
        self.addCleanup(tower.stop)
        self.proj_v1 = _make_fake_project(self.root / 'proj_v1', 'http-v1')
        rename_switch.apply_identity_profile(self.proj_v1, profile='tower')
        self.bundle_v1 = self.root / 'App1.app' / 'Contents' / 'Resources'
        _, self.py_v1 = _make_fake_bundle(self.bundle_v1, self.proj_v1)
        self.v1_install = app_installer.install_or_upgrade_from_bundle(
            self.bundle_v1, self.data_dir, installed_by='1.0.0',
        )

        self.proj_v2 = _make_fake_project(self.root / 'proj_v2', 'http-v2')
        self.release_dir = self.root / 'releases'
        self.release_dir.mkdir(parents=True, exist_ok=True)
        self.http_srv = _StaticReleaseServer(self.release_dir)
        self.feed_url = self.http_srv.base_url + 'latest.json'
        self.patchers = [
            patch.object(paths, 'DATA_DIR', self.data_dir),
            patch.object(web_routes, 'RUNTIME', {
                'version': '1.0.0',
                'root': self.v1_install['release_root'],
                'pid': os.getpid(),
                'python': self.v1_install['python'],
                'data_dir': str(self.data_dir),
            }),
            patch.object(core_board, 'observation_boundary', return_value=time.time() - 60),
            patch.dict(os.environ, {
                'TOWER_UPDATE_ALLOW_LOCAL_HTTP': '1',
                'TOWER_APP_MODE': 'bundled',
                'TOWER_APP_SHELL_VERSION': '1.0.0',
                'TOWER_UPDATE_FEED_URL': self.feed_url,
                'TOWER_UPDATE_PUBLIC_KEY': self.pub.hex(),
            }),
        ]
        for p in self.patchers:
            p.start()
        self.v2_built = publish_runtime_update.build_signed_runtime_release(
            project_root=self.proj_v2,
            out_dir=self.release_dir,
            seed=self.seed,
            version='1.2.0',
            build_number=2026121102,
            cdn_base=self.http_srv.base_url.rstrip('/'),
            min_shell_version='1.0.0',
        )

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.auth.enforce = True
        self.port = self.board.server_port
        self.origin = f'http://127.0.0.1:{self.port}'
        self.cookie_header = f'session_board_auth={self.board.auth.issue_session_cookie_value()}'
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=2)
        for p in reversed(self.patchers):
            p.stop()
        self.http_srv.close()
        self.tmp.cleanup()

    def _req(self, method, path, *, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode('utf-8'))
        conn.close()
        return resp.status, data

    def test_admin_update_endpoints_security_and_lifecycle(self):
        local_headers = {'Cookie': self.cookie_header, 'Origin': self.origin}

        # Remote device and bad-origin requests are strictly rejected with 403
        remote_headers = {
            'X-Tatai-Principal': 'remote-device',
            'X-Tatai-Device-Id': REMOTE_DEVICE_ID,
            'X-Tatai-Connector-Token': self.board.connector_token,
        }
        st_rem, _ = self._req('GET', '/api/admin/update', headers=remote_headers)
        self.assertEqual(st_rem, 403)
        st_bad_origin, _ = self._req(
            'PUT', '/api/admin/update/settings',
            body={'auto_update_enabled': False},
            headers={'Cookie': self.cookie_header, 'Origin': 'https://evil.example'},
        )
        self.assertEqual(st_bad_origin, 403)

        # Toggle auto_update_enabled OFF first so check stages without switching yet
        st_put, d_put = self._req(
            'PUT', '/api/admin/update/settings',
            body={'auto_update_enabled': False},
            headers=local_headers,
        )
        self.assertEqual(st_put, 200)
        self.assertFalse(d_put['auto_update_enabled'])

        # Check update stages v1.2.0 and enters ready_to_apply
        st_chk, d_chk = self._req('POST', '/api/admin/update/check', body={}, headers=local_headers)
        self.assertEqual(st_chk, 200)
        self.assertEqual(d_chk['state'], 'ready_to_apply')
        self.assertTrue(d_chk['ready_to_apply'])
        self.assertEqual(d_chk['latest_version'], '1.2.0')

        # Summary exposes the update block
        st_sum, d_sum = self._req('GET', '/api/summary', headers={'X-Board-Token': self.board.token})
        self.assertEqual(st_sum, 200)
        self.assertEqual(d_sum['update']['state'], 'ready_to_apply')
        self.assertEqual(d_sum['update']['latest_version'], '1.2.0')

        # Apply returns 409 if an active team run is present
        with patch.object(runtime_updater.install_guards, 'list_active_team_runs', return_value=[{'session_id': 's1'}]):
            st_busy, d_busy = self._req('POST', '/api/admin/update/apply', body={'force': False}, headers=local_headers)
        self.assertEqual(st_busy, 409)
        self.assertEqual(d_busy['error'], 'host_busy')

        # Apply succeeds once idle and `/health?scope=runtime` reports `pending_runtime_switch`
        with patch.object(runtime_updater.install_guards, 'list_active_team_runs', return_value=[]):
            st_app, d_app = self._req('POST', '/api/admin/update/apply', body={'force': False}, headers=local_headers)
        self.assertEqual(st_app, 200)
        self.assertEqual(d_app['state'], 'restarting')

        st_h, d_h = self._req('GET', '/health?scope=runtime')
        self.assertEqual(st_h, 200)
        self.assertIn('pending_runtime_switch', d_h)
        self.assertEqual(d_h['pending_runtime_switch']['version'], '1.2.0')

        # Internal menu-bar trigger requires X-Board-Token
        st_int_denied, _ = self._req('POST', '/internal/update/check', body={}, headers=local_headers)
        self.assertEqual(st_int_denied, 403)
        st_int_ok, d_int = self._req(
            'POST', '/internal/update/check', body={}, headers={'X-Board-Token': self.board.token},
        )
        self.assertEqual(st_int_ok, 200)
        self.assertEqual(d_int['state'], 'up_to_date')


if __name__ == '__main__':
    unittest.main()
