"""HTTP & storage tests for M4-1/M4-2/M4-3 local-only `/api/admin/*` endpoints and `/api/summary` app_prefs.

All tests run against isolated $TMPDIR data dirs and fake/mocked host adapters;
no real host CLI, host config, LaunchAgent, Keychain, or production port is ever touched.
"""
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from tatai import paths, storage
from tatai.core import board as core_board
from tatai.core.approvals import model as apr_model
from tatai.hosts.adapter import HostAdapter, STATUS_NOT_INSTALLED, STATUS_SUPPORTED, STATUS_UNVERIFIED
from tatai.hosts.registry import HostRegistry
from tatai.web import handler as web_handler

REMOTE_DEVICE_ID = 'A' * 43
SID_1 = '11111111-2222-4333-8444-555555555555'
SID_2 = '22222222-3333-4444-8555-666666666666'


class FakeHostAdapter(HostAdapter):
    """In-memory host adapter stub that records install/uninstall calls without touching the OS."""

    def __init__(self, host_id, display_name, endpoints, *, installed=True, version='1.5.14',
                 supported_status=STATUS_SUPPORTED, status_message=None, configured=True,
                 install_status='installed', sidecar_connected=True, transport_mode='app'):
        super().__init__()
        self.host_id = host_id
        self.display_name = display_name
        self.endpoints = tuple(endpoints)
        self._installed = installed
        self._version = version
        self._supported_status = supported_status
        self._status_message = status_message
        self._configured = configured
        self._install_status = install_status
        self._sidecar_connected = sidecar_connected
        self._transport_mode = transport_mode
        self.actions = []

    def detect(self, *, refresh=False, **kwargs):
        eps = {}
        for ep in self.endpoints:
            eps[ep] = {
                'endpoint': ep,
                'installed': self._installed,
                'path': f'/fake/bin/{self.host_id}' if self._installed else None,
                'version': self._version if self._installed else None,
                'raw_version': self._version if self._installed else None,
                'verified_range': '>= 1.0.0, < 2.0.0',
                'verified_version': '1.5.14',
                'supported_status': self._supported_status if self._installed else STATUS_NOT_INSTALLED,
                'status_message': self._status_message,
            }
        return {
            'host': self.host_id,
            'display_name': self.display_name,
            'installed': self._installed,
            'supported_status': self._supported_status if self._installed else STATUS_NOT_INSTALLED,
            'status_message': self._status_message,
            'checked_at': time.time(),
            'cli': {
                'installed': self._installed,
                'path': f'/fake/bin/{self.host_id}' if self._installed else None,
                'version': self._version if self._installed else None,
                'supported_status': self._supported_status if self._installed else STATUS_NOT_INSTALLED,
                'status_message': self._status_message,
            },
            'app': {
                'installed': self._installed,
                'path': f'/Applications/{self.display_name}.app' if self._installed else None,
                'version': self._version if self._installed else None,
                'supported_status': self._supported_status if self._installed else STATUS_NOT_INSTALLED,
                'status_message': self._status_message,
            },
            'endpoints': eps,
        }

    def cached_detection(self):
        return self.detect()

    def hook_status(self, *, data_dir=None, home=None, board=None):
        info = {
            'host': self.host_id,
            'configured': self._configured,
            'connected': self._configured and self._sidecar_connected,
            'plugin_id': f'fake-{self.host_id}',
            'plugin_version': '1.0.0' if self._configured else None,
            'install_status': self._install_status,
            'last_install': {'ok': self._install_status != 'error', 'version': '1.0.0'},
            'sessions': 0,
        }
        if self.host_id == 'antigravity':
            info['sidecar_configured'] = self._configured
            info['sidecar_connected'] = self._sidecar_connected
            info['transport_mode'] = self._transport_mode
        return info

    def capabilities(self, *, board=None, data_dir=None):
        return {
            ep: {
                'endpoint': ep,
                'host': self.host_id,
                'display_name': ep,
                'permission_tiers': ['host'] if ep in ('antigravity_app', 'trae') else ['ask', 'auto_edit', 'turbo'],
                'default_permission_tier': 'host' if ep in ('antigravity_app', 'trae') else 'ask',
                'supports_approval': ep not in ('antigravity_app', 'trae'),
                'supports_followup': True,
                'supports_new_session': ep not in ('claude_app', 'trae'),
                'supports_stop': ep != 'trae',
                'supports_model_switch': ep not in ('antigravity_app', 'trae'),
                'supports_effort_switch': ep not in ('antigravity_app', 'trae'),
                'supports_question_card': ep != 'trae',
                'supports_direct_app': ep in ('antigravity_app', 'trae'),
                'models': [],
                'efforts': [],
                'models_source': 'none',
                'notes': '',
            }
            for ep in self.endpoints
        }

    def install_hooks(self, *, data_dir=None, **kwargs):
        self.actions.append(('install', dict(kwargs)))
        self._configured = True
        self._install_status = 'installed'
        return {'installed': True, 'host': self.host_id, 'kwargs': kwargs}

    def uninstall_hooks(self, *, data_dir=None, **kwargs):
        self.actions.append(('uninstall', dict(kwargs)))
        self._configured = False
        self._install_status = 'not_installed'
        return {'removed': [f'fake-{self.host_id}']}


class AdminHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='tatai-admin-http-')
        self.data_dir = Path(self.tmp.name) / 'data'
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.patchers = [
            patch.object(paths, 'DATA_DIR', self.data_dir),
            patch.object(paths, 'READ_MARKERS_FILE', self.data_dir / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data_dir / 'archived-sessions.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data_dir / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data_dir / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data_dir / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data_dir / 'uploads' / '.drafts'),
            patch.object(core_board, 'observation_boundary', return_value=time.time() - 60),
        ]
        for p in self.patchers:
            p.start()

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.auth.enforce = True
        self.port = self.board.server_port
        self.origin = f'http://127.0.0.1:{self.port}'
        self.cookie_val = self.board.auth.issue_session_cookie_value()
        self.cookie_header = f'session_board_auth={self.cookie_val}'

        # Seed a deterministic fake HostRegistry so no real CLI/App is probed.
        self.fake_adapters = {
            'codex': FakeHostAdapter('codex', 'Codex', ('codex_app', 'codex_cli'),
                                     installed=True, version='0.167.0', supported_status=STATUS_SUPPORTED),
            'claude': FakeHostAdapter('claude', 'Claude', ('claude_app', 'claude_cli'),
                                      installed=True, version='9.9.9', supported_status=STATUS_UNVERIFIED,
                                      status_message='当前版本 9.9.9 未经验证，可能不稳定'),
            'antigravity': FakeHostAdapter('antigravity', 'Antigravity', ('antigravity_app', 'antigravity_cli'),
                                           installed=True, version='1.5.14', supported_status=STATUS_SUPPORTED,
                                           sidecar_connected=False, transport_mode='app'),
            'trae': FakeHostAdapter('trae', 'TRAE', ('trae',),
                                    installed=False, configured=False, install_status='not_installed'),
        }
        self.board.host_registry = HostRegistry(adapters=self.fake_adapters)
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            self.board.shutdown()
            self.board.server_close()
            self.thread.join(timeout=3)
        finally:
            for p in reversed(self.patchers):
                p.stop()
            self.tmp.cleanup()

    def _request(self, method, path, body=None, *, headers=None, principal='browser'):
        hdrs = {'Host': f'127.0.0.1:{self.port}'}
        if principal == 'browser':
            hdrs['Cookie'] = self.cookie_header
            hdrs['User-Agent'] = 'Mozilla/5.0'
            if method in ('POST', 'PUT'):
                hdrs['Origin'] = self.origin
        elif principal == 'local_tool':
            hdrs['X-Board-Token'] = self.board.token
        elif principal == 'remote':
            hdrs['X-Tatai-Principal'] = 'remote-device'
            hdrs['X-Tatai-Device-Id'] = REMOTE_DEVICE_ID
            hdrs['X-Tatai-Connector-Token'] = self.board.connector_token
        elif principal == 'anonymous':
            pass
        if headers:
            hdrs.update(headers)
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
            hdrs['Content-Length'] = str(len(raw_body))
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            try:
                parsed = json.loads(data.decode('utf-8'))
            except Exception:
                parsed = data.decode('utf-8', errors='replace')
            return resp.status, parsed
        finally:
            conn.close()

    def test_admin_endpoints_enforce_local_auth_and_reject_remote_and_csrf(self):
        endpoints = [
            ('GET', '/api/admin/health', None),
            ('GET', '/api/admin/storage', None),
            ('GET', '/api/admin/app-prefs', None),
            ('POST', '/api/admin/hosts/codex/install', {}),
            ('POST', '/api/admin/hosts/codex/uninstall', {}),
            ('POST', '/api/admin/hosts/codex/repair', {}),
            ('POST', '/api/admin/storage/prune', {'dry_run': True}),
            ('POST', '/api/admin/storage/clear', {'confirm': 'CLEAR'}),
            ('PUT', '/api/admin/app-prefs', {'auto_open_at_login': False}),
        ]
        # 1. Anonymous blocked with 401 when enforce=True
        for method, path, body in endpoints:
            status, _ = self._request(method, path, body, principal='anonymous')
            self.assertEqual(status, 401, f'anonymous {method} {path} expected 401, got {status}')

        # 2. Remote device blocked with 403 even with valid connector headers
        for method, path, body in endpoints:
            status, _ = self._request(method, path, body, principal='remote')
            self.assertEqual(status, 403, f'remote {method} {path} expected 403, got {status}')

        # 3. Remote device still blocked with 403 when enforce=False
        self.board.auth.enforce = False
        for method, path, body in endpoints:
            status, _ = self._request(method, path, body, principal='remote')
            self.assertEqual(status, 403, f'remote (enforce=False) {method} {path} expected 403, got {status}')
        self.board.auth.enforce = True

        # 4. Browser POST/PUT with foreign Origin rejected with 403
        for method, path, body in [e for e in endpoints if e[0] in ('POST', 'PUT')]:
            status, _ = self._request(
                method, path, body,
                principal='browser',
                headers={'Origin': 'https://evil.example'},
            )
            self.assertEqual(status, 403, f'bad origin {method} {path} expected 403, got {status}')

    def test_admin_health_aggregates_hosts_logs_spool_and_translocation(self):
        # Write synthetic service-control.log entries + hook-spool JSON files (plus one .tmp file to ignore).
        now = time.time()
        log_lines = [
            json.dumps({'time': now - 120, 'action': 'ensure_server', 'error': 'lsof timed out waiting for port'}),
            json.dumps({'time': now - 60, 'action': 'ensure_server', 'error': 'Runtime version mismatch; refusing replacement'}),
            json.dumps({'time': now - 90000, 'action': 'ensure_server', 'error': 'launchctl kickstart failed'}),
        ]
        (self.data_dir / 'service-control.log').write_text('\n'.join(log_lines) + '\n', encoding='utf-8')
        spool_dir = self.data_dir / 'hook-spool'
        spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (spool_dir / '001-stop.json').write_text('{"endpoint":"/internal/claude-hooks"}', encoding='utf-8')
        (spool_dir / '002-stop.json').write_text('{"endpoint":"/internal/board-hooks"}', encoding='utf-8')
        (spool_dir / '.tmp-partial.json').write_text('{}', encoding='utf-8')

        status, body = self._request('GET', '/api/admin/health?probe=1', principal='browser')
        self.assertEqual(status, 200)
        self.assertTrue(body['probed'])
        self.assertTrue(body['allow_hook_registration'])
        self.assertFalse(body['app_location']['translocated'])
        self.assertEqual(set(body['hosts'].keys()), {'codex', 'claude', 'antigravity', 'trae'})
        self.assertEqual(body['hosts']['codex']['version_status'], 'supported')
        self.assertEqual(body['hosts']['claude']['version_status'], 'unverified')
        self.assertEqual(body['hosts']['claude']['health_level'], 'ok')
        self.assertEqual(body['hosts']['trae']['version_status'], 'missing')
        self.assertEqual(body['hosts']['antigravity']['health_level'], 'ok')
        self.assertEqual(body['spool_pending'], 2)
        self.assertEqual(body['hook_failures']['total'], 3)
        self.assertEqual(body['hook_failures']['recent_24h'], 2)
        self.assertEqual(body['hook_failures']['categories']['lsof_timeout'], 1)
        self.assertEqual(body['hook_failures']['categories']['runtime_mismatch'], 1)
        self.assertEqual(body['hook_failures']['categories']['launchd'], 1)
        self.assertIn('remote', body)
        self.assertIn('feishu', body)
        self.assertEqual(body['overall_status'], 'warn')

        # When TATAI_ALLOW_HOOK_REGISTRATION=0, health flags translocation error
        with patch.dict(os.environ, {'TATAI_ALLOW_HOOK_REGISTRATION': '0'}):
            st2, body2 = self._request('GET', '/api/admin/health', principal='local_tool')
        self.assertEqual(st2, 200)
        self.assertFalse(body2['allow_hook_registration'])
        self.assertTrue(body2['app_location']['translocated'])
        self.assertEqual(body2['overall_status'], 'error')

    def test_host_install_uninstall_repair_and_translocation_block(self):
        # Unknown host -> 400
        st, body = self._request('POST', '/api/admin/hosts/unknown/install', {})
        self.assertEqual(st, 400)
        self.assertEqual(body['error'], 'unknown_host')

        # App Translocation blocks install & repair with 409, allows uninstall
        with patch.dict(os.environ, {'TATAI_ALLOW_HOOK_REGISTRATION': '0'}):
            st_i, body_i = self._request('POST', '/api/admin/hosts/claude/install', {})
            self.assertEqual(st_i, 409)
            self.assertIn('应用程序', body_i['message'])
            st_r, body_r = self._request('POST', '/api/admin/hosts/claude/repair', {})
            self.assertEqual(st_r, 409)
            self.assertIn('应用程序', body_r['message'])
            st_u, body_u = self._request('POST', '/api/admin/hosts/claude/uninstall', {})
            self.assertEqual(st_u, 200)
            self.assertTrue(body_u['ok'])

        seq_before = self.board.event_seq
        st1, b1 = self._request('POST', '/api/admin/hosts/claude/install', {})
        self.assertEqual(st1, 200)
        self.assertTrue(b1['ok'])
        self.assertTrue(b1['hooks']['configured'])
        self.assertGreater(self.board.event_seq, seq_before)

        seq_mid = self.board.event_seq
        st2, b2 = self._request('POST', '/api/admin/hosts/antigravity/repair', {})
        self.assertEqual(st2, 200)
        self.assertTrue(b2['ok'])
        self.assertIn('antigravity', b2['result'])
        self.assertGreater(self.board.event_seq, seq_mid)

        # Fallback path when adapter raises NotImplementedError (delegates to integration module)
        class UnimplementedAdapter(FakeHostAdapter):
            def install_hooks(self, *, data_dir=None, **kwargs):
                raise NotImplementedError()

            def uninstall_hooks(self, *, data_dir=None, **kwargs):
                raise NotImplementedError()

        self.fake_adapters['claude'] = UnimplementedAdapter('claude', 'Claude', ('claude_app', 'claude_cli'))
        self.board.host_registry = HostRegistry(adapters=self.fake_adapters)
        with patch('claude_integration.apply', return_value={'ok': True, 'version': '1.3.0'}) as mock_apply, \
             patch('claude_integration.uninstall', return_value={'removed': ['session-board-claude@session-board-local']}) as mock_un:
            st3, b3 = self._request('POST', '/api/admin/hosts/claude/install', {})
            self.assertEqual(st3, 200)
            self.assertEqual(b3['result']['version'], '1.3.0')
            mock_apply.assert_called_once()
            st4, b4 = self._request('POST', '/api/admin/hosts/claude/uninstall', {})
            self.assertEqual(st4, 200)
            mock_un.assert_called_once()

    def test_storage_inventory_prune_and_clear_data(self):
        # Seed SQLite state + ephemeral files + tokens + remote/feishu settings + approval ticket
        now = time.time()
        old_ts = now - 60 * 86400
        storage.upsert_observed_sessions(self.data_dir, [{
            'session_id': SID_1,
            'provider': 'claude',
            'title': 'Old task',
            'status': 'completed',
            'updated_at': old_ts,
            'last_activity_at': old_ts,
        }, {
            'session_id': SID_2,
            'provider': 'codex',
            'title': 'Active task',
            'status': 'running',
            'updated_at': now,
            'last_activity_at': now,
        }])
        storage.save_read_marker(self.data_dir, SID_1, old_ts)
        storage.set_archived_session(self.data_dir, SID_1, old_ts)
        storage.record_followup_request(self.data_dir, SID_1, 'req-1', old_ts)
        storage.set_kv(self.data_dir, 'app_prefs', {'onboarding_completed': True, 'onboarding_dismissed': False, 'auto_open_at_login': False})

        with self.board.lock:
            self.board.sessions[SID_1] = {'session_id': SID_1, 'provider': 'claude', 'status': 'completed', 'updated_at': old_ts}
            self.board.sessions[SID_2] = {'session_id': SID_2, 'provider': 'codex', 'status': 'running', 'updated_at': now}
            self.board.read_markers[SID_1] = old_ts
            self.board.archived_sessions[SID_1] = old_ts

        # Ephemeral files: one expired upload for old session, one for active session
        old_upload = self.data_dir / 'uploads' / SID_1 / 'old.png'
        old_upload.parent.mkdir(parents=True, exist_ok=True)
        old_upload.write_bytes(b'x' * 2048)
        os.utime(old_upload, (old_ts, old_ts))

        active_upload = self.data_dir / 'uploads' / SID_2 / 'keep.png'
        active_upload.parent.mkdir(parents=True, exist_ok=True)
        active_upload.write_bytes(b'y' * 1024)
        os.utime(active_upload, (old_ts, old_ts))

        handoff = self.data_dir / 'handoffs' / f'{SID_1}.md'
        handoff.parent.mkdir(parents=True, exist_ok=True)
        handoff.write_text('# handoff', encoding='utf-8')
        os.utime(handoff, (old_ts, old_ts))

        inline_img = self.data_dir / 'inline-images' / 'img.png'
        inline_img.parent.mkdir(parents=True, exist_ok=True)
        inline_img.write_bytes(b'z' * 512)
        os.utime(inline_img, (old_ts, old_ts))

        # Local auth tokens & optional credential files
        token_file = self.data_dir / 'token'
        token_file.write_text('keep-local-token', encoding='utf-8')
        conn_token_file = self.data_dir / 'connector-token'
        self.assertTrue(conn_token_file.is_file())
        (self.data_dir / 'remote-settings.json').write_text('{"enabled":false}', encoding='utf-8')
        (self.data_dir / 'feishu-settings.json').write_text('{"enabled":false}', encoding='utf-8')
        (self.data_dir / 'pinned-sessions.json').write_text(json.dumps({SID_1: now}), encoding='utf-8')
        (self.data_dir / 'custom-titles.json').write_text(json.dumps({SID_1: '自定义名'}), encoding='utf-8')

        self.board.approvals.open(
            session_id=SID_2,
            endpoint='codex_cli',
            kind='command',
            tool='Bash',
            title='run ls',
            channel='codex_app_server',
            options=('allow_once', 'deny'),
        )
        self.assertTrue((self.data_dir / 'approvals.json').is_file())

        # 1. GET /api/admin/storage
        st, inv = self._request('GET', '/api/admin/storage')
        self.assertEqual(st, 200)
        self.assertTrue(inv['db_exists'])
        self.assertEqual(inv['tables']['observed_sessions'], 2)
        self.assertEqual(inv['directories']['uploads']['bytes'], 3072)
        self.assertGreater(inv['ephemeral_total_bytes'], 0)

        # 2. POST /api/admin/storage/prune dry_run=True does not delete files
        st_d, dry = self._request('POST', '/api/admin/storage/prune', {'dry_run': True, 'max_age_days': 30})
        self.assertEqual(st_d, 200)
        self.assertTrue(dry['dry_run'])
        self.assertEqual(dry['removed_files'], 3)  # old_upload + handoff + inline_img
        self.assertTrue(old_upload.is_file())
        self.assertTrue(active_upload.is_file())

        # 3. POST /api/admin/storage/prune dry_run=False deletes expired, keeps active session upload
        st_p, pruned = self._request('POST', '/api/admin/storage/prune', {'dry_run': False, 'max_age_days': 30})
        self.assertEqual(st_p, 200)
        self.assertFalse(pruned['dry_run'])
        self.assertEqual(pruned['removed_files'], 3)
        self.assertFalse(old_upload.exists())
        self.assertTrue(active_upload.is_file())

        # 4. POST /api/admin/storage/clear requires exact {"confirm": "CLEAR"}
        st_bad, _ = self._request('POST', '/api/admin/storage/clear', {'confirm': 'clear'})
        self.assertEqual(st_bad, 400)
        st_bad2, _ = self._request('POST', '/api/admin/storage/clear', {})
        self.assertEqual(st_bad2, 400)

        # 5. Valid clear wipes sessions, uploads, approvals, pins, but keeps tokens, creds, and app_prefs
        seq_before = self.board.event_seq
        st_c, cleared = self._request('POST', '/api/admin/storage/clear', {'confirm': 'CLEAR'})
        self.assertEqual(st_c, 200)
        self.assertTrue(cleared['ok'])
        self.assertFalse(cleared['credentials_cleared'])
        self.assertGreater(self.board.event_seq, seq_before)
        self.assertEqual(len(self.board.sessions), 0)
        self.assertEqual(len(self.board.read_markers), 0)
        self.assertEqual(len(self.board.archived_sessions), 0)
        self.assertEqual(len(self.board.approvals.list()), 0)
        self.assertFalse(active_upload.exists())
        self.assertFalse((self.data_dir / 'approvals.json').exists())
        self.assertFalse((self.data_dir / 'pinned-sessions.json').exists())
        self.assertFalse((self.data_dir / 'custom-titles.json').exists())
        self.assertEqual(cleared['storage']['tables']['observed_sessions'], 0)
        # Preserved auth tokens & settings
        self.assertEqual(token_file.read_text(encoding='utf-8'), 'keep-local-token')
        self.assertTrue(conn_token_file.is_file())
        self.assertTrue((self.data_dir / 'remote-settings.json').is_file())
        self.assertTrue((self.data_dir / 'feishu-settings.json').is_file())
        st_prefs, prefs_body = self._request('GET', '/api/admin/app-prefs')
        self.assertEqual(st_prefs, 200)
        self.assertTrue(prefs_body['onboarding_completed'])

        # 6. Clear with include_credentials=True also removes remote & feishu configs, still keeps local tokens
        st_c2, cleared2 = self._request('POST', '/api/admin/storage/clear', {
            'confirm': 'CLEAR',
            'include_credentials': True,
        })
        self.assertEqual(st_c2, 200)
        self.assertTrue(cleared2['credentials_cleared'])
        self.assertFalse((self.data_dir / 'remote-settings.json').exists())
        self.assertFalse((self.data_dir / 'feishu-settings.json').exists())
        self.assertEqual(token_file.read_text(encoding='utf-8'), 'keep-local-token')
        self.assertTrue(conn_token_file.is_file())

    def test_app_prefs_crud_and_summary_exposure(self):
        # Fresh directory returns defaults without creating SQLite DB
        self.assertFalse(storage.db_exists(self.data_dir))
        st, body = self._request('GET', '/api/admin/app-prefs')
        self.assertEqual(st, 200)
        self.assertEqual(body['prefs'], {
            'onboarding_completed': False,
            'onboarding_dismissed': False,
            'auto_open_at_login': True,
            'enabled_endpoints': None,
        })
        self.assertFalse(storage.db_exists(self.data_dir))

        st_sum, summary = self._request('GET', '/api/summary', principal='local_tool')
        self.assertEqual(st_sum, 200)
        self.assertEqual(summary['app_prefs'], {
            'onboarding_completed': False,
            'onboarding_dismissed': False,
            'auto_open_at_login': True,
            'enabled_endpoints': None,
        })

        # Invalid field / type rejected with 400
        st_err1, _ = self._request('PUT', '/api/admin/app-prefs', {'unknown_key': True})
        self.assertEqual(st_err1, 400)
        st_err2, _ = self._request('PUT', '/api/admin/app-prefs', {'auto_open_at_login': 'yes'})
        self.assertEqual(st_err2, 400)
        st_err3, _ = self._request('PUT', '/api/admin/app-prefs', {'enabled_endpoints': ['invalid_ep']})
        self.assertEqual(st_err3, 400)

        # Partial update persists and surfaces in /api/summary
        seq_before = self.board.event_seq
        st_put, put_body = self._request('PUT', '/api/admin/app-prefs', {
            'onboarding_completed': True,
            'auto_open_at_login': False,
            'enabled_endpoints': ['codex_app', 'antigravity_app'],
        })
        self.assertEqual(st_put, 200)
        self.assertTrue(put_body['ok'])
        self.assertTrue(put_body['onboarding_completed'])
        self.assertFalse(put_body['onboarding_dismissed'])
        self.assertFalse(put_body['auto_open_at_login'])
        self.assertEqual(put_body['enabled_endpoints'], ['codex_app', 'antigravity_app'])
        self.assertGreater(self.board.event_seq, seq_before)

        st_sum2, summary2 = self._request('GET', '/api/summary', principal='local_tool')
        self.assertEqual(st_sum2, 200)
        self.assertEqual(summary2['app_prefs'], {
            'onboarding_completed': True,
            'onboarding_dismissed': False,
            'auto_open_at_login': False,
            'enabled_endpoints': ['codex_app', 'antigravity_app'],
        })

        # Health should be Ready ('ok', 0 issues) when user enabled a subset of hosts and they are installed!
        self.fake_adapters['claude']._configured = False
        self.fake_adapters['claude']._install_status = 'not_installed'
        st_h, h_body = self._request('GET', '/api/admin/health?probe=1')
        self.assertEqual(st_h, 200)
        self.assertEqual(h_body['overall_status'], 'ok')
        self.assertEqual(h_body['issue_count'], 0)

    def test_admin_health_aiden_gateway_and_concurrency_observability(self):
        import app_server_bridge
        from tatai.web.handlers import admin as admin_handlers

        # Silence unrelated host issues so overall_status isolates Aiden gateway behavior.
        self.fake_adapters['claude']._configured = False
        self.fake_adapters['claude']._install_status = 'not_installed'

        # 1. Unconfigured Aiden must NOT emit any warn issue, while concurrency stats are present.
        with patch.object(admin_handlers, '_read_aiden_gateway_status', return_value={
            'configured': False, 'online': False, 'base_url': '',
            'available_models': [], 'cooldowns': {}, 'aiden_61_ready': False, 'last_ensure_error': None,
        }):
            st, body = self._request('GET', '/api/admin/health?probe=0')
        self.assertEqual(st, 200)
        self.assertEqual(body['overall_status'], 'ok')
        self.assertEqual(body['issue_count'], 0)
        self.assertFalse(body['aiden_gateway']['configured'])
        self.assertIn('concurrency', body)
        self.assertTrue({'codex_bridge', 'codex_exec', 'antigravity', 'global_worker'} <= set(body['concurrency'].keys()))

        # 2. Configured & online with 6.1 ready -> healthy, no warn.
        with patch.object(admin_handlers, '_read_aiden_gateway_status', return_value={
            'configured': True, 'online': True, 'base_url': 'http://127.0.0.1:4141/v1',
            'available_models': ['gpt-6.1-sol', 'gemini-4-neon'], 'cooldowns': {},
            'aiden_61_ready': True, 'last_ensure_error': None,
        }):
            st2, body2 = self._request('GET', '/api/admin/health?probe=0')
        self.assertEqual(st2, 200)
        self.assertEqual(body2['overall_status'], 'ok')
        self.assertFalse(any(i.get('code') == 'aiden_gateway_offline' for i in body2['issues']))
        self.assertTrue(body2['aiden_gateway']['aiden_61_ready'])

        # 3. Configured & offline -> emits warn issue aiden_gateway_offline and sets overall_status='warn'.
        with patch.object(admin_handlers, '_read_aiden_gateway_status', return_value={
            'configured': True, 'online': False, 'base_url': 'http://127.0.0.1:4141/v1',
            'available_models': [], 'cooldowns': {}, 'aiden_61_ready': False,
            'last_ensure_error': 'connection refused',
        }):
            st3, body3 = self._request('GET', '/api/admin/health?probe=0')
        self.assertEqual(st3, 200)
        self.assertEqual(body3['overall_status'], 'warn')
        aiden_issues = [i for i in body3['issues'] if i.get('code') == 'aiden_gateway_offline']
        self.assertEqual(len(aiden_issues), 1)
        self.assertEqual(aiden_issues[0]['severity'], 'warn')
        self.assertEqual(aiden_issues[0]['source'], 'aiden_gateway')
        self.assertIn('官方模型', aiden_issues[0]['message'])
        self.assertIn('connection refused', aiden_issues[0]['message'])

        # 4. Configured & online=True but not aiden_61_ready and no available_models -> also warns.
        with patch.object(admin_handlers, '_read_aiden_gateway_status', return_value={
            'configured': True, 'online': True, 'base_url': 'http://127.0.0.1:4141/v1',
            'available_models': [], 'cooldowns': {}, 'aiden_61_ready': False, 'last_ensure_error': None,
        }):
            st4, body4 = self._request('GET', '/api/admin/health?probe=0')
        self.assertEqual(st4, 200)
        self.assertEqual(body4['overall_status'], 'warn')
        self.assertTrue(any(i.get('code') == 'aiden_gateway_offline' for i in body4['issues']))

        # 5. Exception in app_server_bridge.aiden_gateway_runtime_status never causes HTTP 500.
        with patch.object(app_server_bridge, 'aiden_gateway_runtime_status', side_effect=RuntimeError('boom')):
            st5, body5 = self._request('GET', '/api/admin/health?probe=0')
        self.assertEqual(st5, 200)
        self.assertEqual(body5['overall_status'], 'ok')
        self.assertFalse(body5['aiden_gateway']['configured'])


if __name__ == '__main__':
    unittest.main()
