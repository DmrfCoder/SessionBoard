"""End-to-end HTTP and runtime integration tests for M4-4:
Feishu settings & SecretStore (Keychain + 0600 file fallback), /api/feishu/* local-only HTTP API,
test-token / test-card / email open_id binding, two-way approval ticket sync with remote_cap and
operator authorization, question-card two-way sync, completion/error filtering, initial seed,
10-minute card folding, and relay web-shell deep links.

Everything runs against loopback HTTP servers, injected fake connectors, and isolated $TMPDIR
storage; no real network calls, no lark-cli, and no real macOS Keychain (`security`) calls.
"""

import base64
import http.client
import json
import logging
import os
from pathlib import Path
import stat
import subprocess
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

import antigravity_sessions as agy_sessions
import antigravity_statusline
import claude_statusline
import confirmation_gate
import folder_picker
import session_hosts

from tatai import paths
from tatai.core import board as core_board
from tatai.core.approvals import model as apr_model
from tatai.hosts.antigravity import app as antigravity_app
from tatai.hosts.antigravity.state import antigravity_waits
from tatai.hosts.claude.state import claude_waits
from tatai.integrations.feishu import cards as feishu_cards
from tatai.integrations.feishu import errors as feishu_errors
from tatai.integrations.feishu import settings as feishu_settings
from tatai.integrations.feishu.service import session_url
from tatai.remote import settings as remote_settings
from tatai.web import handler as web_handler
from tests.test_feishu_channel import (
    APP_ID,
    APP_SECRET,
    ENDPOINT_PATH,
    MSG_PATH,
    TOKEN,
    TOKEN_PATH,
    FakeConn,
    FakeConnector,
    FakePlatform,
    callback_values,
    card_event,
    data_frame,
    decode_reply,
    endpoint_ok,
    sent_ok,
    token_ok,
    wait_until,
)

SID_CLAUDE = '11111111-2222-4333-8444-555555555555'
SID_CODEX = '22222222-3333-4444-8555-666666666666'
SID_AGY = '33333333-4444-4555-8666-777777777777'
SID_OLD = '44444444-5555-4666-8777-888888888888'
REMOTE_DEVICE_ID = 'A' * 43


def _patch_path(message_id):
    return MSG_PATH + '/' + message_id


def _card_from_send(record):
    body = record['json']
    return json.loads(body['content'])


def _card_from_patch(record):
    body = record['json']
    return json.loads(body['content'])


def _push_click(conn, value, *, operator='ou_owner01', chat='oc_chat1', message_id='om_1', event_id='ev_1'):
    event = card_event(event_id=event_id, value=value, open_id=operator)
    event['event']['context']['open_chat_id'] = chat
    event['event']['context']['open_message_id'] = message_id
    payload = json.dumps(event).encode('utf-8')
    conn.inbox.put(data_frame(payload, message_id='m_' + event_id).encode())
    return decode_reply(conn.frames(timeout=4.0))


class _FakeBridgeWithQuestion:
    def __init__(self, group):
        self._group = group
        self.answers = []

    def pending_questions(self):
        return [dict(self._group)] if self._group else []

    def answer_question(self, payload):
        self.answers.append(dict(payload))
        self._group = None
        return {'ok': True, 'resolved': True}


class FeishuSettingsAndSecretsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name).resolve() / 'data'
        self.data.mkdir(mode=0o700)

    def test_settings_0600_atomic_and_rejects_symlink_and_wide_mode(self):
        saved = feishu_settings.save_feishu_settings(
            {'enabled': False, 'domain': 'lark', 'app_id': APP_ID,
             'recipient': {'type': 'open_id', 'id': 'ou_owner01'}},
            self.data,
        )
        self.assertEqual(saved['domain'], 'lark')
        target = feishu_settings.settings_path(self.data)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        loaded = feishu_settings.load_feishu_settings(self.data)
        self.assertEqual(loaded['recipient'], {'type': 'open_id', 'id': 'ou_owner01'})

        # Wide permissions rejected on read.
        os.chmod(target, 0o644)
        with self.assertRaises(feishu_settings.FeishuStorageError):
            feishu_settings.load_feishu_settings(self.data)
        os.chmod(target, 0o600)

        # Symlink rejected on read and write.
        real = self.data / 'other.json'
        real.write_text('{}', encoding='utf-8')
        os.chmod(real, 0o600)
        target.unlink()
        target.symlink_to(real)
        with self.assertRaises(feishu_settings.FeishuStorageError):
            feishu_settings.load_feishu_settings(self.data)
        with self.assertRaises(feishu_settings.FeishuStorageError):
            feishu_settings.save_feishu_settings({'enabled': False}, self.data)

    def test_file_secret_store_0600_and_cleanup(self):
        store = feishu_settings.FileSecretStore(self.data)
        self.assertIsNone(store.get(APP_ID))
        self.assertEqual(store.set(APP_ID, APP_SECRET), 'file')
        self.assertEqual(stat.S_IMODE(store.path.stat().st_mode), 0o600)
        self.assertEqual(store.get(APP_ID), APP_SECRET)
        store.delete(APP_ID)
        self.assertIsNone(store.get(APP_ID))
        self.assertFalse(store.path.exists())

    def test_keychain_secret_store_invokes_security_and_falls_back_to_file(self):
        calls = []
        vault = {}

        def fake_runner(argv, **kwargs):
            import shlex
            calls.append((list(argv), kwargs.get('timeout'), kwargs.get('input')))
            cmd = argv[1]
            if cmd == '-i':
                tokens = shlex.split(kwargs.get('input') or '')
                if tokens and tokens[0] == 'add-generic-password':
                    vault[tokens[tokens.index('-a') + 1]] = tokens[tokens.index('-w') + 1]
                    return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
            if cmd == 'find-generic-password':
                acct = argv[argv.index('-a') + 1]
                if acct in vault:
                    return subprocess.CompletedProcess(argv, 0, stdout=vault[acct] + '\n', stderr='')
                return subprocess.CompletedProcess(argv, 44, stdout='', stderr='not found')
            if cmd == 'delete-generic-password':
                vault.pop(argv[argv.index('-a') + 1], None)
                return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
            return subprocess.CompletedProcess(argv, 1, stdout='', stderr='unknown')

        fallback = feishu_settings.FileSecretStore(self.data)
        fallback.set(APP_ID, 'old-fallback-secret-1234')
        store = feishu_settings.KeychainSecretStore(
            fallback=fallback, runner=fake_runner, platform_name='darwin', timeout=2.5,
        )
        # Empty app_id never invokes security.
        self.assertIsNone(store.get(''))
        self.assertEqual(calls, [])

        backend = store.set(APP_ID, APP_SECRET)
        self.assertEqual(backend, 'keychain')
        self.assertEqual(calls[0][0], ['/usr/bin/security', '-i'])
        self.assertEqual(calls[0][1], 2.5)
        self.assertNotIn(APP_SECRET, ' '.join(calls[0][0]))
        self.assertIn('add-generic-password', calls[0][2])
        # Stale fallback copy removed when keychain succeeded.
        self.assertFalse(fallback.path.exists())
        self.assertEqual(store.get(APP_ID), APP_SECRET)
        store.delete(APP_ID)
        self.assertIsNone(store.get(APP_ID))

        # When keychain times out / errors, falls back cleanly to 0600 file.
        def failing_runner(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get('timeout', 1.0))

        store_fb = feishu_settings.KeychainSecretStore(
            fallback=fallback, runner=failing_runner, platform_name='darwin',
        )
        self.assertEqual(store_fb.set(APP_ID, APP_SECRET), 'file')
        self.assertEqual(stat.S_IMODE(fallback.path.stat().st_mode), 0o600)
        self.assertEqual(store_fb.get(APP_ID), APP_SECRET)

    def test_operator_authorization_and_filters(self):
        dm_cfg = {'recipient': {'type': 'open_id', 'id': 'ou_me'}, 'allowed_operators': []}
        self.assertEqual(feishu_settings.is_operator_allowed(dm_cfg, 'ou_me')[0], True)
        self.assertEqual(feishu_settings.is_operator_allowed(dm_cfg, 'ou_other')[0], False)

        group_cfg = {'recipient': {'type': 'chat_id', 'id': 'oc_grp'}, 'allowed_operators': []}
        ok, msg = feishu_settings.is_operator_allowed(group_cfg, 'ou_anyone')
        self.assertFalse(ok)
        self.assertIn('open_id', msg)

        group_allow = {'recipient': {'type': 'chat_id', 'id': 'oc_grp'}, 'allowed_operators': ['ou_boss']}
        self.assertTrue(feishu_settings.is_operator_allowed(group_allow, 'ou_boss')[0])
        self.assertFalse(feishu_settings.is_operator_allowed(group_allow, 'ou_member')[0])

        filt = feishu_settings.validate_feishu_settings({
            'enabled': True,
            'app_id': APP_ID,
            'categories': {'completion': True, 'approval': True, 'question': False, 'error': False},
            'endpoints': ['claude_cli', 'codex_app'],
            'projects': ['demo-app', str(self.data / 'subproj')],
        }, has_secret=True)
        self.assertTrue(feishu_settings.should_notify(
            filt, category='completion', endpoint='claude_cli', project_name='demo-app', cwd='/tmp/demo-app'))
        self.assertTrue(feishu_settings.should_notify(
            filt, category='approval', endpoint='codex_app', project_name='other', cwd=str(self.data / 'subproj' / 'pkg')))
        self.assertFalse(feishu_settings.should_notify(
            filt, category='question', endpoint='claude_cli', project_name='demo-app'))
        self.assertFalse(feishu_settings.should_notify(
            filt, category='error', endpoint='claude_cli', project_name='demo-app'))
        self.assertFalse(feishu_settings.should_notify(
            filt, category='completion', endpoint='antigravity_cli', project_name='demo-app'))
        self.assertFalse(feishu_settings.should_notify(
            filt, category='completion', endpoint='claude_cli', project_name='other-proj', cwd='/tmp/other'))

    def test_session_url_uses_relay_or_loopback_fallback(self):
        class StubBoard:
            server_port = 51234

            def __init__(self, relay):
                self._relay = relay

            def relay_settings(self):
                return self._relay

        self.assertEqual(
            session_url(StubBoard({'enabled': True, 'relay_url': 'wss://relay.example.cn'}), SID_CLAUDE),
            'https://relay.example.cn/?task=' + SID_CLAUDE,
        )
        self.assertEqual(
            session_url(StubBoard({'enabled': True, 'relay_url': 'wss://relay.example.cn/v1/agent'}), SID_CLAUDE),
            'https://relay.example.cn/?task=' + SID_CLAUDE,
        )
        self.assertEqual(
            session_url(StubBoard({'enabled': True, 'relay_url': 'https://relay.example.cn:8443'}), SID_CLAUDE),
            'https://relay.example.cn:8443/?task=' + SID_CLAUDE,
        )
        self.assertEqual(
            session_url(StubBoard({'enabled': False, 'relay_url': 'wss://relay.example.cn'}), SID_CLAUDE),
            'http://127.0.0.1:51234/?task=' + SID_CLAUDE,
        )


class _FeishuBoardFixture(unittest.TestCase):
    """Isolated Board + loopback FakePlatform + injected FakeConnector + Memory/File SecretStore."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.data = self.root / 'data'
        self.data.mkdir(mode=0o700)
        self.workspace = self.home / 'projects' / 'alpha-app'
        self.workspace.mkdir(parents=True)

        self.platform = FakePlatform()
        self.addCleanup(self.platform.close)
        self._msg_seq = 0
        self.platform.route('POST', TOKEN_PATH, token_ok())
        self.platform.route('POST', MSG_PATH, self._next_sent_ok)
        self.platform.route('POST', ENDPOINT_PATH, endpoint_ok())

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
        self.board.auth.enforce = True
        self.port = self.board.server_port
        self.origin = 'http://127.0.0.1:%d' % self.port
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)

        self.conns = []

        def make_connector():
            conn = FakeConn()
            self.conns.append(conn)
            return FakeConnector(conn)

        self.now = [time.time()]
        self.secret_store = feishu_settings.FileSecretStore(self.data)
        self.board.set_feishu_runtime_options(
            connector_factory=make_connector,
            secret_store=self.secret_store,
            clock=lambda: self.now[0],
            sleep=lambda s: None,
            scan_interval=0.05,
            handler_deadline=2.0,
            reconnect_base=0.05,
            pong_grace=2.0,
            poll=0.02,
        )

        self.server_thread = threading.Thread(
            target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True
        )
        self.server_thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)
        self.cookie = self._bootstrap_cookie()

    def _next_sent_ok(self, record):
        self._msg_seq += 1
        mid = 'om_%d' % self._msg_seq
        self.platform.route('PATCH', _patch_path(mid), (200, {'code': 0, 'msg': 'ok'}))
        return sent_ok(mid)

    def _bootstrap_cookie(self):
        ticket = self.board.auth.issue_bootstrap_ticket()
        st, hdrs, _ = self.raw_call('GET', '/auth/bootstrap?ticket=' + ticket)
        self.assertEqual(st, 302)
        cookie = hdrs.get('set-cookie', '').split(';', 1)[0]
        self.assertTrue(cookie)
        return cookie

    def raw_call(self, method, path, body=None, headers=None, timeout=10):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)
        req_headers = {'Host': '127.0.0.1:%d' % self.port}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8') if isinstance(body, (dict, list)) else body
            req_headers['Content-Type'] = 'application/json'
            req_headers['Content-Length'] = str(len(payload))
        if headers:
            req_headers.update(headers)
        try:
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, raw
        finally:
            conn.close()

    def api(self, method, path, body=None, *, remote=False, origin=True):
        headers = {}
        if remote:
            headers['X-Tatai-Principal'] = 'remote-device'
            headers['X-Tatai-Device-Id'] = REMOTE_DEVICE_ID
            headers['X-Tatai-Connector-Token'] = self.board.connector_token
        else:
            headers['Cookie'] = self.cookie
            if origin and method in ('POST', 'PUT'):
                headers['Origin'] = self.origin
        st, hdrs, raw = self.raw_call(method, path, body=body, headers=headers)
        parsed = json.loads(raw.decode('utf-8')) if raw else None
        return st, parsed, raw

    def enable_feishu(self, *, recipient=None, allowed_operators=None, categories=None, endpoints=None, projects=None):
        payload = {
            'enabled': True,
            'domain': 'feishu',
            'open_base': self.platform.base,
            'accounts_base': self.platform.base,
            'app_id': APP_ID,
            'app_secret': APP_SECRET,
            'recipient': recipient if recipient is not None else {'type': 'open_id', 'id': 'ou_owner01'},
            'allowed_operators': allowed_operators if allowed_operators is not None else [],
        }
        if categories is not None:
            payload['categories'] = categories
        if endpoints is not None:
            payload['endpoints'] = endpoints
        if projects is not None:
            payload['projects'] = projects
        st, data, raw = self.api('PUT', '/api/feishu/settings', payload)
        self.assertEqual(st, 200, data)
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw)
        wait_until(lambda: self.board.feishu_status()['connection_state'] == 'connected')
        return self.conns[-1]

    def add_session(self, native_id, *, provider='claude', endpoint='claude_cli', status='completed',
                    title='示例任务', project='alpha-app', cwd=None, created_at=None, last_activity_at=None,
                    last_error=None):
        now = self.now[0] if created_at is None else created_at
        act = now if last_activity_at is None else last_activity_at
        sid = session_hosts.register(provider, native_id, cwd or str(self.workspace)) if provider != 'codex' else native_id
        task = {
            'session_id': sid,
            'provider': provider,
            'native_session_id': native_id,
            'title': title,
            'cwd': cwd or str(self.workspace),
            'project_name': project,
            'status': status,
            'observed_by_board': True,
            'created_at': now,
            'updated_at': act,
            'last_activity_at': act,
            'origin': 'cli' if endpoint.endswith('_cli') else 'app',
            'endpoint': endpoint,
        }
        if last_error:
            task['last_error'] = last_error
        with self.board.lock:
            self.board.sessions[sid] = task
        return task


class FeishuHttpManagementTests(_FeishuBoardFixture):
    def test_disabled_by_default_zero_network_and_summary_present(self):
        self.board.start_feishu()
        st, status, _ = self.api('GET', '/api/feishu/status')
        self.assertEqual(st, 200)
        self.assertFalse(status['enabled'])
        self.assertFalse(status['configured'])
        self.assertEqual(status['connection_state'], 'idle')
        self.assertTrue(len(status['setup_steps']) >= 5)
        self.assertEqual(self.platform.requests, [])
        self.assertEqual(self.conns, [])

        st, summary, _ = self.api('GET', '/api/summary')
        self.assertEqual(st, 200)
        self.assertEqual(summary['feishu']['enabled'], False)
        self.assertEqual(summary['feishu']['state'], 'disabled')

    def test_settings_write_only_secret_no_leak_and_remote_403(self):
        # Capture all log records from tatai.integrations.feishu to ensure zero secret leakage.
        captured_logs = []

        class ListHandler(logging.Handler):
            def emit(self, record):
                captured_logs.append(self.format(record))

        logger = logging.getLogger('tatai.integrations.feishu')
        lh = ListHandler()
        logger.addHandler(lh)
        self.addCleanup(logger.removeHandler, lh)

        # Save settings with secret.
        self.enable_feishu()

        # GET /api/feishu/settings never returns app_secret.
        st, got, raw = self.api('GET', '/api/feishu/settings')
        self.assertEqual(st, 200)
        self.assertNotIn('app_secret', got)
        self.assertTrue(got['app_secret_set'])
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw)

        # Partial PUT without app_secret or with app_secret=None preserves existing secret.
        st, data, raw = self.api('PUT', '/api/feishu/settings', {'categories': {'error': False}, 'app_secret': None})
        self.assertEqual(st, 200)
        self.assertTrue(data['settings']['app_secret_set'])
        self.assertFalse(data['settings']['categories']['error'])
        self.assertEqual(self.secret_store.get(APP_ID), APP_SECRET)
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw)

        # Authenticated remote principal CAN access /api/feishu/* over E2EE without ever exposing app_secret.
        st_r, got_r, raw_r = self.api('GET', '/api/feishu/settings', None, remote=True)
        self.assertEqual(st_r, 200)
        self.assertNotIn('app_secret', got_r)
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw_r)
        st_rs, _, raw_rs = self.api('GET', '/api/feishu/status', None, remote=True)
        self.assertEqual(st_rs, 200)
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw_rs)

        # Unauthenticated request without cookie or remote token is rejected with 401.
        st_unauth, _, _ = self.raw_call('GET', '/api/feishu/settings')
        self.assertEqual(st_unauth, 401)

        # Write without Origin fails with 403.
        st, _, _ = self.api('PUT', '/api/feishu/settings', {'enabled': False}, origin=False)
        self.assertEqual(st, 403)

        # Clear secret while disabling.
        st, data, raw = self.api('PUT', '/api/feishu/settings', {'enabled': False, 'clear_app_secret': True})
        self.assertEqual(st, 200)
        self.assertFalse(data['settings']['app_secret_set'])
        self.assertIsNone(self.secret_store.get(APP_ID))
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw)

        # Enabling without secret returns 400 and never leaks.
        st, err, raw = self.api('PUT', '/api/feishu/settings', {'enabled': True})
        self.assertEqual(st, 400)
        self.assertEqual(err.get('field'), 'app_secret')
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw)

        # Summary and status never leak secret; logs never leak secret.
        _, _, raw_status = self.api('GET', '/api/feishu/status')
        _, _, raw_summary = self.api('GET', '/api/summary')
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw_status + raw_summary)
        self.assertNotIn(APP_SECRET, '\n'.join(captured_logs))

    def test_token_verification_email_bind_card_and_reconnect(self):
        # 1. Verify temporary credentials before saving.
        st, res, raw = self.api('POST', '/api/feishu/test-token', {
            'domain': 'feishu',
            'open_base': self.platform.base,
            'accounts_base': self.platform.base,
            'app_id': APP_ID,
            'app_secret': APP_SECRET,
        })
        self.assertEqual(st, 200, res)
        self.assertTrue(res['ok'])
        self.assertGreater(res['expires_in'], 0)
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw)
        self.assertNotIn(TOKEN.encode('utf-8'), raw)

        # 2. Failed auth returns 400 and scrubs secret.
        self.platform.route('POST', TOKEN_PATH, (400, {'code': 10014, 'msg': 'bad secret ' + APP_SECRET}))
        st, err, raw = self.api('POST', '/api/feishu/test-token', {
            'open_base': self.platform.base,
            'app_id': APP_ID,
            'app_secret': APP_SECRET,
        })
        self.assertEqual(st, 400)
        self.assertFalse(err['ok'])
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw)
        self.platform.route('POST', TOKEN_PATH, token_ok())

        # 3. Enable with email recipient (step 8 email-bind flow) and send test card.
        conn = self.enable_feishu(recipient={'type': 'email', 'id': 'me@example.com'})
        st, res, _ = self.api('POST', '/api/feishu/test-card', {})
        self.assertEqual(st, 200, res)
        self.assertEqual(res['mode'], 'bind')
        req_id = res['request_id']

        sends = self.platform.calls('POST', MSG_PATH)
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]['query']['receive_id_type'], ['email'])
        sent_card = _card_from_send(sends[0])
        btn_vals = callback_values(sent_card)
        self.assertEqual(len(btn_vals), 1)
        self.assertEqual(btn_vals[0], {'tt': 1, 'k': 'q', 'id': req_id, 'c': 'confirm_me'})

        # 4. User clicks 「确认是我」 in Feishu -> captures operator open_id & updates card inline.
        code, reply = _push_click(conn, btn_vals[0], operator='ou_captured_01', message_id=res['message_id'],
                                  event_id='ev_bind1')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'success')
        self.assertEqual(callback_values(reply['card']['data']), [])

        st, status, _ = self.api('GET', '/api/feishu/status')
        self.assertEqual(st, 200)
        self.assertEqual(status['detected_open_id'], 'ou_captured_01')
        self.assertTrue(status['last_test_card']['clicked'])

        # 5. One-click adopt switches recipient to open_id and populates allowed_operators.
        st, adopted, _ = self.api('PUT', '/api/feishu/settings', {'adopt_detected_open_id': True})
        self.assertEqual(st, 200, adopted)
        self.assertEqual(adopted['settings']['recipient'], {'type': 'open_id', 'id': 'ou_captured_01'})
        self.assertIn('ou_captured_01', adopted['settings']['allowed_operators'])

        # 6. Manual reconnect opens a fresh connection.
        before_conns = len(self.conns)
        st, recon, _ = self.api('POST', '/api/feishu/reconnect', {})
        self.assertEqual(st, 200, recon)
        wait_until(lambda: len(self.conns) > before_conns)
        wait_until(lambda: self.board.feishu_status()['connection_state'] == 'connected')

    def test_legacy_bridge_yields_when_direct_enabled(self):
        stopped = []
        self.board.register_legacy_feishu_stopper(lambda: stopped.append(True))
        self.assertFalse(self.board.feishu_direct_enabled())
        self.enable_feishu()
        self.assertTrue(self.board.feishu_direct_enabled())
        self.assertEqual(stopped, [True])

    def test_wizard_step4_longconn_connects_before_recipient_configured(self):
        st, data, _ = self.api('PUT', '/api/feishu/settings', {
            'enabled': True,
            'domain': 'feishu',
            'open_base': self.platform.base,
            'accounts_base': self.platform.base,
            'app_id': APP_ID,
            'app_secret': APP_SECRET,
            'recipient': None,
        })
        self.assertEqual(st, 200, data)
        wait_until(lambda: self.board.feishu_status()['connection_state'] == 'connected')
        st, status, _ = self.api('GET', '/api/feishu/status')
        self.assertEqual(st, 200)
        self.assertTrue(status['credentials_set'])
        self.assertFalse(status['recipient_set'])
        self.assertFalse(status['configured'])
        self.assertEqual(status['connection_state'], 'connected')
        conns_before = len(self.conns)

        # Adding recipient later keeps the existing long connection alive and marks configured=True.
        st, data2, _ = self.api('PUT', '/api/feishu/settings', {
            'recipient': {'type': 'open_id', 'id': 'ou_owner01'},
        })
        self.assertEqual(st, 200, data2)
        self.assertTrue(data2['status']['configured'])
        self.assertTrue(data2['status']['available'])
        self.assertEqual(len(self.conns), conns_before)

    def test_missing_websockets_degrades_gracefully_outbound_still_works(self):
        # Clear custom connector so websockets_available() controls longconn availability.
        self.board.set_feishu_runtime_options(connector_factory=None, connector=None, longconn_factory=None)
        blocked = {'websockets': None, 'websockets.sync': None, 'websockets.sync.client': None}
        with patch.dict(sys.modules, blocked):
            st, data, _ = self.api('PUT', '/api/feishu/settings', {
                'enabled': True,
                'open_base': self.platform.base,
                'accounts_base': self.platform.base,
                'app_id': APP_ID,
                'app_secret': APP_SECRET,
                'recipient': {'type': 'open_id', 'id': 'ou_owner01'},
            })
            self.assertEqual(st, 200, data)
            self.assertFalse(data['status']['websockets_available'])
            self.assertFalse(data['status']['actions'])
            self.assertTrue(data['status']['available'])
            self.assertIn('websockets', data['status']['reason'])
            # Outbound test-card still succeeds without websockets!
            st, res, _ = self.api('POST', '/api/feishu/test-card', {})
            self.assertEqual(st, 200, res)
            self.assertTrue(res['ok'])
            # Reconnect explicitly reports unavailable 503.
            st, rec, _ = self.api('POST', '/api/feishu/reconnect', {})
            self.assertEqual(st, 503)
            self.assertIn('websockets', rec['error'])


class FeishuApprovalSyncTests(_FeishuBoardFixture):
    def test_approval_closed_loop_feishu_click_and_no_redundant_patch(self):
        sid = self.add_session(SID_CLAUDE, provider='claude', endpoint='claude_cli', status='running')['session_id']
        conn = self.enable_feishu()
        resolutions = []
        ticket = self.board.approvals.open(
            session_id=sid,
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title='npm test',
            summary='运行测试套件',
            detail={'command': 'npm test', 'cwd': str(self.workspace)},
            options=[apr_model.ALLOW_ONCE, apr_model.ALLOW_SESSION, apr_model.DENY, apr_model.DENY_AND_STOP],
            on_decide=resolutions.append,
        )
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 1)
        sent = self.platform.calls('POST', MSG_PATH)[0]
        msg_id = 'om_1'
        card = _card_from_send(sent)
        self.assertEqual(card['schema'], '2.0')
        vals = callback_values(card)
        allow_val = next(v for v in vals if v['c'] == 'allow_once')
        self.assertEqual(allow_val['id'], ticket['id'])

        # Click allow_once from authorized owner in Feishu.
        code, reply = _push_click(conn, allow_val, operator='ou_owner01', message_id=msg_id, event_id='ev_apr_ok')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'success')
        self.assertEqual(reply['card']['data']['header']['template'], 'green')
        self.assertEqual(callback_values(reply['card']['data']), [])

        # Store decided + host callback invoked with via='feishu'.
        decided = self.board.approvals.get(ticket['id'])
        self.assertEqual(decided['state'], apr_model.APPROVED)
        self.assertEqual(decided['decision'], apr_model.ALLOW_ONCE)
        self.assertEqual(decided['decided_by']['via'], 'feishu')
        self.assertEqual(decided['decided_by']['device_id'], 'ou_owner01')
        self.assertEqual(len(resolutions), 1)
        self.assertEqual(resolutions[0].decision, apr_model.ALLOW_ONCE)

        # Inline callback response updated the card; no redundant PATCH should be sent.
        time.sleep(0.15)
        self.assertEqual(self.platform.calls('PATCH', _patch_path(msg_id)), [])

    def test_remote_cap_deny_only_blocks_allow_but_permits_deny(self):
        sid = self.add_session(SID_CLAUDE, provider='claude', endpoint='claude_cli', status='running')['session_id']
        self.board.permissions.update(tiers={'claude_cli': 'ask'}, remote_cap='deny_only')
        conn = self.enable_feishu()
        resolutions = []
        ticket = self.board.approvals.open(
            session_id=sid,
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title='rm -rf build',
            options=[apr_model.ALLOW_ONCE, apr_model.DENY],
            on_decide=resolutions.append,
        )
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 1)

        # allow_once is forbidden under remote_cap='deny_only'.
        allow_val = feishu_cards.action_value('approval', ticket['id'], 'allow_once')
        code, reply = _push_click(conn, allow_val, operator='ou_owner01', message_id='om_1', event_id='ev_cap_1')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'error')
        self.assertIn('受远程权限上限限制', reply['toast']['content'])
        self.assertNotIn('card', reply)
        self.assertEqual(self.board.approvals.get(ticket['id'])['state'], apr_model.PENDING)
        self.assertEqual(resolutions, [])

        # deny still succeeds!
        deny_val = feishu_cards.action_value('approval', ticket['id'], 'deny')
        code, reply = _push_click(conn, deny_val, operator='ou_owner01', message_id='om_1', event_id='ev_cap_2')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'success')
        self.assertEqual(callback_values(reply['card']['data']), [])
        self.assertEqual(self.board.approvals.get(ticket['id'])['state'], apr_model.DENIED)
        self.assertEqual(len(resolutions), 1)
        self.assertEqual(resolutions[0].decision, apr_model.DENY)

    def test_group_chat_requires_allowed_operators_and_blocks_stranger(self):
        sid = self.add_session(SID_CLAUDE, provider='claude', endpoint='claude_cli', status='running')['session_id']
        conn = self.enable_feishu(recipient={'type': 'chat_id', 'id': 'oc_team1'}, allowed_operators=[])
        ticket = self.board.approvals.open(
            session_id=sid,
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title='git status',
            options=[apr_model.ALLOW_ONCE, apr_model.DENY],
        )
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 1)
        allow_val = feishu_cards.action_value('approval', ticket['id'], 'allow_once')

        # Group chat with empty allowed_operators rejects everyone.
        code, reply = _push_click(conn, allow_val, operator='ou_member99', chat='oc_team1', event_id='ev_grp_1')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'error')
        self.assertIn('open_id', reply['toast']['content'])
        self.assertEqual(self.board.approvals.get(ticket['id'])['state'], apr_model.PENDING)

        # Configure allowed_operators -> stranger still blocked, allowed operator succeeds.
        st, _, _ = self.api('PUT', '/api/feishu/settings', {'allowed_operators': ['ou_admin01']})
        self.assertEqual(st, 200)

        code, reply = _push_click(conn, allow_val, operator='ou_stranger', chat='oc_team1', event_id='ev_grp_2')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'error')
        self.assertEqual(self.board.approvals.get(ticket['id'])['state'], apr_model.PENDING)

        code, reply = _push_click(conn, allow_val, operator='ou_admin01', chat='oc_team1', event_id='ev_grp_3')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'success')
        self.assertEqual(self.board.approvals.get(ticket['id'])['state'], apr_model.APPROVED)

    def test_local_board_decision_and_cancel_patch_feishu_card(self):
        sid = self.add_session(SID_CLAUDE, provider='claude', endpoint='claude_cli', status='running')['session_id']
        conn = self.enable_feishu()
        t1 = self.board.approvals.open(
            session_id=sid,
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title='ls -la',
            options=[apr_model.ALLOW_ONCE, apr_model.DENY],
        )
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 1)

        # Decide locally through HTTP API -> Feishu card receives PATCH automatically.
        st, res, _ = self.api('POST', '/api/approvals/%s/decide' % t1['id'], {'decision': 'allow_once'})
        self.assertEqual(st, 200, res)
        wait_until(lambda: len(self.platform.calls('PATCH', _patch_path('om_1'))) == 1)
        patched = _card_from_patch(self.platform.calls('PATCH', _patch_path('om_1'))[0])
        self.assertEqual(patched['header']['template'], 'green')
        self.assertEqual(callback_values(patched), [])
        self.assertIn('本机看板', json.dumps(patched, ensure_ascii=False))

        # Stale Feishu click returns warning + latest card form.
        code, reply = _push_click(conn, feishu_cards.action_value('approval', t1['id'], 'deny'),
                                  operator='ou_owner01', message_id='om_1', event_id='ev_stale')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'warning')
        self.assertEqual(callback_values(reply['card']['data']), [])

        # Ticket cancelled -> PATCH updates Feishu card to cancelled form.
        t2 = self.board.approvals.open(
            session_id=sid,
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title='pytest',
            options=[apr_model.ALLOW_ONCE, apr_model.DENY],
        )
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 2)
        self.board.approvals.cancel(t2['id'], '宿主进程已退出')
        wait_until(lambda: len(self.platform.calls('PATCH', _patch_path('om_2'))) == 1)
        patched2 = _card_from_patch(self.platform.calls('PATCH', _patch_path('om_2'))[0])
        self.assertEqual(patched2['header']['template'], 'grey')
        self.assertIn('已取消', json.dumps(patched2, ensure_ascii=False))

        # Ticket expired via sweep() -> PATCH updates Feishu card to expired form.
        t3 = self.board.approvals.open(
            session_id=sid,
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title='sleep 999',
            options=[apr_model.ALLOW_ONCE, apr_model.DENY],
            ttl=1.0,
        )
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 3)
        self.board.approvals.sweep(now=t3['expires_at'] + 10.0)
        wait_until(lambda: len(self.platform.calls('PATCH', _patch_path('om_3'))) == 1)
        patched3 = _card_from_patch(self.platform.calls('PATCH', _patch_path('om_3'))[0])
        self.assertEqual(patched3['header']['template'], 'grey')
        self.assertIn('已过期', json.dumps(patched3, ensure_ascii=False))

    def test_approval_respects_category_and_endpoint_filters(self):
        sid = self.add_session(SID_CLAUDE, provider='claude', endpoint='claude_cli', status='running')['session_id']
        self.enable_feishu(
            categories={'completion': True, 'approval': False, 'question': True, 'error': True},
            endpoints=['claude_cli'],
        )
        self.board.approvals.open(
            session_id=sid,
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title='echo filtered',
            options=[apr_model.ALLOW_ONCE, apr_model.DENY],
        )
        time.sleep(0.15)
        self.assertEqual(self.platform.calls('POST', MSG_PATH), [])


class FeishuQuestionAndNotificationTests(_FeishuBoardFixture):
    def test_question_card_closed_loop_feishu_and_board_sync(self):
        sid_claude = self.add_session(SID_CLAUDE, provider='claude', endpoint='claude_cli', status='running', title='部署确认')['session_id']
        sid_agy = self.add_session(SID_AGY, provider='antigravity', endpoint='antigravity_cli', status='running', title='方案选择')['session_id']
        sid_codex = self.add_session(SID_CODEX, provider='codex', endpoint='codex_app', status='running', title='Codex 提问')['session_id']
        conn = self.enable_feishu()

        # 1. Claude AskUserQuestion -> Feishu clicks option -> claude_waits resolved.
        ct = claude_waits(self.board).open(
            sid_claude, 'question', 300,
            detail={'questions': [{'question': '发布到哪个环境？',
                                   'options': [{'label': '预发'}, {'label': '生产'}]}]},
        )
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 1)
        q_card = _card_from_send(self.platform.calls('POST', MSG_PATH)[0])
        vals = callback_values(q_card)
        self.assertEqual([v['c'] for v in vals], ['0', '1'])

        # Stranger cannot answer the question card.
        code_deny, reply_deny = _push_click(conn, vals[1], operator='ou_stranger99', message_id='om_1', event_id='ev_q_deny')
        self.assertEqual(code_deny, 200)
        self.assertEqual(reply_deny['toast']['type'], 'error')
        self.assertIsNone(claude_waits(self.board).poll(ct['id'])['result'])

        code, reply = _push_click(conn, vals[1], operator='ou_owner01', message_id='om_1', event_id='ev_q_claude')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'success')
        self.assertIn('生产', json.dumps(reply['card']['data'], ensure_ascii=False))
        self.assertEqual(callback_values(reply['card']['data']), [])
        polled = claude_waits(self.board).poll(ct['id'])
        self.assertEqual(polled['result'], {'发布到哪个环境？': '生产'})

        # 2. Antigravity question answered on board HTTP API -> Feishu card receives PATCH!
        at = antigravity_waits(self.board).open(
            sid_agy, 'question', 300,
            detail={'questions': [{'question': '保留旧配置吗？', 'options': ['保留', '清理']}]},
        )
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 2)
        st, ans_res, _ = self.api('POST', '/api/sessions/%s/questions' % sid_agy, {
            'question_id': at['id'],
            'turn_id': at['id'],
            'answers': {'q0': '保留'},
        })
        self.assertEqual(st, 200, ans_res)
        wait_until(lambda: len(self.platform.calls('PATCH', _patch_path('om_2'))) == 1)
        patched_q = _card_from_patch(self.platform.calls('PATCH', _patch_path('om_2'))[0])
        self.assertEqual(callback_values(patched_q), [])
        self.assertIn('保留', json.dumps(patched_q, ensure_ascii=False))

        # 3. Codex bridge pending_questions -> Feishu clicks option -> bridge.answer_question called.
        bridge = _FakeBridgeWithQuestion({
            'kind': 'blocking',
            'id': 'req_99',
            'turn_id': 'turn_99',
            'questions': [{'id': 'env', 'question': '选择分支？', 'options': [{'label': 'main'}, {'label': 'dev'}]}],
        })
        with self.board.lock:
            self.board.followups[sid_codex] = {'status': 'running', 'bridge': bridge}
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 3)
        codex_card = _card_from_send(self.platform.calls('POST', MSG_PATH)[2])
        codex_vals = callback_values(codex_card)
        code, reply = _push_click(conn, codex_vals[0], operator='ou_owner01', message_id='om_3', event_id='ev_q_codex')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'success')
        self.assertEqual(bridge.answers, [{'question_id': 'req_99', 'answers': {'env': 'main'}}])

    def test_seed_filters_fold_and_relay_deep_link(self):
        # Enable remote relay settings so Feishu deep links use https://<relay>/?task=<sid>.
        remote_settings.save_remote_settings(
            {'enabled': True, 'relay_url': 'wss://relay.example.cn/v1/agent'},
            self.data,
        )

        # Pre-existing completed session BEFORE enabling Feishu must be seeded and NOT sent.
        self.add_session(SID_OLD, provider='claude', endpoint='claude_cli', status='completed',
                         title='历史旧任务', project='alpha-app', created_at=self.now[0] - 500,
                         last_activity_at=self.now[0] - 400)
        sid_claude = self.add_session(SID_CLAUDE, provider='claude', endpoint='claude_cli', status='running',
                                      title='核心构建', project='alpha-app')['session_id']
        sid_codex = self.add_session(SID_CODEX, provider='codex', endpoint='codex_app', status='running',
                                     title='另一个项目', project='beta-app',
                                     cwd=str(self.home / 'projects' / 'beta-app'))['session_id']

        self.enable_feishu(
            categories={'completion': True, 'approval': True, 'question': True, 'error': False},
            endpoints=['claude_cli'],
            projects=['alpha-app'],
        )
        self.board.feishu_service().scan_once()
        self.assertEqual(self.platform.calls('POST', MSG_PATH), [], 'old completed session must not be sent')

        # Non-matching endpoint/project completes -> filtered out.
        with self.board.lock:
            self.board.sessions[sid_codex]['status'] = 'completed'
            self.board.sessions[sid_codex]['last_activity_at'] = self.now[0] + 10
        self.board.feishu_service().scan_once()
        self.assertEqual(self.platform.calls('POST', MSG_PATH), [])

        # Matching session completes turn 1 -> sent with relay deep link!
        self.now[0] += 20
        with self.board.lock:
            self.board.sessions[sid_claude]['status'] = 'completed'
            self.board.sessions[sid_claude]['turn_id'] = 'turn_1'
            self.board.sessions[sid_claude]['last_activity_at'] = self.now[0]
            self.board.sessions[sid_claude]['last_turn_duration_ms'] = 42000
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 1)
        c1 = _card_from_send(self.platform.calls('POST', MSG_PATH)[0])
        self.assertEqual(c1['header']['template'], 'green')
        self.assertIn('https://relay.example.cn/?task=' + sid_claude, json.dumps(c1, ensure_ascii=False))

        # Same session completes turn 2 within 10 minutes -> new card + old card om_1 folded (superseded=True)!
        self.now[0] += 180
        with self.board.lock:
            self.board.sessions[sid_claude]['status'] = 'running'
        self.board.feishu_service().scan_once()
        with self.board.lock:
            self.board.sessions[sid_claude]['status'] = 'completed'
            self.board.sessions[sid_claude]['turn_id'] = 'turn_2'
            self.board.sessions[sid_claude]['last_activity_at'] = self.now[0]
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 2)
        wait_until(lambda: len(self.platform.calls('PATCH', _patch_path('om_1'))) == 1)
        c2 = _card_from_send(self.platform.calls('POST', MSG_PATH)[1])
        self.assertIn('10 分钟内第 2 次完成', json.dumps(c2, ensure_ascii=False))
        folded = _card_from_patch(self.platform.calls('PATCH', _patch_path('om_1'))[0])
        self.assertEqual(folded['header']['template'], 'grey')
        self.assertIn('已有新结果', json.dumps(folded, ensure_ascii=False))

        # Error turn when categories.error == False -> suppressed.
        self.now[0] += 60
        with self.board.lock:
            self.board.sessions[sid_claude]['status'] = 'completed'
            self.board.sessions[sid_claude]['turn_id'] = 'turn_3'
            self.board.sessions[sid_claude]['last_activity_at'] = self.now[0]
            self.board.sessions[sid_claude]['last_error'] = 'command failed'
        self.board.feishu_service().scan_once()
        self.assertEqual(len(self.platform.calls('POST', MSG_PATH)), 2)

        # Turn on categories.error == True -> next error turn sends red card!
        st, _, _ = self.api('PUT', '/api/feishu/settings', {'categories': {'error': True}})
        self.assertEqual(st, 200)
        self.now[0] += 60
        with self.board.lock:
            self.board.sessions[sid_claude]['status'] = 'completed'
            self.board.sessions[sid_claude]['turn_id'] = 'turn_4'
            self.board.sessions[sid_claude]['last_activity_at'] = self.now[0]
            self.board.sessions[sid_claude]['last_error'] = 'build crashed'
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 3)
        c3 = _card_from_send(self.platform.calls('POST', MSG_PATH)[2])
        self.assertEqual(c3['header']['template'], 'red')
        self.assertIn('build crashed', json.dumps(c3, ensure_ascii=False))

    def test_flapping_transcript_reads_never_resend_an_old_completion(self):
        # A full disk makes transcript reads fail on and off; each flip must not look like a new completion.
        from tatai.integrations.feishu import service as feishu_service
        sid = self.add_session(SID_CLAUDE, provider='claude', endpoint='claude_cli', status='running',
                               title='核心构建', project='alpha-app')['session_id']
        self.enable_feishu(categories={'completion': True, 'approval': True, 'question': True, 'error': False},
                           endpoints=['claude_cli'], projects=['alpha-app'])
        service = self.board.feishu_service()
        service.scan_once()
        answer = {'role': 'assistant', 'phase': 'final_answer', 'text': '完成了', 'timestamp': 't1'}
        reads = [answer]
        with patch.object(service, '_read_final_message', side_effect=lambda _sid: reads[0]):
            self.now[0] += 20
            with self.board.lock:
                self.board.sessions[sid].update(status='completed', turn_id='turn_1', last_activity_at=self.now[0])
            service.scan_once()
            wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 1)
            for value in (feishu_service._UNREADABLE, None, answer, None, feishu_service._UNREADABLE, answer):
                reads[0] = value
                self.now[0] += 30
                service.scan_once()
            time.sleep(0.2)
            self.assertEqual(len(self.platform.calls('POST', MSG_PATH)), 1, 'one completion, one card')

    def test_multi_question_selection_confirmation_and_codex_app_question_in_feishu(self):
        sid_agy = self.add_session(SID_AGY, provider='antigravity', endpoint='antigravity_cli', status='running',
                                   title='多题决策测试')['session_id']
        sid_codex = self.add_session(SID_CODEX, provider='codex', endpoint='codex_app', status='running',
                                     title='Codex 桌面提问')['session_id']
        sid_cfm = self.add_session(SID_CLAUDE, provider='claude', endpoint='claude_cli', status='completed',
                                   title='需求复述确认')['session_id']
        with self.board.lock:
            self.board.sessions[sid_agy]['model'] = 'gemini-4-neon-xhigh'
            self.board.sessions[sid_codex]['model'] = 'gpt-5.4'
            self.board.sessions[sid_cfm]['model'] = 'claude-opus-4-6'
        conn = self.enable_feishu()

        # 1. Antigravity multi-question (Q0 single + Q1 multi-select) interactive decision inside Feishu card
        at = antigravity_waits(self.board).open(
            sid_agy, 'question', 300,
            detail={'questions': [
                {'question': '选择发布通道？', 'options': ['正式通道', '灰度通道']},
                {'question': '需要同步哪些端？', 'options': ['云端', '本地 App'], 'is_multi_select': True},
            ]},
        )
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 1)
        mq_card = _card_from_send(self.platform.calls('POST', MSG_PATH)[0])
        self.assertNotIn('subtitle', mq_card['header'])
        self.assertEqual(mq_card['header']['title']['content'], 'alpha-app - 多题决策测试 - Gemini 4 Neon')
        vals = callback_values(mq_card)
        by_c = {v['c']: v for v in vals}
        self.assertIn('q0_o0', by_c)
        self.assertIn('q1_o0', by_c)
        self.assertIn('q1_o1', by_c)
        self.assertIn('submit', by_c)

        # Clicking submit before selecting all questions warns and keeps ticket unresolved
        code, reply = _push_click(conn, by_c['submit'], operator='ou_owner01', message_id='om_1', event_id='ev_mq_early')
        self.assertEqual(code, 200)
        self.assertEqual(reply['toast']['type'], 'warning')
        self.assertIsNone(antigravity_waits(self.board).poll(at['id'])['result'])

        # Select Q0 option 1, Q1 options 0 and 1 (each updates card inline with ✓)
        _, r1 = _push_click(conn, by_c['q0_o1'], operator='ou_owner01', message_id='om_1', event_id='ev_mq_1')
        self.assertIn('✓ 灰度通道', json.dumps(r1['card']['data'], ensure_ascii=False))
        _, r2 = _push_click(conn, by_c['q1_o0'], operator='ou_owner01', message_id='om_1', event_id='ev_mq_2')
        self.assertIn('✓ 云端', json.dumps(r2['card']['data'], ensure_ascii=False))
        _, r3 = _push_click(conn, by_c['q1_o1'], operator='ou_owner01', message_id='om_1', event_id='ev_mq_3')
        self.assertIn('✓ 本地 App', json.dumps(r3['card']['data'], ensure_ascii=False))

        # Submit resolves Antigravity wait with both answers and clears callback buttons
        code, r_sub = _push_click(conn, by_c['submit'], operator='ou_owner01', message_id='om_1', event_id='ev_mq_sub')
        self.assertEqual(code, 200)
        self.assertEqual(r_sub['toast']['type'], 'success')
        self.assertEqual(callback_values(r_sub['card']['data']), [])
        polled = antigravity_waits(self.board).poll(at['id'])
        self.assertEqual(polled['result'], {
            '选择发布通道？': '灰度通道',
            '需要同步哪些端？': '云端、本地 App',
        })

        # 2. Codex App IPC question (`board.questions`) delivered and answered via Feishu card
        codex_answers = []

        class _FakeCodexQuestionSvc:
            def __init__(self):
                self.pending = [{
                    'kind': 'blocking',
                    'id': 'ipc_q1',
                    'turn_id': 'turn_ipc_1',
                    'questions': [{'id': 'choice', 'question': '使用哪种模式？', 'options': [{'label': '极速'}, {'label': '稳妥'}]}],
                }]

            def get(self, sid):
                return {'connected': True, 'pending': list(self.pending) if sid == sid_codex else []}

            def answer(self, sid, payload):
                codex_answers.append((sid, payload))
                self.pending = []
                return {'ok': True, 'resolved': True}

        self.board.questions = _FakeCodexQuestionSvc()
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 2)
        cx_card = _card_from_send(self.platform.calls('POST', MSG_PATH)[1])
        self.assertEqual(cx_card['header']['title']['content'], 'alpha-app - Codex 桌面提问 - GPT-5.4')
        cx_vals = callback_values(cx_card)
        code, cx_reply = _push_click(conn, cx_vals[0], operator='ou_owner01', message_id='om_2', event_id='ev_cx_ipc')
        self.assertEqual(code, 200)
        self.assertEqual(cx_reply['toast']['type'], 'success')
        self.assertEqual(len(codex_answers), 1)
        self.assertEqual(codex_answers[0][1]['answers'], {'choice': '极速'})

        # 3. Requirement confirmation gate (`confirmation_pending=True`) -> interactive confirm/cancel card!
        confirmation_gate.begin_board_request(sid_cfm, '清理旧构建目录')
        confirmation_gate.finish_board_restatement(sid_cfm, summary='我将清理旧构建目录并保留配置。')
        with self.board.lock:
            self.board.followups[sid_cfm] = {
                'status': 'completed',
                'confirmation_stage': 'restating',
                'confirmation_pending': True,
                'client_request_id': 'req_cfm_01',
                'original_prompt': '清理旧构建目录',
            }
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 3)
        cfm_card = _card_from_send(self.platform.calls('POST', MSG_PATH)[2])
        self.assertEqual(cfm_card['header']['title']['content'], 'alpha-app - 需求复述确认 - Claude Opus 4.6')
        cfm_vals = {v['c']: v for v in callback_values(cfm_card)}
        self.assertEqual(set(cfm_vals.keys()), {'confirm', 'cancel'})

        # Click cancel in Feishu -> cancels confirmation gate & flips card inline!
        code, cfm_reply = _push_click(conn, cfm_vals['cancel'], operator='ou_owner01', message_id='om_3', event_id='ev_cfm_cancel')
        self.assertEqual(code, 200)
        self.assertEqual(cfm_reply['toast']['type'], 'success')
        self.assertEqual(callback_values(cfm_reply['card']['data']), [])
        self.assertIn('已取消本次需求', json.dumps(cfm_reply['card']['data'], ensure_ascii=False))
        with self.board.lock:
            self.assertFalse(self.board.followups[sid_cfm]['confirmation_pending'])
            self.assertEqual(self.board.followups[sid_cfm]['status'], 'canceled')


if __name__ == '__main__':
    unittest.main()
