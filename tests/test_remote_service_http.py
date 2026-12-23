"""Unit and end-to-end HTTP integration tests for M3-3:
remote settings persistence, RelayService lifecycle on Board, /api/remote/* HTTP endpoints,
and full closed-loop relay forwarding with auth.enforce=True and legacy_forwarding_headers=False.
"""

import base64
import http.client
import json
import logging
import os
from pathlib import Path
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import antigravity_sessions as agy_sessions
import antigravity_statusline
import claude_statusline
import confirmation_gate
import folder_picker
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.hosts.antigravity import app as antigravity_app
from tatai.remote import crypto_available
from tatai.remote import settings as remote_settings
from tatai.remote.link import websockets_available
from tatai.remote.storage import StorageError
from tatai.web import handler as web_handler

DEPS = crypto_available() and websockets_available()
requires_deps = unittest.skipUnless(DEPS, 'cryptography 或 websockets 未安装：跳过中继端到端 HTTP 测试')

def _relay_skip():
    return 'cryptography 或 websockets 未安装'


if DEPS:
    from tatai.remote.constants import ErrorCode
    from tatai.remote.pairing import parse_pairing_link
    from tatai.remote.schedule import agent_id_for, device_id_for
    from tatai.remote.wire import b64url_encode
    from tests.test_relay_connector import (
        Device,
        DeviceError,
        FakeRelay,
        RELAY_REPO,
        RelayProcess,
        _relay_skip,
        fast_policy,
        make_certificates,
        wait_for,
    )

SID = '0f8fad5b-d9cb-469f-a165-70867728950e'
PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7n8AAAAASUVORK5CYII='
)


class _BoardHTTPMixin:
    """Shared isolated Board HTTP fixture with auth.enforce=True and helper methods."""

    def start_board(self, *, enforce=True):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.data = self.root / 'data'
        self.data.mkdir(mode=0o700)
        self.workspace = self.home / 'cdProjects' / 'demo-remote'
        self.workspace.mkdir(parents=True)
        (self.workspace / 'README.md').write_text('# Remote Preview\n\nHello Tatai!\n', encoding='utf-8')

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived-sessions.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads' / '.drafts'),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(agy_sessions, 'GEMINI_HOME', self.home / '.gemini'),
            patch.object(folder_picker, 'HOME', self.home),
            patch.object(Path, 'home', return_value=self.home),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.auth.enforce = enforce
        self.port = self.board.server_port
        self.origin = f'http://127.0.0.1:{self.port}'
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)

        now = time.time()
        with self.board.lock:
            self.board.sessions[SID] = {
                'session_id': SID,
                'provider': 'codex',
                'native_session_id': SID,
                'title': '远程联调会话',
                'cwd': str(self.workspace),
                'project_name': 'demo-remote',
                'status': 'completed',
                'observed_by_board': True,
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
            }

        self.server_thread = threading.Thread(
            target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True
        )
        self.server_thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)
        self.cookie = self.bootstrap_browser_cookie()

    def call(self, method, path, body=None, headers=None, timeout=10):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)
        req_headers = {'Host': f'127.0.0.1:{self.port}'}
        payload = None
        if body is not None:
            if isinstance(body, (dict, list)):
                payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
                req_headers.setdefault('Content-Type', 'application/json')
            elif isinstance(body, bytes):
                payload = body
            else:
                payload = str(body).encode('utf-8')
            req_headers['Content-Length'] = str(len(payload))
        if headers:
            req_headers.update(headers)
        try:
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            ct = resp_headers.get('content-type', '')
            parsed = json.loads(raw.decode('utf-8')) if 'application/json' in ct and raw else raw
            return resp.status, resp_headers, parsed
        finally:
            conn.close()

    def bootstrap_browser_cookie(self):
        status, _, data = self.call(
            'POST',
            '/internal/auth/bootstrap-ticket',
            body={},
            headers={'X-Board-Token': self.board.token},
        )
        self.assertEqual(status, 200, data)
        parts = urlsplit(data['url'])
        status, headers, _ = self.call('GET', f'{parts.path}?{parts.query}')
        self.assertEqual(status, 302)
        return headers['set-cookie'].split(';', 1)[0]

    def browser_headers(self, *, write=False, extra=None):
        hdrs = {'Cookie': self.cookie}
        if write:
            hdrs['Origin'] = self.origin
        if extra:
            hdrs.update(extra)
        return hdrs


class RemoteSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)

    def test_defaults_and_agent_name_cleaning(self):
        with patch.object(remote_settings.platform, 'node', return_value='My-Mac\x07\nPro  '):
            defaults = remote_settings.default_remote_settings()
        self.assertEqual(defaults['enabled'], False)
        self.assertEqual(defaults['relay_url'], 'https://jofun.net/tower')
        self.assertEqual(defaults['allow_folder_browse'], True)
        self.assertEqual(defaults['allow_global_settings'], False)
        self.assertEqual(defaults['confirmation_timeout'], 120)
        self.assertEqual(defaults['agent_name'], 'My-MacPro')

        # Long UTF-8 hostname is truncated safely to <= 64 bytes without splitting characters.
        long_cn = remote_settings.default_agent_name('中' * 30)
        self.assertLessEqual(len(long_cn.encode('utf-8')), 64)
        self.assertEqual(long_cn, '中' * 21)
        self.assertEqual(remote_settings.default_agent_name('   \x00\n '), '我的电脑')

    def test_validation_rules(self):
        # Enabled requires valid wss:// URL.
        with self.assertRaises(ValueError):
            remote_settings.validate_remote_settings({'enabled': True, 'relay_url': ''})
        for bad_url in ('http://relay.example.cn', 'ws://relay.example.cn', 'wss://u:p@relay.example.cn',
                        'wss://relay.example.cn/../bad', 'wss://relay.example.cn?x=1'):
            with self.assertRaises(ValueError, msg=bad_url):
                remote_settings.validate_remote_settings({'enabled': True, 'relay_url': bad_url})
            with self.assertRaises(ValueError, msg=bad_url):
                remote_settings.validate_remote_settings({'enabled': False, 'relay_url': bad_url})

        # Disabled with empty or valid wss:// URL is accepted.
        valid_off = remote_settings.validate_remote_settings({'enabled': False, 'relay_url': ''})
        self.assertFalse(valid_off['enabled'])
        valid_on = remote_settings.validate_remote_settings({
            'enabled': True,
            'relay_url': 'wss://relay.example.cn',
            'confirmation_timeout': 15,
            'agent_name': '开发机',
        })
        self.assertEqual(valid_on['confirmation_timeout'], 15)
        self.assertEqual(valid_on['agent_name'], '开发机')

        # confirmation_timeout bounds 15..3600 and strict int.
        for bad_timeout in (0, 14, 3601, True, False, 120.5, '120'):
            with self.assertRaises(ValueError, msg=bad_timeout):
                remote_settings.validate_remote_settings({'confirmation_timeout': bad_timeout})

        # agent_name bounds 1..96 UTF-8 bytes, no control chars.
        for bad_name in ('', '   ', 'a\nb', 'a\x07b', 'a\x7fb', 'x' * 97, 123):
            with self.assertRaises(ValueError, msg=bad_name):
                remote_settings.validate_remote_settings({'agent_name': bad_name})

        # Unknown field is rejected.
        with self.assertRaises(ValueError):
            remote_settings.validate_remote_settings({'unknown_option': True})

    def test_atomic_0600_persistence_and_symlink_or_bad_perms_refusal(self):
        # Missing file returns defaults without creating anything.
        loaded = remote_settings.load_remote_settings(self.data)
        self.assertFalse(loaded['enabled'])
        self.assertFalse((self.data / remote_settings.SETTINGS_FILE).exists())

        saved = remote_settings.save_remote_settings(
            {
                'enabled': True,
                'relay_url': 'wss://relay.example.cn',
                'allow_folder_browse': False,
                'allow_global_settings': True,
                'confirmation_timeout': 180,
                'agent_name': '书房 Mac',
            },
            self.data,
        )
        cfg_file = self.data / remote_settings.SETTINGS_FILE
        self.assertEqual(stat.S_IMODE(cfg_file.stat().st_mode), 0o600)
        self.assertEqual(remote_settings.load_remote_settings(self.data), saved)
        self.assertEqual(os.listdir(self.data), [remote_settings.SETTINGS_FILE])

        # Group/other permissions refused.
        os.chmod(cfg_file, 0o644)
        with self.assertRaises(StorageError):
            remote_settings.load_remote_settings(self.data)
        os.chmod(cfg_file, 0o600)

        # Symlink refused on both read and write.
        other = self.data / 'other.json'
        cfg_file.rename(other)
        os.symlink(other, cfg_file)
        with self.assertRaises(StorageError):
            remote_settings.load_remote_settings(self.data)
        with self.assertRaises(StorageError):
            remote_settings.save_remote_settings({'enabled': False}, self.data)


class RemoteGracefulDegradationTests(_BoardHTTPMixin, unittest.TestCase):
    def setUp(self):
        self.start_board(enforce=True)

    def test_missing_dependencies_mark_unavailable_without_affecting_local_board(self):
        # Default startup (enabled=False) touches zero network.
        self.assertFalse(self.board.start_relay())
        st, _, summary = self.call('GET', '/api/summary', headers=self.browser_headers())
        self.assertEqual(st, 200)
        self.assertEqual(summary['remote']['state'], 'disabled')

        with patch('tatai.remote.backend.available', return_value=False):
            st, _, status = self.call('GET', '/api/remote/status', headers=self.browser_headers())
            self.assertEqual(st, 200)
            self.assertFalse(status['crypto_available'])
            self.assertEqual(status['state'], 'unavailable')
            self.assertEqual(status['reason'], 'dependency')
            self.assertIn('cryptography', status['message'])

            # Enabling when dependency is missing persists settings gracefully and marks unavailable.
            st, _, resp = self.call(
                'PUT',
                '/api/remote/settings',
                body={'enabled': True, 'relay_url': 'wss://relay.example.cn'},
                headers=self.browser_headers(write=True),
            )
            self.assertEqual(st, 200, resp)
            self.assertEqual(resp['status']['state'], 'unavailable')
            self.assertIn('cryptography', resp['status']['message'])

            # Pairing returns 503 with clear Chinese explanation.
            st, _, err = self.call('POST', '/api/remote/pairing', body={}, headers=self.browser_headers(write=True))
            self.assertEqual(st, 503)
            self.assertIn('cryptography', err['error'])

            # Local board APIs stay completely unaffected.
            st, _, sessions = self.call('GET', '/api/sessions', headers=self.browser_headers())
            self.assertEqual(st, 200)
            self.assertEqual(len(sessions['sessions']), 1)

        with patch('tatai.remote.link.websockets_available', return_value=False), \
             patch('tatai.remote.service.websockets_available', return_value=False):
            st, _, resp = self.call(
                'PUT',
                '/api/remote/settings',
                body={'enabled': True, 'relay_url': 'wss://relay.example.cn'},
                headers=self.browser_headers(write=True),
            )
            self.assertEqual(st, 200)
            self.assertEqual(resp['status']['state'], 'unavailable')
            self.assertFalse(resp['status']['websockets_available'])
            self.assertIn('websockets', resp['status']['message'])

    def test_imports_and_disabled_board_work_without_optional_dependencies(self):
        code = (
            'import sys\n'
            'sys.modules["cryptography"] = None\n'
            'sys.modules["websockets"] = None\n'
            'sys.path.insert(0, %r)\n'
            'sys.path.insert(0, %r)\n'
            'from tatai import paths\n'
            'from tatai.remote import settings\n'
            'from tatai.web import app, handler, routes\n'
            'from tatai.core.board import Board\n'
            'paths.DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)\n'
            'b = Board(("127.0.0.1", 0), handler.Handler)\n'
            'try:\n'
            '    assert b.start_relay() is False\n'
            '    snap = b.remote_status()\n'
            '    assert snap["state"] == "unavailable"\n'
            '    assert snap["crypto_available"] is False\n'
            '    assert snap["websockets_available"] is False\n'
            '    print("ok")\n'
            'finally:\n'
            '    b.server_close()\n'
        ) % (str(ROOT), str(ROOT / 'scripts'))
        proc = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), 'ok')

    def test_local_tool_allowed_and_legacy_remote_denied(self):
        # Local tool (X-Board-Token, no Origin) can read status and update settings.
        tool_hdrs = {'X-Board-Token': self.board.token}
        st, _, status = self.call('GET', '/api/remote/status', headers=tool_hdrs)
        self.assertEqual(st, 200, status)
        st, _, updated = self.call(
            'PUT', '/api/remote/settings', body={'agent_name': '工具改名'}, headers=tool_hdrs
        )
        self.assertEqual((st, updated['settings']['agent_name']), (200, '工具改名'))

        # Even in transition mode (enforce=False), unauthenticated remote requests (no User-Agent)
        # are strictly refused (403) on ALL /api/remote/* endpoints including pairing requests.
        self.board.auth.enforce = False
        for method, target in (
            ('GET', '/api/remote/status'),
            ('GET', '/api/remote/settings'),
            ('GET', '/api/remote/pairing/requests'),
            ('GET', '/api/remote/devices'),
        ):
            st, _, _ = self.call(method, target)
            self.assertEqual(st, 403, (method, target))


@requires_deps
class RemoteServiceEndToEndTests(_BoardHTTPMixin, unittest.TestCase):
    def setUp(self):
        self.start_board(enforce=True)
        self.tls_dir = tempfile.mkdtemp(prefix='tatai-m33-tls-')
        self.addCleanup(shutil.rmtree, self.tls_dir, True)
        ca_pem, cert_pem, key_pem = make_certificates(self.tls_dir)
        server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ssl.load_cert_chain(cert_pem, key_pem)
        self.client_ssl = ssl.create_default_context(cafile=ca_pem)
        self.relay = FakeRelay(ssl_context=server_ssl)
        self.addCleanup(self.relay.stop)
        self.addCleanup(self.board.stop_relay)
        self.board.set_relay_runtime_options(ssl_context=self.client_ssl, reconnect=fast_policy())
        self.devices = []
        self.addCleanup(self._close_devices)

    def _close_devices(self):
        for dev in self.devices:
            dev.close()

    def open_device(self, agent_id_b64):
        raw_agent_id = base64.urlsafe_b64decode(agent_id_b64 + '=' * (-len(agent_id_b64) % 4))
        dev = Device(self.relay.client_url, raw_agent_id, ssl_context=self.client_ssl)
        self.devices.append(dev)
        return dev

    def enable_remote(self, **extra):
        payload = {'enabled': True, 'relay_url': self.relay.url, 'agent_name': '测试塔台'}
        payload.update(extra)
        st, _, data = self.call('PUT', '/api/remote/settings', body=payload, headers=self.browser_headers(write=True))
        self.assertEqual(st, 200, data)
        wait_for(lambda: self.call('GET', '/api/remote/status', headers=self.browser_headers())[2]['state'] == 'online')
        return self.call('GET', '/api/remote/status', headers=self.browser_headers())[2]

    def pair_device_via_http(self, name='我的 iPhone', *, approver=None):
        """Create QR via local HTTP, pair a phone, confirm via local HTTP or an already-paired remote device."""
        st, _, created = self.call('POST', '/api/remote/pairing', body={}, headers=self.browser_headers(write=True))
        self.assertEqual(st, 200, created)
        pairing_url = created['pairing_url']
        link = parse_pairing_link(pairing_url)
        dev = Device(self.relay.client_url, link.agent_id, ssl_context=self.client_ssl)
        self.devices.append(dev)

        def confirm(code):
            expected_code = '%03d %03d' % divmod(code, 1000)

            def get_requests():
                if approver is None:
                    s, _, body = self.call('GET', '/api/remote/pairing/requests', headers=self.browser_headers())
                    self.assertEqual(s, 200)
                    return body['requests']
                s, _, raw = approver.request('GET', '/api/remote/pairing/requests')
                self.assertEqual(s, 200)
                return json.loads(raw)['requests']

            pending = wait_for(get_requests)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]['device_name'], name)
            self.assertEqual(pending[0]['verification_code'], expected_code)
            attempt_id = pending[0]['attempt_id']
            if approver is None:
                s, _, body = self.call(
                    'POST',
                    f'/api/remote/pairing/requests/{attempt_id}/confirm',
                    body={},
                    headers=self.browser_headers(write=True),
                )
                self.assertEqual(s, 200, body)
                self.assertTrue(body['confirmed'])
            else:
                s, _, raw = approver.request(
                    'POST',
                    f'/api/remote/pairing/requests/{attempt_id}/confirm',
                    [('content-type', 'application/json')],
                    b'{}',
                )
                self.assertEqual(s, 200, raw)
                self.assertTrue(json.loads(raw)['confirmed'])

        identity, result = dev.pair(pairing_url, name, confirm)
        self.assertEqual(result.status, ErrorCode.OK)
        dev.close()
        return identity, result.agent_public, pairing_url

    def test_full_closed_loop_enable_pair_forward_boundaries_rename_and_revoke(self):
        # 1. Unauthenticated access to /api/remote/* is rejected with 401 when enforce=True.
        st, _, _ = self.call('GET', '/api/remote/status')
        self.assertEqual(st, 401)

        # Insecure ws:// rejected by default (allow_insecure_loopback=False).
        st, _, err = self.call(
            'PUT',
            '/api/remote/settings',
            body={'enabled': True, 'relay_url': 'ws://127.0.0.1:9999'},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 400)
        self.assertIn('wss://', err['error'])

        # Local browser enables remote access over wss:// -> status becomes online.
        status = self.enable_remote()
        self.assertEqual(status['state'], 'online')
        self.assertTrue(status['enabled'])
        self.assertEqual(status['relay_url'], self.relay.url)
        self.assertTrue(status['crypto_available'])
        self.assertTrue(status['websockets_available'])
        self.assertIsNotNone(status['agent_id'])
        self.assertEqual(status['devices'], 0)
        self.assertEqual(status['pending_pairings'], 0)
        self.assertFalse(self.board.relay_service().config.legacy_forwarding_headers)

        # /api/summary reflects lightweight remote state for the menu bar.
        st, _, summary = self.call('GET', '/api/summary', headers=self.browser_headers())
        self.assertEqual(st, 200)
        self.assertEqual(summary['remote']['state'], 'online')
        self.assertTrue(summary['remote']['enabled'])

        # 2. Open /api/events SSE stream to verify pairing events bump event_seq in real time.
        sse_events = []
        sse_connected = threading.Event()
        sse_conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)

        def read_sse():
            try:
                sse_conn.request(
                    'GET',
                    '/api/events',
                    headers={'Host': f'127.0.0.1:{self.port}', 'Cookie': self.cookie},
                )
                resp = sse_conn.getresponse()
                sse_connected.set()
                while True:
                    line = resp.fp.readline()
                    if not line:
                        break
                    text = line.decode('utf-8', errors='replace').strip()
                    if text.startswith('data:'):
                        sse_events.append(text)
                        if len(sse_events) >= 3:
                            break
            except OSError:
                pass
            finally:
                sse_conn.close()

        sse_thread = threading.Thread(target=read_sse, daemon=True)
        sse_thread.start()
        self.assertTrue(sse_connected.wait(5))
        wait_for(lambda: len(sse_events) >= 1)
        initial_sse_count = len(sse_events)

        # Create QR pairing link and ensure pairing secret never appears in logs.
        root_logger = logging.getLogger('tatai')
        with self.assertLogs(root_logger, level='DEBUG') as captured:
            st, _, created = self.call('POST', '/api/remote/pairing', body={}, headers=self.browser_headers(write=True))
            self.assertEqual(st, 200, created)
            pairing_url = created['pairing_url']
            self.assertTrue(created['ok'])
            self.assertGreater(created['expires_in'], 500)
            st, _, cur = self.call('GET', '/api/remote/pairing', headers=self.browser_headers())
            self.assertEqual(st, 200)
            self.assertTrue(cur['active'])

            link = parse_pairing_link(pairing_url)
            secret_b64 = b64url_encode(link.secret)
            phone = Device(self.relay.client_url, link.agent_id, ssl_context=self.client_ssl)
            self.devices.append(phone)
            captured_attempt = []

            def on_code(code):
                wait_for(lambda: len(sse_events) > initial_sse_count, message='SSE did not advance on pairing request')
                s, _, reqs = self.call('GET', '/api/remote/pairing/requests', headers=self.browser_headers())
                self.assertEqual(s, 200)
                self.assertEqual(len(reqs['requests']), 1)
                req = reqs['requests'][0]
                self.assertEqual(req['verification_code'], '%03d %03d' % divmod(code, 1000))
                self.assertEqual(req['device_name'], '测试手机')
                captured_attempt.append(req['attempt_id'])

                # Status & summary show 1 pending pairing.
                s, _, st_now = self.call('GET', '/api/remote/status', headers=self.browser_headers())
                self.assertEqual((s, st_now['pending_pairings']), (200, 1))

                # Confirm the exact attempt_id.
                s, _, c_resp = self.call(
                    'POST',
                    f'/api/remote/pairing/requests/{req["attempt_id"]}/confirm',
                    body={},
                    headers=self.browser_headers(write=True),
                )
                self.assertEqual(s, 200, c_resp)
                self.assertTrue(c_resp['confirmed'])

            identity, pair_result = phone.pair(pairing_url, '测试手机', on_code)
            self.assertEqual(pair_result.status, ErrorCode.OK)
            phone.close()

        log_text = '\n'.join(captured.output)
        self.assertNotIn(pairing_url, log_text)
        self.assertNotIn(secret_b64, log_text)
        sse_conn.close()
        sse_thread.join(2)

        # Confirming an already-consumed attempt returns 409.
        st, _, _ = self.call(
            'POST',
            f'/api/remote/pairing/requests/{captured_attempt[0]}/confirm',
            body={},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 409)

        # 3. Paired phone establishes encrypted session and calls Board APIs without Origin, UA or Cookie.
        dev_id_b64 = b64url_encode(device_id_for(identity.public_raw))
        session_dev = self.open_device(status['agent_id'])
        accepted = session_dev.handshake(identity, pair_result.agent_public)
        self.assertEqual(accepted.agent_name, '测试塔台')

        # GET /api/sessions: succeeds and omits resume_command (proves is_local=False).
        st, _, raw = session_dev.request('GET', '/api/sessions')
        self.assertEqual(st, 200)
        sessions_body = json.loads(raw)
        self.assertEqual(len(sessions_body['sessions']), 1)
        self.assertNotIn('resume_command', sessions_body['sessions'][0])

        # GET /api/summary: succeeds remotely.
        st, _, raw = session_dev.request('GET', '/api/summary')
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)['remote']['state'], 'online')

        # GET /api/folders: succeeds with local=False.
        st, _, raw = session_dev.request('GET', '/api/folders?path=' + quote(str(self.workspace), safe=''))
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(raw)['local'])

        # GET /api/sessions/<sid>/file & /file-raw: remote file preview works!
        st, _, raw = session_dev.request('GET', f'/api/sessions/{SID}/file?path=README.md')
        self.assertEqual(st, 200, raw)
        preview = json.loads(raw)
        self.assertEqual(preview['kind'], 'markdown')
        self.assertIn('Hello Tatai!', preview['content'])

        st, _, raw = session_dev.request('GET', f'/api/sessions/{SID}/file-raw?path=README.md&download=1')
        self.assertEqual(st, 200)
        self.assertIn(b'Hello Tatai!', raw)

        # POST /api/sessions/<sid>/read without Origin/UA/Cookie -> 200!
        st, _, raw = session_dev.request(
            'POST', f'/api/sessions/{SID}/read', [('content-type', 'application/json')], b'{}'
        )
        self.assertEqual(st, 200, raw)
        self.assertTrue(json.loads(raw)['ok'])

        # POST /api/sessions/<sid>/uploads (image upload without Origin/UA/Cookie) -> 201!
        st, _, raw = session_dev.request('POST', f'/api/sessions/{SID}/uploads', [('content-type', 'image/png')], PNG)
        self.assertEqual(st, 201, raw)
        upload_url = json.loads(raw)['url']
        st, hdrs, fetched = session_dev.request('GET', upload_url)
        self.assertEqual((st, hdrs['content-type'], fetched), (200, 'image/png', PNG))

        # 4. Remote device is blocked (403) from admin /api/remote/* both via relay and directly on Board.
        for method, target, body in (
            ('PUT', '/api/remote/settings', b'{"allow_global_settings":true}'),
            ('GET', '/api/remote/settings', b''),
            ('GET', '/api/remote/status', b''),
            ('POST', '/api/remote/pairing', b'{}'),
            ('POST', '/api/remote/identity/reset', b'{"confirm":true}'),
            ('POST', f'/api/remote/devices/{dev_id_b64}/revoke', b'{}'),
        ):
            hdrs = [('content-type', 'application/json')] if method != 'GET' else []
            st, _, _ = session_dev.request(method, target, hdrs, body)
            self.assertEqual(st, 403, f'relay should block {method} {target}')

            # Direct server-side defense-in-depth with valid X-Tatai-* headers: still 403!
            direct_hdrs = {
                'X-Tatai-Principal': 'remote-device',
                'X-Tatai-Device-Id': dev_id_b64,
                'X-Tatai-Connector-Token': self.board.connector_token,
            }
            if method != 'GET':
                direct_hdrs['Content-Type'] = 'application/json'
            st_direct, _, _ = self.call(method, target, body=body if method != 'GET' else None, headers=direct_hdrs)
            self.assertEqual(st_direct, 403, f'board should block remote_device on {method} {target}')

        # 5. Local rename & revoke -> phone receives authenticated REVOKED and cannot reconnect.
        st, _, renamed = self.call(
            'POST',
            f'/api/remote/devices/{dev_id_b64}/rename',
            body={'name': '随身 iPhone'},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 200, renamed)
        st, _, devs = self.call('GET', '/api/remote/devices', headers=self.browser_headers())
        self.assertEqual([(d['name'], d['online']) for d in devs['devices']], [('随身 iPhone', True)])

        # Invalid device name -> 400; unknown valid device_id -> 404.
        st, _, _ = self.call(
            'POST',
            f'/api/remote/devices/{dev_id_b64}/rename',
            body={'name': 'bad\x07name'},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 400)
        unknown_id = b64url_encode(b'\x99' * 32)
        st, _, _ = self.call(
            'POST',
            f'/api/remote/devices/{unknown_id}/rename',
            body={'name': '不存在'},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 404)

        # Revoke active device.
        st, _, revoked = self.call(
            'POST',
            f'/api/remote/devices/{dev_id_b64}/revoke',
            body={},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 200, revoked)
        self.assertEqual(session_dev.closed_code(), ErrorCode.REVOKED)
        with self.assertRaises(DeviceError):
            session_dev.recv(5)
        self.assertEqual(session_dev.close_code, 4000 + ErrorCode.REVOKED)

        # Handshake after revocation fails with DEVICE_NOT_RECOGNIZED.
        again = self.open_device(status['agent_id'])
        with self.assertRaises(DeviceError) as caught:
            again.handshake(identity, pair_result.agent_public)
        self.assertEqual(caught.exception.code, ErrorCode.DEVICE_NOT_RECOGNIZED)

        # Revoking already-removed device returns 404.
        st, _, _ = self.call(
            'POST',
            f'/api/remote/devices/{dev_id_b64}/revoke',
            body={},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 404)

    def test_paired_remote_device_can_confirm_and_reject_new_device_pairings(self):
        status = self.enable_remote()
        id1, agent_pub, _ = self.pair_device_via_http('第一台手机')
        phone1 = self.open_device(status['agent_id'])
        phone1.handshake(id1, agent_pub)

        # Paired Phone 1 confirms Phone 2 over the relay (spec 11.6 / D6).
        id2, agent_pub2, _ = self.pair_device_via_http('第二台平板', approver=phone1)
        phone2 = self.open_device(status['agent_id'])
        phone2.handshake(id2, agent_pub2)
        st, _, _ = phone2.request('GET', '/api/sessions')
        self.assertEqual(st, 200)

        # Paired Phone 1 rejects Phone 3 over the relay.
        st, _, created = self.call('POST', '/api/remote/pairing', body={}, headers=self.browser_headers(write=True))
        self.assertEqual(st, 200)
        link = parse_pairing_link(created['pairing_url'])
        phone3 = Device(self.relay.client_url, link.agent_id, ssl_context=self.client_ssl)
        self.devices.append(phone3)

        def reject_via_phone1(code):
            pending = wait_for(lambda: json.loads(phone1.request('GET', '/api/remote/pairing/requests')[2])['requests'])
            self.assertEqual(len(pending), 1)
            s, _, raw = phone1.request(
                'POST',
                f'/api/remote/pairing/requests/{pending[0]["attempt_id"]}/reject',
                [('content-type', 'application/json')],
                b'{}',
            )
            self.assertEqual(s, 200, raw)
            self.assertTrue(json.loads(raw)['rejected'])

        _, result3 = phone3.pair(created['pairing_url'], '陌生设备', reject_via_phone1)
        self.assertEqual(result3.status, ErrorCode.PAIRING_REJECTED)

    def test_capability_hot_update_smooth_restart_cancel_identity_reset_and_reconnect(self):
        # Pairing / reconnect while disabled return 503.
        st, _, _ = self.call('POST', '/api/remote/pairing', body={}, headers=self.browser_headers(write=True))
        self.assertEqual(st, 503)
        st, _, _ = self.call('POST', '/api/remote/reconnect', body={}, headers=self.browser_headers(write=True))
        self.assertEqual(st, 503)

        status = self.enable_remote()
        identity, agent_pub, _ = self.pair_device_via_http('主力手机')
        phone = self.open_device(status['agent_id'])
        phone.handshake(identity, agent_pub)

        # Hot capability toggle: service instance stays the same and session stays alive!
        service_before = self.board.relay_service()
        connects_before = service_before.status()['connects']
        self.assertEqual(phone.request('GET', '/api/folders')[0], 200)
        st, _, updated = self.call(
            'PUT',
            '/api/remote/settings',
            body={'allow_folder_browse': False},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 200, updated)
        self.assertIs(self.board.relay_service(), service_before)
        self.assertEqual(self.board.relay_service().status()['connects'], connects_before)
        self.assertEqual(phone.request('GET', '/api/folders')[0], 403)

        # Changing agent_name smoothly stops old service and starts a new one.
        st, _, updated = self.call(
            'PUT',
            '/api/remote/settings',
            body={'agent_name': '新电脑名'},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 200, updated)
        self.assertIsNot(self.board.relay_service(), service_before)
        wait_for(lambda: self.board.remote_status()['state'] == 'online')
        phone_re = self.open_device(status['agent_id'])
        accepted = phone_re.handshake(identity, agent_pub)
        self.assertEqual(accepted.agent_name, '新电脑名')

        # Cancel pairing link aborts waiting phone.
        st, _, created = self.call('POST', '/api/remote/pairing', body={}, headers=self.browser_headers(write=True))
        self.assertEqual(st, 200)
        link = parse_pairing_link(created['pairing_url'])
        waiting_phone = Device(self.relay.client_url, link.agent_id, ssl_context=self.client_ssl)
        self.devices.append(waiting_phone)

        def do_cancel(code):
            wait_for(lambda: self.call('GET', '/api/remote/pairing/requests', headers=self.browser_headers())[2]['requests'])
            s, _, resp = self.call('POST', '/api/remote/pairing/cancel', body={}, headers=self.browser_headers(write=True))
            self.assertEqual((s, resp['ok']), (200, True))

        _, cancel_res = waiting_phone.pair(created['pairing_url'], '待取消手机', do_cancel)
        self.assertEqual(cancel_res.status, ErrorCode.PAIRING_INVALID)

        # Reconnect endpoint works when enabled.
        st, _, rec = self.call('POST', '/api/remote/reconnect', body={}, headers=self.browser_headers(write=True))
        self.assertEqual(st, 200, rec)
        wait_for(lambda: self.board.remote_status()['state'] == 'online')

        # Identity reset requires explicit {"confirm": true}.
        for bad_body in ({}, {'confirm': False}, {'confirm': 'yes'}):
            st, _, _ = self.call(
                'POST', '/api/remote/identity/reset', body=bad_body, headers=self.browser_headers(write=True)
            )
            self.assertEqual(st, 400, bad_body)
        old_agent_id = self.board.remote_status()['agent_id']
        st, _, reset_resp = self.call(
            'POST', '/api/remote/identity/reset', body={'confirm': True}, headers=self.browser_headers(write=True)
        )
        self.assertEqual(st, 200, reset_resp)
        self.assertNotEqual(reset_resp['agent_id'], old_agent_id)
        wait_for(lambda: self.board.remote_status()['state'] == 'online'
                 and self.board.remote_status()['agent_id'] == reset_resp['agent_id'])
        st, _, devs = self.call('GET', '/api/remote/devices', headers=self.browser_headers())
        self.assertEqual(devs['devices'], [])

        # Turning enabled=False stops the relay cleanly, and offline device/identity management still works.
        identity_off, _, _ = self.pair_device_via_http('离线测试手机')
        dev_off_id = b64url_encode(device_id_for(identity_off.public_raw))
        st, _, disabled = self.call(
            'PUT', '/api/remote/settings', body={'enabled': False}, headers=self.browser_headers(write=True)
        )
        self.assertEqual(st, 200, disabled)
        self.assertEqual(disabled['status']['state'], 'disabled')
        self.assertFalse(self.board.relay_service().running)

        st, _, devs = self.call('GET', '/api/remote/devices', headers=self.browser_headers())
        self.assertEqual((st, len(devs['devices']), devs['devices'][0]['online']), (200, 1, False))
        st, _, _ = self.call(
            'POST',
            f'/api/remote/devices/{dev_off_id}/rename',
            body={'name': '离线改名'},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 200)
        st, _, _ = self.call(
            'POST', f'/api/remote/devices/{dev_off_id}/revoke', body={}, headers=self.browser_headers(write=True)
        )
        self.assertEqual(st, 200)
        st, _, devs = self.call('GET', '/api/remote/devices', headers=self.browser_headers())
        self.assertEqual((st, devs['devices']), (200, []))
        st, _, offline_reset = self.call(
            'POST', '/api/remote/identity/reset', body={'confirm': True}, headers=self.browser_headers(write=True)
        )
        self.assertEqual(st, 200, offline_reset)
        self.assertTrue(offline_reset['agent_id'])

    def test_board_server_close_stops_relay_thread_without_leak(self):
        self.enable_remote()
        service = self.board.relay_service()
        self.assertTrue(service.running)
        self.board.shutdown()
        self.board.server_close()
        self.assertFalse(service.running)
        self.assertEqual(service.status()['state'], 'stopped')


@unittest.skipIf(_relay_skip(), _relay_skip())
class RealRelayBoardHttpTests(_BoardHTTPMixin, unittest.TestCase):
    """End-to-end test against the real private tatai_relay server (opt-in via TATAI_RELAY_REPO)."""

    def test_full_board_flow_through_real_relay(self):
        self.start_board(enforce=True)
        scratch = tempfile.mkdtemp(prefix='tatai-m33-real-relay-')
        self.addCleanup(shutil.rmtree, scratch, True)
        process = RelayProcess(scratch).start()
        self.addCleanup(process.stop)

        relay_url = 'ws://' + process.host
        self.board.set_relay_runtime_options(allow_insecure_loopback=True, reconnect=fast_policy())

        st, _, data = self.call(
            'PUT',
            '/api/remote/settings',
            body={'enabled': True, 'relay_url': relay_url, 'agent_name': '真机中继测试'},
            headers=self.browser_headers(write=True),
        )
        self.assertEqual(st, 200, data)
        wait_for(lambda: self.call('GET', '/api/remote/status', headers=self.browser_headers())[2]['state'] == 'online',
                 timeout=15)
        status = self.call('GET', '/api/remote/status', headers=self.browser_headers())[2]
        self.assertFalse(self.board.relay_service().config.legacy_forwarding_headers)

        # Pair phone through real relay.
        st, _, created = self.call('POST', '/api/remote/pairing', body={}, headers=self.browser_headers(write=True))
        self.assertEqual(st, 200, created)
        pairing_url = created['pairing_url']
        link = parse_pairing_link(pairing_url)
        client_url = relay_url + '/v1/client'
        phone = Device(client_url, link.agent_id)
        self.addCleanup(phone.close)

        def confirm(code):
            pending = wait_for(
                lambda: self.call('GET', '/api/remote/pairing/requests', headers=self.browser_headers())[2]['requests']
            )
            self.assertEqual(pending[0]['verification_code'], '%03d %03d' % divmod(code, 1000))
            s, _, resp = self.call(
                'POST',
                f'/api/remote/pairing/requests/{pending[0]["attempt_id"]}/confirm',
                body={},
                headers=self.browser_headers(write=True),
            )
            self.assertEqual((s, resp['confirmed']), (200, True))

        identity, pair_result = phone.pair(pairing_url, '真机手机', confirm)
        self.assertEqual(pair_result.status, ErrorCode.OK)
        phone.close()

        # Encrypted session through real relay -> real Board with enforce=True & legacy_forwarding_headers=False.
        dev = Device(client_url, link.agent_id)
        self.addCleanup(dev.close)
        accepted = dev.handshake(identity, pair_result.agent_public)
        self.assertEqual(accepted.agent_name, '真机中继测试')

        st, _, raw = dev.request('GET', '/api/sessions')
        self.assertEqual(st, 200)
        self.assertNotIn('resume_command', json.loads(raw)['sessions'][0])

        st, _, raw = dev.request('POST', f'/api/sessions/{SID}/read', [('content-type', 'application/json')], b'{}')
        self.assertEqual((st, json.loads(raw)['ok']), (200, True))

        st, _, raw = dev.request('POST', f'/api/sessions/{SID}/uploads', [('content-type', 'image/png')], PNG)
        self.assertEqual(st, 201, raw)

        st, _, _ = dev.request('PUT', '/api/remote/settings', [('content-type', 'application/json')], b'{"enabled":false}')
        self.assertEqual(st, 403)

        dev_id_b64 = b64url_encode(device_id_for(identity.public_raw))
        st, _, _ = self.call(
            'POST', f'/api/remote/devices/{dev_id_b64}/revoke', body={}, headers=self.browser_headers(write=True)
        )
        self.assertEqual(st, 200)
        self.assertEqual(dev.closed_code(), ErrorCode.REVOKED)
        with self.assertRaises(DeviceError):
            dev.recv(5)
        self.assertEqual(dev.close_code, 4000 + ErrorCode.REVOKED)

        relay_log = process.text()
        for secret in (SID, self.board.token, self.board.connector_token, b64url_encode(link.secret), '/api/'):
            self.assertNotIn(secret, relay_log)


if __name__ == '__main__':
    unittest.main()
