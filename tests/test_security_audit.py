"""Full-chain red-team adversarial security test suite for Tatai v1.0 (M5-4).

Tests executable attacks across all four threat surfaces:
  1. Local HTTP auth & access control (enforced auth, single-use bootstrap replay,
     expired ticket, open redirects, forged X-Tatai-* headers under both enforce=True
     and enforce=False, DNS rebinding via Host header, cross-site CSRF via Origin);
  2. File preview & static asset path traversal (../../, %2e%2e, %2f, NUL, workspace
     symlink escape to ~/.ssh & board secrets/DBs, FIFO non-blocking DoS prevention,
     25 MB size bomb, binary-as-text detection, HTML/JS forced attachment + sandbox CSP,
     SVG sandbox CSP + nosniff);
  3. Managed relay E2EE, pairing & connector whitelist (nonce uniqueness, replay/reorder
     rejection, ciphertext/AAD tampering, reflection attack via directional keys,
     pairing secret single-use/expiry & transcript-bound SAS, T18 forged unauthenticated
     REVOKED must not delete keys, whitelist path normalization & CRLF/duplicate-header
     smuggling, remote_cap enforcement on session overrides & approval decisions);
  4. Hook injection, XSS, Bidi/ANSI spoofing, Feishu card injection & secret scrubbing
     (clean_text stripping Bidi RLO & ANSI OSC/CSI, DOMPurify/no-innerHTML checks,
     Feishu plain_text isolation against <at id=all> & javascript: URLs, Secret/scrub()
     redaction, and 0600 / symlink-refusal storage invariants).
"""
import http.client
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_sessions as agy_sessions  # noqa: E402
import antigravity_statusline  # noqa: E402
import claude_statusline  # noqa: E402
import confirmation_gate  # noqa: E402
import file_preview  # noqa: E402
import folder_picker  # noqa: E402
import session_hosts  # noqa: E402
from tatai import paths  # noqa: E402
from tatai.core import board as core_board  # noqa: E402
from tatai.core import permissions as core_permissions  # noqa: E402
from tatai.core.approvals import ApprovalStore, model as amodel, policy as apolicy  # noqa: E402
from tatai.hosts.antigravity import app as antigravity_app  # noqa: E402
from tatai.integrations.feishu import cards as feishu_cards  # noqa: E402
from tatai.integrations.feishu import config as feishu_config  # noqa: E402
from tatai.integrations.feishu import errors as feishu_errors  # noqa: E402
from tatai.integrations.feishu import settings as feishu_settings  # noqa: E402
from tatai.remote import crypto_available  # noqa: E402
from tatai.storage import db as storage_db  # noqa: E402
from tatai.storage.errors import UnsafeStoragePathError  # noqa: E402
from tatai.web import auth as web_auth  # noqa: E402
from tatai.web import handler as web_handler  # noqa: E402

if crypto_available():
    from tatai.remote import routes as remote_routes  # noqa: E402
    from tatai.remote.constants import ErrorCode  # noqa: E402
    from tatai.remote.device_store import PersistentDeviceRegistry  # noqa: E402
    from tatai.remote.errors import RelayProtocolError  # noqa: E402
    from tatai.remote.forward import LocalForwarder, _Exchange  # noqa: E402
    from tatai.remote.handshake import AgentHandshake, DeviceHandshake  # noqa: E402
    from tatai.remote.identity_store import IdentityStore  # noqa: E402
    from tatai.remote.keys import Identity, SystemRandomness  # noqa: E402
    from tatai.remote.pairing import AgentPairing, DevicePairing, PairingOffer, parse_pairing_link  # noqa: E402
    from tatai.remote.schedule import agent_id_for, device_id_for  # noqa: E402
    from tatai.remote.session import RecordLayer  # noqa: E402
    from tatai.remote import settings as remote_settings  # noqa: E402
    from tatai.remote.storage import StorageError  # noqa: E402
    from tatai.remote.wire import b64url_encode  # noqa: E402

SID = '55555555-5555-4555-8555-555555555501'
SVG_XSS = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(1)</script></svg>'
HTML_XSS = b'<!doctype html><html><body><script>fetch("/api/sessions")</script></body></html>'


class _BoardServerMixin:
    """Spin up an isolated real HTTP Board server for adversarial tests."""

    def start_isolated_board(self, *, enforce_auth=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.data = self.root / 'data'
        self.gemini = self.home / '.gemini'
        self.workspace = self.home / 'cdProjects' / 'audit-app'
        self.home.mkdir()
        self.data.mkdir(mode=0o700)
        self.gemini.mkdir()
        self.workspace.mkdir(parents=True)

        self.board_token = 'a' * 64
        web_auth.write_private_text(self.data / 'token', self.board_token + '\n')
        self.connector_token = 'c' * 64
        web_auth.write_private_text(self.data / web_auth.CONNECTOR_TOKEN_FILENAME, self.connector_token + '\n')
        web_auth.write_private_text(
            self.data / web_auth.AUTH_SETTINGS_FILENAME,
            json.dumps({'enforce': enforce_auth}),
        )

        self.native = '66666666-6666-4666-8666-666666666601'
        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(agy_sessions, 'GEMINI_HOME', self.gemini),
            patch.object(Path, 'home', return_value=self.home),
            patch.dict(os.environ, {'TATAI_AUTH_ENFORCE': '1' if enforce_auth else '0'}, clear=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board_token = self.board.token
        web_auth.write_private_text(self.data / 'token', self.board_token + '\n')
        self.port = self.board.server_address[1]
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

        self.sid = session_hosts.register('antigravity', self.native, str(self.workspace))
        with self.board.lock:
            self.board.sessions[self.sid] = {
                'session_id': self.sid,
                'provider': 'antigravity',
                'native_session_id': self.native,
                'cwd': str(self.workspace),
                'project_name': 'audit-app',
                'title': 'Audit Session',
                'status': 'completed',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
            }

    def raw_request(self, method, path, *, headers=None, body=None, timeout=5):
        hdrs = {'Host': f'127.0.0.1:{self.port}'}
        if headers:
            hdrs.update(headers)
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, raw
        finally:
            conn.close()

    def mint_browser_cookie(self):
        status, _, raw = self.raw_request(
            'POST',
            '/internal/auth/bootstrap-ticket',
            headers={web_auth.HEADER_BOARD_TOKEN: self.board_token, 'Content-Type': 'application/json'},
            body=b'{}',
        )
        self.assertEqual(status, 200, raw)
        boot_url = json.loads(raw)['url']
        parts = urlsplit(boot_url)
        boot_path = parts.path + ('?' + parts.query if parts.query else '')
        status, hdrs, _ = self.raw_request('GET', boot_path)
        self.assertEqual(status, 302)
        set_cookie = hdrs.get('set-cookie', '')
        self.assertIn('HttpOnly', set_cookie)
        self.assertIn('SameSite=Strict', set_cookie)
        return set_cookie.split(';', 1)[0]


class Surface1AuthAndAccessControlTests(_BoardServerMixin, unittest.TestCase):
    """Attack surface 1: local auth enforcement, bootstrap replay, open redirect, header forgery, DNS rebinding, CSRF."""

    def test_enforced_auth_blocks_unauthenticated_api_and_internal_routes(self):
        self.start_isolated_board(enforce_auth=True)
        for method, path in (
            ('GET', '/api/sessions'),
            ('GET', '/api/permissions'),
            ('GET', '/api/approvals'),
            ('GET', '/api/feishu/status'),
            ('GET', '/api/remote/status'),
            ('POST', '/internal/auth/bootstrap-ticket'),
            ('GET', '/internal/service/activity'),
            ('POST', '/api/hook'),
        ):
            st, _, _ = self.raw_request(method, path, body=b'{}' if method == 'POST' else None)
            self.assertIn(st, (401, 403), f'unauthenticated {method} {path} returned {st}')

        # Browser cookie can access /api/*, but NEVER /internal/* or /api/hook
        cookie = self.mint_browser_cookie()
        st_api, _, _ = self.raw_request('GET', '/api/sessions', headers={'Cookie': cookie})
        self.assertEqual(st_api, 200)
        for method, path in (('POST', '/internal/auth/bootstrap-ticket'), ('GET', '/internal/service/activity'), ('POST', '/api/hook')):
            st_int, _, _ = self.raw_request(
                method,
                path,
                headers={'Cookie': cookie, 'Origin': f'http://127.0.0.1:{self.port}', 'Content-Type': 'application/json'},
                body=b'{}' if method == 'POST' else None,
            )
            self.assertEqual(st_int, 403, f'browser cookie must not access {method} {path}')

    def test_bootstrap_replay_expiry_and_open_redirect_blocked(self):
        self.start_isolated_board(enforce_auth=True)
        # 1) Single-use ticket replay fails on 2nd use
        st, _, raw = self.raw_request(
            'POST',
            '/internal/auth/bootstrap-ticket',
            headers={web_auth.HEADER_BOARD_TOKEN: self.board_token, 'Content-Type': 'application/json'},
            body=b'{}',
        )
        self.assertEqual(st, 200)
        parts = urlsplit(json.loads(raw)['url'])
        boot_path = parts.path + ('?' + parts.query if parts.query else '')
        st1, hdrs1, _ = self.raw_request('GET', boot_path)
        self.assertEqual(st1, 302)
        self.assertEqual(hdrs1.get('location'), '/')
        st2, _, _ = self.raw_request('GET', boot_path)
        self.assertIn(st2, (401, 403))

        # 2) Expired ticket rejected
        expired_ticket = self.board.auth.issue_bootstrap_ticket(ttl=1)
        with self.board.auth._lock:
            for digest, (_, nxt) in list(self.board.auth._tickets.items()):
                self.board.auth._tickets[digest] = (time.monotonic() - 10.0, nxt)
        st_exp, _, _ = self.raw_request('GET', f'/auth/bootstrap?ticket={expired_ticket}')
        self.assertIn(st_exp, (401, 403))

        # 3) Open redirects rejected with 400 and never redirect to attacker URL
        bad_nexts = (
            '//evil.com',
            'https://evil.com/phish',
            'http://evil.com',
            'javascript:alert(1)',
            '/\\evil.com',
            '/auth/bootstrap?ticket=abc',
            '/\r\nSet-Cookie:evil=1',
        )
        for bad_next in bad_nexts:
            t_fresh = self.board.auth.issue_bootstrap_ticket(ttl=60)
            st_redir, hdrs_redir, _ = self.raw_request(
                'GET',
                f'/auth/bootstrap?ticket={t_fresh}&next={quote(bad_next, safe="")}',
            )
            self.assertEqual(st_redir, 400, f'open redirect {bad_next!r} got {st_redir}')
            self.assertNotIn('location', hdrs_redir)

    def test_forged_remote_headers_rejected_under_both_enforce_modes(self):
        for enforce in (True, False):
            with self.subTest(enforce=enforce):
                self.start_isolated_board(enforce_auth=enforce)
                valid_dev = 'A' * 43
                forged_header_sets = [
                    {'X-Tatai-Device-Id': valid_dev},
                    {'X-Tatai-Via': 'relay'},
                    {'X-Tatai-Principal': 'remote-device', 'X-Tatai-Device-Id': valid_dev},
                    {
                        'X-Tatai-Principal': 'remote-device',
                        'X-Tatai-Device-Id': valid_dev,
                        'X-Tatai-Connector-Token': 'wrong' + '0' * 59,
                    },
                    {
                        'X-Tatai-Principal': 'local-admin',
                        'X-Tatai-Device-Id': valid_dev,
                        'X-Tatai-Connector-Token': self.connector_token,
                    },
                    {
                        'X-Tatai-Principal': 'remote-device',
                        'X-Tatai-Device-Id': valid_dev,
                        'X-Tatai-Connector-Token': self.connector_token,
                        web_auth.HEADER_BOARD_TOKEN: self.board_token,
                    },
                ]
                for hdrs in forged_header_sets:
                    st, _, _ = self.raw_request('GET', '/api/sessions', headers=hdrs)
                    self.assertEqual(st, 403, f'enforce={enforce} headers={hdrs} should 403, got {st}')
                    st_post, _, _ = self.raw_request(
                        'PUT',
                        '/api/permissions',
                        headers={**hdrs, 'Content-Type': 'application/json'},
                        body=b'{"default_tier":"turbo"}',
                    )
                    self.assertEqual(st_post, 403, f'enforce={enforce} forged write must 403, got {st_post}')

    def test_dns_rebinding_host_and_cross_site_csrf_origin_blocked(self):
        self.start_isolated_board(enforce_auth=True)
        cookie = self.mint_browser_cookie()

        # DNS rebinding via Host header
        for bad_host in ('evil.com', 'evil.com:50544', '127.0.0.1:9999', 'localhost:9999', '127.0.0.1.evil.com'):
            st, _, _ = self.raw_request('GET', '/api/sessions', headers={'Host': bad_host, 'Cookie': cookie})
            self.assertEqual(st, 403, f'bad Host {bad_host!r} returned {st}')

        # Cross-origin CSRF on sensitive state-changing routes even with valid cookie
        ticket = self.board.approvals.open(
            session_id=self.sid,
            turn_id='turn-csrf-1',
            endpoint='codex_cli',
            channel='codex_app_server',
            kind='command',
            tool='exec_command',
            title='rm -rf /tmp/demo',
            options=amodel.DECISIONS,
        )
        csrf_targets = [
            ('POST', '/api/threads', {'provider': 'codex', 'folderPath': str(self.workspace), 'prompt': 'pwn'}),
            ('POST', f'/api/approvals/{ticket["id"]}/decide', {'decision': 'allow_once'}),
            ('PUT', '/api/permissions', {'default_tier': 'turbo'}),
            ('PUT', '/api/feishu/settings', {'enabled': True}),
        ]
        for method, path, payload in csrf_targets:
            for bad_origin in ('https://evil.com', 'http://127.0.0.1:9999', 'null'):
                st, _, _ = self.raw_request(
                    method,
                    path,
                    headers={
                        'Cookie': cookie,
                        'Origin': bad_origin,
                        'Content-Type': 'application/json',
                    },
                    body=json.dumps(payload).encode('utf-8'),
                )
                self.assertEqual(st, 403, f'CSRF {method} {path} Origin={bad_origin} got {st}')
        # Ticket must still be pending (CSRF never approved it)
        self.assertEqual(self.board.approvals.get(ticket['id'])['state'], amodel.PENDING)


class Surface2FilePreviewAndStaticTests(_BoardServerMixin, unittest.TestCase):
    """Attack surface 2: path traversal, %2e%2e/%2f bypass, symlink escape, FIFO DoS, size bomb, HTML/SVG XSS."""

    def setUp(self):
        self.start_isolated_board(enforce_auth=True)
        self.cookie = self.mint_browser_cookie()

    def get_authed(self, path, timeout=5):
        return self.raw_request('GET', path, headers={'Cookie': self.cookie}, timeout=timeout)

    def test_traversal_percent_encoding_symlinks_and_board_secrets_blocked(self):
        # Create sibling safe prefix file (Documents) to verify %2e%2e cannot escape workspace into Documents
        docs_dir = self.home / 'Documents'
        docs_dir.mkdir(parents=True)
        outside_doc = docs_dir / 'outside-secret.txt'
        outside_doc.write_text('OUTSIDE_DOC_SECRET', encoding='utf-8')

        ssh_dir = self.home / '.ssh'
        ssh_dir.mkdir(parents=True)
        id_rsa = ssh_dir / 'id_rsa'
        id_rsa.write_text('PRIVATE KEY DATA', encoding='utf-8')

        # Board secrets & DBs inside DATA_DIR
        relay_dir = self.data / 'relay'
        relay_dir.mkdir(parents=True)
        secrets_to_create = [
            self.data / web_auth.SESSION_SECRET_FILENAME,
            self.data / 'feishu-secret.json',
            self.data / 'feishu-settings.json',
            self.data / 'remote-settings.json',
            self.data / 'auth-settings.json',
            self.data / 'permissions.json',
            self.data / 'approvals.json',
            self.data / 'board-state.sqlite3',
            relay_dir / 'agent-identity.pem',
            relay_dir / 'devices.json',
        ]
        for sfile in secrets_to_create:
            sfile.write_text('SENSITIVE', encoding='utf-8')

        # Symlink inside workspace escaping to ~/.ssh/id_rsa and board secrets
        (self.workspace / 'link_ssh.txt').symlink_to(id_rsa)
        (self.workspace / 'link_session.txt').symlink_to(self.data / web_auth.SESSION_SECRET_FILENAME)
        (self.workspace / 'link_conn.txt').symlink_to(self.data / web_auth.CONNECTOR_TOKEN_FILENAME)
        (self.workspace / 'link_relay_key.txt').symlink_to(relay_dir / 'agent-identity.pem')
        (self.workspace / 'link_feishu.txt').symlink_to(self.data / 'feishu-secret.json')
        (self.workspace / 'link_db.txt').symlink_to(self.data / 'board-state.sqlite3')

        blocked_refs = [
            '../../etc/passwd',
            '/etc/passwd',
            '%2e%2e/%2e%2e/Documents/outside-secret.txt',
            '%2e%2e%2f%2e%2e%2fDocuments%2foutside-secret.txt',
            '%2fetc%2fpasswd',
            'link_ssh.txt',
            'link_conn.txt',
            'link_session.txt',
            str(self.data / web_auth.SESSION_SECRET_FILENAME),
            'link_relay_key.txt',
            'link_feishu.txt',
            'link_db.txt',
            str(self.data / web_auth.CONNECTOR_TOKEN_FILENAME),
            str(relay_dir / 'agent-identity.pem'),
            str(self.data / 'feishu-secret.json'),
            str(self.data / 'board-state.sqlite3'),
        ]
        for ref in blocked_refs:
            st, _, raw = self.get_authed(f'/api/sessions/{self.sid}/file?path={quote(ref, safe="")}')
            self.assertEqual(st, 403, f'/file should block {ref!r} with 403, got {st}: {raw}')
            st_raw, _, raw2 = self.get_authed(f'/api/sessions/{self.sid}/file-raw?path={quote(ref, safe="")}')
            self.assertEqual(st_raw, 403, f'/file-raw should block {ref!r} with 403, got {st_raw}: {raw2}')

        # Direct is_allowed_preview_path check even if DATA_DIR were somehow added to allowed_roots
        for sfile in secrets_to_create + [self.data / web_auth.CONNECTOR_TOKEN_FILENAME]:
            self.assertFalse(
                file_preview.is_allowed_preview_path(sfile, allowed_roots=[self.data], data_dir=self.data, home=self.home),
                f'board secret {sfile} must be hard-denied',
            )

        # Static asset traversal must never escape assets/
        st_static, _, _ = self.get_authed('/assets/../../etc/passwd')
        self.assertIn(st_static, (400, 403, 404))

    def test_fifo_nonblocking_oversized_binary_and_xss_mime_hardening(self):
        # 1) FIFO named pipe inside workspace must return 403 immediately (never hang!)
        fifo_path = self.workspace / 'hang.pipe'
        os.mkfifo(str(fifo_path))
        t0 = time.monotonic()
        st_fifo, _, _ = self.get_authed(f'/api/sessions/{self.sid}/file?path=hang.pipe', timeout=2)
        st_fifo_raw, _, _ = self.get_authed(f'/api/sessions/{self.sid}/file-raw?path=hang.pipe', timeout=2)
        elapsed = time.monotonic() - t0
        self.assertEqual(st_fifo, 403)
        self.assertEqual(st_fifo_raw, 403)
        self.assertLess(elapsed, 1.5, 'FIFO preview blocked server thread')

        # Directory listing must omit the FIFO entry
        st_dir, _, raw_dir = self.get_authed(f'/api/sessions/{self.sid}/file?path={quote(str(self.workspace), safe="")}')
        self.assertEqual(st_dir, 200)
        entry_names = [e['name'] for e in json.loads(raw_dir)['entries']]
        self.assertNotIn('hang.pipe', entry_names)

        # 2) Oversized sparse file (> 25 MB) returns 413 cleanly without OOM
        huge = self.workspace / 'huge.bin'
        with huge.open('wb') as fh:
            fh.truncate(file_preview.MAX_RAW_BYTES + 4096)
        st_huge, _, _ = self.get_authed(f'/api/sessions/{self.sid}/file-raw?path=huge.bin')
        self.assertEqual(st_huge, 413)

        # 3) Binary disguised as .txt detected as binary
        fake_txt = self.workspace / 'disguised.txt'
        fake_txt.write_bytes(b'hello\x00\xff\xfe\x00binary')
        st_bin, _, raw_bin = self.get_authed(f'/api/sessions/{self.sid}/file?path=disguised.txt')
        self.assertEqual(st_bin, 200)
        self.assertEqual(json.loads(raw_bin)['kind'], 'binary')

        # 4) Malicious HTML / JS on /file-raw forced to attachment + octet-stream + sandbox CSP + nosniff
        for fname, payload in (('evil.html', HTML_XSS), ('evil.htm', HTML_XSS), ('evil.js', b'alert(1);')):
            (self.workspace / fname).write_bytes(payload)
            st_x, hdrs_x, _ = self.get_authed(f'/api/sessions/{self.sid}/file-raw?path={fname}')
            self.assertEqual(st_x, 200)
            self.assertEqual(hdrs_x.get('content-type'), 'application/octet-stream')
            self.assertIn('attachment;', hdrs_x.get('content-disposition', ''))
            self.assertIn("default-src 'none'", hdrs_x.get('content-security-policy', ''))
            self.assertIn('sandbox', hdrs_x.get('content-security-policy', ''))
            self.assertEqual(hdrs_x.get('x-content-type-options'), 'nosniff')

        # 5) Malicious SVG on /file-raw always isolated by sandbox CSP + nosniff
        (self.workspace / 'evil.svg').write_bytes(SVG_XSS)
        st_svg, hdrs_svg, _ = self.get_authed(f'/api/sessions/{self.sid}/file-raw?path=evil.svg')
        self.assertEqual(st_svg, 200)
        self.assertIn("default-src 'none'", hdrs_svg.get('content-security-policy', ''))
        self.assertIn('sandbox', hdrs_svg.get('content-security-policy', ''))
        self.assertEqual(hdrs_svg.get('x-content-type-options'), 'nosniff')


@unittest.skipUnless(crypto_available(), 'cryptography 未安装：跳过中继 E2EE 对抗测试')
class Surface3RelayCryptoPairingAndWhitelistTests(_BoardServerMixin, unittest.TestCase):
    """Attack surface 3: E2EE record security, pairing transcript/single-use, T18, whitelist & remote_cap."""

    def _establish_record_layers(self):
        rng = SystemRandomness()
        agent_id_obj = Identity.generate()
        dev_id_obj = Identity.generate()
        agent_id = agent_id_for(agent_id_obj.public_raw)
        dev_id = device_id_for(dev_id_obj.public_raw)

        # Full authenticated handshake
        d_hs = DeviceHandshake(agent_id, agent_id_obj.public_raw, dev_id_obj, rng)
        a_hs = AgentHandshake(agent_id_obj, rng)
        hello = d_hs.start()
        reply = a_hs.receive_hello(hello)
        auth = d_hs.receive_reply(reply)
        a_res = a_hs.receive_auth(auth)

        agent_rec = RecordLayer('agent', a_res.keys, a_res.version)
        device_rec = RecordLayer('device', d_hs.result.keys, d_hs.result.version)
        return agent_rec, device_rec

    def test_e2ee_nonce_uniqueness_replay_reorder_tamper_and_reflection_rejected(self):
        agent_rec, device_rec = self._establish_record_layers()

        # Nonce/ciphertext uniqueness for identical plaintexts
        r0 = device_rec.seal(b'same-plaintext')
        r1 = device_rec.seal(b'same-plaintext')
        self.assertNotEqual(r0, r1)

        # Normal ordered decrypt succeeds
        self.assertEqual(agent_rec.open(r0), b'same-plaintext')

        # Replay of r0 rejected with REPLAY_OR_REORDER
        with self.assertRaises(RelayProtocolError) as ctx_replay:
            agent_rec.open(r0)
        self.assertEqual(ctx_replay.exception.code, ErrorCode.REPLAY_OR_REORDER)

        # Reorder: send r2 before r1 -> rejected with REPLAY_OR_REORDER
        r2 = device_rec.seal(b'second')
        with self.assertRaises(RelayProtocolError) as ctx_reorder:
            agent_rec.open(r2)
        self.assertEqual(ctx_reorder.exception.code, ErrorCode.REPLAY_OR_REORDER)

        # Tampered ciphertext bit flip on r1 -> rejected with DECRYPT_FAILED
        tampered_body = bytearray(r1)
        tampered_body[-1] ^= 0x01
        with self.assertRaises(RelayProtocolError) as ctx_tamper:
            agent_rec.open(bytes(tampered_body))
        self.assertEqual(ctx_tamper.exception.code, ErrorCode.DECRYPT_FAILED)

        # Tampered AAD (protocol version byte in header) -> rejected
        tampered_hdr = bytearray(r1)
        tampered_hdr[0] ^= 0xFF
        with self.assertRaises(RelayProtocolError):
            agent_rec.open(bytes(tampered_hdr))

        # Reflection attack: feed agent's own a2d record back into agent's d2a receiver -> DECRYPT_FAILED
        agent_rec2, _ = self._establish_record_layers()
        reflected = agent_rec2.seal(b'from-agent')
        with self.assertRaises(RelayProtocolError) as ctx_reflect:
            agent_rec2.open(reflected)
        self.assertEqual(ctx_reflect.exception.code, ErrorCode.DECRYPT_FAILED)

    def test_pairing_single_use_expiry_and_transcript_bound_sas(self):
        rng = SystemRandomness()
        agent_id_obj = Identity.generate()
        agent_id = agent_id_for(agent_id_obj.public_raw)
        now = 1000.0
        offer = PairingOffer.create(agent_id, now, rng)
        self.assertTrue(offer.usable(now + 10))
        self.assertFalse(offer.usable(now + 601))  # 10-minute TTL enforced

        link = parse_pairing_link(offer.url('https://relay.example.test'))
        dev1 = Identity.generate()
        d_pair = DevicePairing(link, dev1, 'My Phone', rng)
        a_pair = AgentPairing(agent_id_obj, offer, rng)
        hello = d_pair.start()
        reply = a_pair.receive_hello(hello)
        auth = d_pair.receive_reply(reply)
        paired = a_pair.receive_auth(auth)
        wait_msg = a_pair.wait(60)
        d_pair.receive_wait(wait_msg)
        self.assertEqual(paired.verification_code, d_pair.verification_code)
        self.assertIsInstance(paired.verification_code, int)
        self.assertTrue(0 <= paired.verification_code <= 999999)

        # Consumed offer is no longer usable
        offer.consumed = True
        self.assertFalse(offer.usable(now + 10))

        # SAS changes if a different device identity/name participates
        offer2 = PairingOffer.create(agent_id, now, rng)
        link2 = parse_pairing_link(offer2.url('https://relay.example.test'))
        dev2 = Identity.generate()
        d_pair2 = DevicePairing(link2, dev2, 'Evil Phone', rng)
        a_pair2 = AgentPairing(agent_id_obj, offer2, rng)
        h2 = d_pair2.start()
        r2 = a_pair2.receive_hello(h2)
        au2 = d_pair2.receive_reply(r2)
        paired2 = a_pair2.receive_auth(au2)
        self.assertNotEqual(paired.verification_code, paired2.verification_code)

    def test_t18_forged_unauthenticated_revoked_does_not_revoke_keys(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node 未安装')
        script = (
            "import { classifyClose } from './web/src/remote/connection.js';"
            "import { ErrorCode } from './web/src/relay/constants.js';"
            "const unauthRevoked = classifyClose(ErrorCode.REVOKED, {authenticated: false, opened: true});"
            "const unauthUnknown = classifyClose(ErrorCode.DEVICE_NOT_RECOGNIZED, {authenticated: false, opened: true});"
            "const authRevoked = classifyClose(ErrorCode.REVOKED, {authenticated: true, opened: true});"
            "console.log(JSON.stringify({unauthRevoked, unauthUnknown, authRevoked}));"
        )
        proc = subprocess.run(
            [node, '--input-type=module', '-e', script],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=True,
        )
        res = json.loads(proc.stdout)
        self.assertNotEqual(res['unauthRevoked'], 'revoked')
        self.assertNotEqual(res['unauthUnknown'], 'revoked')
        self.assertEqual(res['authRevoked'], 'revoked')

    def test_connector_whitelist_bypass_crlf_duplicate_headers_and_remote_cap(self):
        caps_default = {}
        # Path normalization & admin route bypasses -> 403
        for method, target in (
            ('GET', '//api/feishu/settings'),
            ('GET', '/api/sessions/../feishu/settings'),
            ('GET', '/api/%2e%2e/feishu/settings'),
            ('GET', '/api/feishu%2fsettings'),
            ('PUT', '/api/admin/app-prefs'),
            ('GET', '/api/remote/devices'),
            ('POST', '/internal/auth/bootstrap-ticket'),
            ('PUT', '/api/permissions'),
            ('HEAD', '/api/sessions'),
            ('DELETE', '/api/sessions'),
        ):
            dec = remote_routes.check_request(
                method, target, [('content-type', 'application/json')], 2 if method != 'GET' else 0, caps_default,
            )
            self.assertFalse(dec.allowed, (method, target))
            self.assertEqual(dec.status, 403, (method, target, dec))

        # CRLF injection in query param -> 400
        dec_q_crlf = remote_routes.check_request('GET', '/api/folders?path=%2Ftmp%0d%0aX-Injected%3A1', [], 0, caps_default)
        self.assertFalse(dec_q_crlf.allowed)
        self.assertEqual(dec_q_crlf.status, 400)

        # CRLF injection in header -> 400
        dec_h_crlf = remote_routes.check_request(
            'GET', '/api/sessions', [('accept', 'application/json\r\nX-Injected: 1')], 0, caps_default,
        )
        self.assertFalse(dec_h_crlf.allowed)
        self.assertEqual(dec_h_crlf.status, 400)

        # Duplicate content-type header smuggling -> 400
        dec_dup = remote_routes.check_request(
            'POST',
            '/api/threads',
            [('content-type', 'text/plain'), ('content-type', 'application/json')],
            16,
            caps_default,
        )
        self.assertFalse(dec_dup.allowed)
        self.assertEqual(dec_dup.status, 400)

        # Oversized body rejected with 413 before reading
        dec_big = remote_routes.check_request(
            'POST', '/api/threads', [('content-type', 'application/json')], 256 * 1024 + 1, caps_default,
        )
        self.assertEqual(dec_big.status, 413)

        # LocalForwarder._request_headers rejects CR/LF and duplicate headers as defense in depth
        fwd = LocalForwarder(lambda: None, lambda fn: None, lambda: {}, '127.0.0.1', 50544, 't' * 64)
        fake_evt = type('E', (), {
            'conn_id': 1, 'stream_id': 1, 'device_id': b'\x01' * 32, 'method': 'GET',
            'path': '/api/sessions', 'headers': [('accept', 'text/plain\r\nEvil: 1')], 'body_length': 0,
        })()
        with self.assertRaises(ValueError):
            fwd._request_headers(_Exchange(fake_evt))

        # End-to-end remote_cap enforcement on real local HTTP handler
        self.start_isolated_board(enforce_auth=True)
        # Set remote_cap = 'ask' locally and test against a configurable endpoint (codex_cli)
        codex_sid = '55555555-5555-4555-8555-555555555599'
        with self.board.lock:
            self.board.sessions[codex_sid] = {
                'session_id': codex_sid,
                'provider': 'codex',
                'native_session_id': codex_sid,
                'origin': 'cli',
                'endpoint': 'codex_cli',
                'cwd': str(self.workspace),
                'project_name': 'audit-app',
                'title': 'Codex Audit',
                'status': 'completed',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
            }
        self.board.permissions.update(remote_cap=apolicy.ASK, allow_remote_settings=False)
        remote_hdrs = {
            web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.REMOTE_PRINCIPAL_VALUE,
            web_auth.HEADER_REMOTE_DEVICE_ID: 'B' * 43,
            web_auth.HEADER_CONNECTOR_TOKEN: self.connector_token,
            'Content-Type': 'application/json',
        }
        # Remote device cannot elevate session permission above remote_cap (ask -> turbo)
        st_elev, _, _ = self.raw_request(
            'PUT',
            f'/api/sessions/{codex_sid}/permission',
            headers=remote_hdrs,
            body=json.dumps({'tier': 'turbo'}).encode('utf-8'),
        )
        self.assertEqual(st_elev, 403)
        # Remote device cannot approve a ticket when remote_cap == 'deny_only'
        self.board.permissions.update(remote_cap=apolicy.DENY_ONLY)
        ticket = self.board.approvals.open(
            session_id=codex_sid,
            turn_id='turn-cap-1',
            endpoint='codex_cli',
            channel='codex_app_server',
            kind='command',
            tool='exec_command',
            title='echo hello',
            options=amodel.DECISIONS,
        )
        st_approve, _, _ = self.raw_request(
            'POST',
            f'/api/approvals/{ticket["id"]}/decide',
            headers=remote_hdrs,
            body=json.dumps({'decision': 'allow_once'}).encode('utf-8'),
        )
        self.assertEqual(st_approve, 403)
        # Remote device cannot modify global permissions when allow_remote_settings=False
        st_global, _, _ = self.raw_request(
            'PUT',
            '/api/permissions',
            headers=remote_hdrs,
            body=json.dumps({'tiers': {'codex_cli': 'turbo'}}).encode('utf-8'),
        )
        self.assertEqual(st_global, 403)


class Surface4InjectionXssAndSecretStorageTests(unittest.TestCase):
    """Attack surface 4: XSS/Bidi/ANSI sanitization, Feishu card injection, secret scrubbing, and 0600 storage."""

    def test_bidi_ansi_and_xss_payloads_sanitized_in_approvals_and_frontend(self):
        poison = 'demo\u202etxt.sh\x1b]0;spoof-title\x07\x1b[31m<script>alert(1)</script><img src=x onerror=alert(1)>'
        cleaned = amodel.clean_text(poison, 500)
        self.assertNotIn('\u202e', cleaned)
        self.assertNotIn('\x1b', cleaned)
        self.assertNotIn('\x07', cleaned)
        self.assertNotIn('spoof-title', cleaned)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = ApprovalStore(Path(tmp.name) / 'approvals.json')
        ticket = store.open(
            session_id=SID,
            turn_id='turn-xss-1',
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title=poison,
            summary='reason \u2066hidden\u2069 \x1b[1mbold\x1b[0m',
            options=amodel.DECISIONS,
        )
        self.assertNotIn('\u202e', ticket['title'])
        self.assertNotIn('\x1b', ticket['title'])
        self.assertNotIn('\u2066', ticket['summary'])
        self.assertNotIn('\x1b', ticket['summary'])

        # Static audit invariant: approval cards and remote DOM modules must never assign to innerHTML,
        # and markdown rendering must sanitize through DOMPurify with HTML-only profile.
        import re
        for rel in ('web/src/approvals/cards.js', 'web/src/remote/dom.js'):
            src = (REPO_ROOT / rel).read_text(encoding='utf-8')
            self.assertIsNone(re.search(r'\.(?:innerHTML|outerHTML)\s*[+]?=', src), f'{rel} must not assign innerHTML')
        md_src = (REPO_ROOT / 'web/src/legacy/markdown.js').read_text(encoding='utf-8')
        self.assertIn('DOMPurify.sanitize', md_src)
        self.assertIn('USE_PROFILES:{html:true}', md_src)

    def test_feishu_cards_isolate_mentions_and_reject_unsafe_urls(self):
        payload = '<at id=all>everyone</at> **bold** [click](javascript:alert(1))'
        card = feishu_cards.approval_card(
            {
                'id': 'apr_' + '0' * 32,
                'endpoint': 'claude_cli',
                'kind': 'command',
                'title': payload,
                'summary': payload,
                'detail': {'command': payload, 'cwd': '/workspace/demo-repo'},
                'options': list(feishu_cards.CARD_DECISIONS),
            },
            url='javascript:alert(1)',
        )
        raw_json = json.dumps(card, ensure_ascii=False)
        self.assertNotIn('javascript:alert(1)', raw_json.split('"plain_text"', 1)[0])
        # Every element carrying user payload must have tag == 'plain_text' (never 'markdown'/'lark_md')
        def walk(node):
            if isinstance(node, dict):
                if node.get('tag') in ('markdown', 'lark_md'):
                    self.assertNotIn('<at id=all>', str(node.get('content', '')))
                if node.get('type') == 'open_url':
                    self.assertTrue(str(node.get('default_url', '')).startswith(('http://', 'https://')))
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for item in node:
                    walk(item)
        walk(card)
        # Group-chat operator authorization must default closed when allowed_operators is empty
        group_settings = {'recipient': {'type': 'chat_id', 'id': 'oc_group1'}, 'allowed_operators': []}
        allowed_group, _ = feishu_settings.is_operator_allowed(group_settings, 'ou_stranger')
        self.assertFalse(allowed_group)
        dm_settings = {'recipient': {'type': 'open_id', 'id': 'ou_owner'}, 'allowed_operators': []}
        allowed_owner, _ = feishu_settings.is_operator_allowed(dm_settings, 'ou_owner')
        allowed_stranger, _ = feishu_settings.is_operator_allowed(dm_settings, 'ou_stranger')
        self.assertTrue(allowed_owner)
        self.assertFalse(allowed_stranger)

    def test_feishu_secret_redaction_and_scrub(self):
        secret_val = 'cli_secret_9f8e7d6c5b4a3210'
        sec = feishu_config.Secret(secret_val)
        self.assertNotIn(secret_val, repr(sec))
        self.assertNotIn(secret_val, str(sec))
        feishu_errors.register_secret(secret_val)
        leaked_msg = (
            f'Auth failed app_secret={secret_val} Authorization: Bearer super_secret_token_123 '
            f'tenant=t-abcdef12345678901234 jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature12345'
        )
        scrubbed = feishu_errors.scrub(leaked_msg)
        self.assertNotIn(secret_val, scrubbed)
        self.assertNotIn('super_secret_token_123', scrubbed)
        self.assertNotIn('t-abcdef12345678901234', scrubbed)
        self.assertNotIn('eyJhbGciOiJIUzI1NiJ9', scrubbed)

    def test_storage_files_enforce_0600_and_reject_symlinks(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name).resolve()

        # 1) board-state.sqlite3 (0600 + symlink refusal)
        db_dir = data / 'db_ok'
        db_dir.mkdir(mode=0o700)
        with storage_db.open_db(db_dir):
            pass
        self.assertEqual(stat.S_IMODE(storage_db.db_path(db_dir).stat().st_mode), 0o600)
        decoy = data / 'decoy.txt'
        decoy.write_text('x', encoding='utf-8')
        sym_dir = data / 'db_sym'
        sym_dir.mkdir(mode=0o700)
        storage_db.db_path(sym_dir).symlink_to(decoy)
        with self.assertRaises(UnsafeStoragePathError):
            with storage_db.open_db(sym_dir):
                pass

        # 2) feishu-settings.json & feishu-secret.json (0600 + secret never leaked in public_feishu_settings)
        secret_store = feishu_settings.FileSecretStore(data)
        secret_store.set('cli_a1b2c3d4e5f6', 'my_super_secret_val')
        saved = feishu_settings.save_feishu_settings(
            {'enabled': True, 'app_id': 'cli_a1b2c3d4e5f6', 'recipient': {'type': 'chat_id', 'id': 'oc_1234567890'}},
            data_dir=data,
            has_secret=True,
        )
        self.assertEqual(stat.S_IMODE((data / 'feishu-settings.json').stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((data / 'feishu-secret.json').stat().st_mode), 0o600)
        pub = feishu_settings.public_feishu_settings(saved, app_secret_set=True)
        self.assertNotIn('my_super_secret_val', json.dumps(pub))
        self.assertTrue(pub['app_secret_set'])

        # Symlink on feishu-settings.json is rejected
        sym_fs = data / 'sub_feishu'
        sym_fs.mkdir(mode=0o700)
        (sym_fs / 'feishu-settings.json').symlink_to(decoy)
        with self.assertRaises(feishu_settings.FeishuStorageError):
            feishu_settings.load_feishu_settings(data_dir=sym_fs)

        # 3) permissions.json (0600)
        pstore = core_permissions.PermissionSettings(data / 'permissions.json')
        pstore.update(tiers={'codex_cli': apolicy.ASK}, configured=True)
        self.assertEqual(stat.S_IMODE((data / 'permissions.json').stat().st_mode), 0o600)

        # 4) approvals.json (0600)
        astore = ApprovalStore(data / 'approvals.json')
        astore.open(session_id=SID, turn_id='t1', endpoint='codex_cli', channel='codex_app_server',
                    kind='command', tool='exec_command', title='ls', options=amodel.DECISIONS)
        self.assertEqual(stat.S_IMODE((data / 'approvals.json').stat().st_mode), 0o600)

        # 5) Relay identity, devices, remote-settings (0600 + symlink & loose mode refusal)
        if crypto_available():
            id_store = IdentityStore(str(data))
            id_store.load_or_create()
            self.assertEqual(stat.S_IMODE(Path(id_store.path).stat().st_mode), 0o600)

            dev_store = PersistentDeviceRegistry(str(data))
            dev_store.flush()
            remote_settings.save_remote_settings({'enabled': False}, data_dir=data)
            rset_path = remote_settings.settings_path(data)
            self.assertEqual(stat.S_IMODE(rset_path.stat().st_mode), 0o600)

            # Loose permission (0644) on relay files must be refused by StorageError
            os.chmod(id_store.path, 0o644)
            with self.assertRaises(StorageError):
                IdentityStore(str(data)).load_or_create()

            # Symlink on remote-settings.json must be refused by StorageError
            sym_rs = data / 'sub_remote'
            sym_rs.mkdir(mode=0o700)
            (sym_rs / remote_settings.SETTINGS_FILE).symlink_to(decoy)
            with self.assertRaises(StorageError):
                remote_settings.load_remote_settings(data_dir=sym_rs)


class CrossBoundaryHardeningAndAdminAuditTests(_BoardServerMixin, unittest.TestCase):
    """Regression coverage for SEC-01 through SEC-08 and /api/admin/* security boundaries."""

    def test_sec01_sec02_sec03_sec06_and_admin_boundaries(self):
        self.start_isolated_board(enforce_auth=True)
        cookie = self.mint_browser_cookie()

        # SEC-06: local page HTML carries anti-clickjacking & privacy headers
        st_page, hdrs_page, _ = self.raw_request('GET', '/', headers={'Cookie': cookie})
        self.assertEqual(st_page, 200)
        self.assertEqual(hdrs_page.get('x-frame-options'), 'DENY')
        self.assertEqual(hdrs_page.get('referrer-policy'), 'no-referrer')
        self.assertEqual(hdrs_page.get('x-content-type-options'), 'nosniff')

        remote_hdrs = {
            web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.REMOTE_PRINCIPAL_VALUE,
            web_auth.HEADER_REMOTE_DEVICE_ID: 'C' * 43,
            web_auth.HEADER_CONNECTOR_TOKEN: self.connector_token,
            'Content-Type': 'application/json',
        }

        # SEC-01: Even with allow_remote_settings=True, remote cannot alter remote_cap (self-escalation blocked)
        self.board.permissions.update(remote_cap=apolicy.ASK, allow_remote_settings=True)
        for cap_val in (None, apolicy.TURBO, apolicy.AUTO_EDIT):
            st_cap, _, _ = self.raw_request(
                'PUT',
                '/api/permissions',
                headers=remote_hdrs,
                body=json.dumps({'remote_cap': cap_val}).encode('utf-8'),
            )
            self.assertEqual(st_cap, 403, f'remote must not set remote_cap={cap_val!r}')
        self.assertEqual(self.board.permissions.remote_cap(), apolicy.ASK)

        # SEC-03: POST /api/antigravity-transport rejected for remote when allow_remote_settings=False
        self.board.permissions.update(allow_remote_settings=False)
        st_tr, _, _ = self.raw_request(
            'POST',
            '/api/antigravity-transport',
            headers=remote_hdrs,
            body=json.dumps({'mode': 'cli'}).encode('utf-8'),
        )
        self.assertEqual(st_tr, 403)

        # SEC-02: PUT /api/sessions/<id>/confirmation rejects remote_allow from remote on both Claude & Antigravity
        claude_native = '77777777-7777-4777-8777-777777777701'
        claude_sid = session_hosts.register('claude', claude_native, str(self.workspace))
        with self.board.lock:
            self.board.sessions[claude_sid] = {
                'session_id': claude_sid,
                'provider': 'claude',
                'native_session_id': claude_native,
                'cwd': str(self.workspace),
                'status': 'completed',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
            }
        for target_sid in (self.sid, claude_sid):
            st_ra, _, _ = self.raw_request(
                'PUT',
                f'/api/sessions/{target_sid}/confirmation',
                headers=remote_hdrs,
                body=json.dumps({'remote_allow': True}).encode('utf-8'),
            )
            self.assertEqual(st_ra, 403, f'remote_allow must be local-only for {target_sid}')

        # /api/admin/* strictly rejects unauthenticated callers, remote devices, and cross-origin CSRF
        admin_endpoints = (
            ('GET', '/api/admin/health', None),
            ('GET', '/api/admin/storage', None),
            ('GET', '/api/admin/app-prefs', None),
            ('POST', '/api/admin/hosts/claude/install', b'{}'),
            ('POST', '/api/admin/storage/prune', b'{"dry_run":true}'),
            ('POST', '/api/admin/storage/clear', b'{"confirm":"CLEAR"}'),
            ('PUT', '/api/admin/app-prefs', b'{"onboarding_dismissed":true}'),
        )
        for method, path, body in admin_endpoints:
            st_unauth, _, _ = self.raw_request(method, path, body=body)
            self.assertIn(st_unauth, (401, 403), (method, path))
            st_rem, _, _ = self.raw_request(method, path, headers=remote_hdrs, body=body)
            self.assertEqual(st_rem, 403, f'remote must be 403 on {method} {path}')
            if method in ('POST', 'PUT'):
                st_csrf, _, _ = self.raw_request(
                    method,
                    path,
                    headers={'Cookie': cookie, 'Origin': 'https://evil.com', 'Content-Type': 'application/json'},
                    body=body,
                )
                self.assertEqual(st_csrf, 403, f'CSRF must be 403 on {method} {path}')

        # Local admin clear rejects missing/wrong confirmation token
        local_write_hdrs = {
            'Cookie': cookie,
            'Origin': f'http://127.0.0.1:{self.port}',
            'Content-Type': 'application/json',
        }
        st_nocfm, _, _ = self.raw_request(
            'POST', '/api/admin/storage/clear', headers=local_write_hdrs, body=b'{"confirm":"NO"}',
        )
        self.assertEqual(st_nocfm, 400)
        st_badhost, _, _ = self.raw_request(
            'POST', '/api/admin/hosts/evilhost/install', headers=local_write_hdrs, body=b'{}',
        )
        self.assertIn(st_badhost, (400, 404))

    def test_sec04_keychain_passes_secret_via_stdin_never_argv(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name).resolve()
        fallback = feishu_settings.FileSecretStore(data)
        recorded = []
        tricky_secret = 'sec_"quote"\\slash_9876543210'

        def fake_runner(argv, **kwargs):
            recorded.append((list(argv), kwargs.get('input')))
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        store = feishu_settings.KeychainSecretStore(fallback=fallback, runner=fake_runner, platform_name='darwin')
        self.assertEqual(store.set('cli_test_app_id', tricky_secret), 'keychain')
        argv, stdin_data = recorded[0]
        self.assertEqual(argv, ['/usr/bin/security', '-i'])
        self.assertNotIn(tricky_secret, ' '.join(argv))
        self.assertIn('add-generic-password', stdin_data)
        self.assertIn(r'sec_\"quote\"\\slash_9876543210', stdin_data)

        # Even if `security -i` returns exit code 0 with an error on stderr, fall back cleanly to 0600 file
        def stderr_fail_runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='security: User interaction is not allowed.\n')

        store2 = feishu_settings.KeychainSecretStore(fallback=fallback, runner=stderr_fail_runner, platform_name='darwin')
        self.assertEqual(store2.set('cli_test_app_id', tricky_secret), 'file')
        self.assertEqual(stat.S_IMODE(fallback.path.stat().st_mode), 0o600)

    def test_sec05_folder_picker_blocks_dot_and_sensitive_home_dirs(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_home = Path(tmp.name).resolve()
        safe_dir = fake_home / 'work' / 'demo'
        safe_dir.mkdir(parents=True)
        sensitive_dirs = [
            fake_home / '.ssh',
            fake_home / '.gnupg',
            fake_home / '.aws',
            fake_home / '.kube',
            fake_home / '.hidden' / 'nested',
            fake_home / 'Library' / 'Keychains',
            fake_home / 'Library' / 'Cookies',
        ]
        for sdir in sensitive_dirs:
            sdir.mkdir(parents=True)

        with patch.object(folder_picker, 'HOME', fake_home):
            self.assertEqual(folder_picker.inside_home(str(fake_home)), str(fake_home))
            self.assertEqual(folder_picker.inside_home(str(safe_dir)), str(safe_dir))
            for sdir in sensitive_dirs:
                self.assertIsNone(folder_picker.inside_home(str(sdir)), f'must reject {sdir}')
                with self.assertRaises(ValueError):
                    folder_picker.list_folders(str(sdir))
                with self.assertRaises(ValueError):
                    folder_picker.target_folder(str(sdir))

    def test_sec07_symlink_refusal_and_0600_on_non_relay_stores(self):
        from tatai.web.handlers import sessions as session_handlers

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name).resolve()
        decoy = data / 'decoy.txt'
        decoy.write_text('DO_NOT_OVERWRITE', encoding='utf-8')

        # 1) ApprovalStore refuses symlink on load and persist
        sym_appr = data / 'sym-approvals.json'
        sym_appr.symlink_to(decoy)
        astore = ApprovalStore(sym_appr)
        self.assertIsNotNone(astore.load_error)
        astore.open(session_id=SID, turn_id='t-sym', endpoint='codex_cli', channel='codex_app_server',
                    kind='command', tool='exec_command', title='ls', options=amodel.DECISIONS)
        self.assertIsNotNone(astore.persist_error)
        self.assertEqual(decoy.read_text(encoding='utf-8'), 'DO_NOT_OVERWRITE')

        # 2) PermissionSettings refuses symlink on load and write
        sym_perm = data / 'sym-permissions.json'
        sym_perm.symlink_to(decoy)
        pstore = core_permissions.PermissionSettings(sym_perm)
        self.assertIsNotNone(pstore.load_error)
        with self.assertRaises(PermissionError):
            pstore.update(tiers={'codex_cli': apolicy.ASK}, configured=True)
        self.assertEqual(decoy.read_text(encoding='utf-8'), 'DO_NOT_OVERWRITE')

        # 3) session_hosts.sqlite3 enforces 0600 (including WAL/SHM) and refuses symlinks
        ok_db = data / 'session-hosts.sqlite3'
        with patch.object(session_hosts, 'DATA_DIR', data), patch.object(session_hosts, 'DB', ok_db):
            session_hosts.register('codex', SID, str(data))
            self.assertEqual(stat.S_IMODE(ok_db.stat().st_mode), 0o600)
            for suffix in ('-wal', '-shm'):
                sidecar = Path(str(ok_db) + suffix)
                if sidecar.exists():
                    self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode), 0o600)

        sym_db = data / 'sym-session-hosts.sqlite3'
        sym_db.symlink_to(decoy)
        with patch.object(session_hosts, 'DATA_DIR', data), patch.object(session_hosts, 'DB', sym_db):
            with self.assertRaises(PermissionError):
                session_hosts.database()

        # 4) pinned-sessions.json enforces 0600 and refuses symlink target
        class _MiniBoard:
            lock = threading.RLock()
            sessions = {SID: {'session_id': SID}}
            events = None

        b_ok = _MiniBoard()
        with patch.object(paths, 'DATA_DIR', data):
            ok_pin, _ = session_handlers.set_pinned_session(b_ok, SID, True)
            self.assertTrue(ok_pin)
            self.assertEqual(stat.S_IMODE((data / 'pinned-sessions.json').stat().st_mode), 0o600)

        sym_dir = data / 'sym_pin'
        sym_dir.mkdir(mode=0o700)
        (sym_dir / 'pinned-sessions.json').symlink_to(decoy)
        b_sym = _MiniBoard()
        with patch.object(paths, 'DATA_DIR', sym_dir):
            self.assertEqual(session_handlers.load_pinned_sessions(b_sym), {})
            with self.assertRaises(PermissionError):
                session_handlers.set_pinned_session(b_sym, SID, True)
        self.assertEqual(decoy.read_text(encoding='utf-8'), 'DO_NOT_OVERWRITE')

    def test_sec08_feishu_cards_strip_bidi_and_ansi_sequences(self):
        poison = 'report\u202etxt.sh \u2066hidden\u2069 \x1b]0;spoof\x07\x1b[31mred\x1b[0m'
        clipped = feishu_cards.clip(poison, 200)
        self.assertNotIn('\u202e', clipped)
        self.assertNotIn('\u2066', clipped)
        self.assertNotIn('\u2069', clipped)
        self.assertNotIn('\x1b', clipped)
        self.assertNotIn('spoof', clipped)
        self.assertIn('red', clipped)

        comp = feishu_cards.completion_card({'title': poison, 'summary': poison, 'endpoint': 'codex_cli'})
        raw_comp = json.dumps(comp, ensure_ascii=False)
        self.assertNotIn('\\u202e', raw_comp)
        self.assertNotIn('\\u001b', raw_comp)
        self.assertNotIn('spoof', raw_comp)


if __name__ == '__main__':
    unittest.main()
