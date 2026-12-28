"""Tests for Single-Session Sharing: ShareStore, E2EE share handshake, single-session hard isolation,
instant revocation, expiry kick, guest attribution, and tool safety policies (readonly / owner_approval / trusted).
"""

import http.client
import json
import os
from pathlib import Path
import stat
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

from tatai import paths
from tatai.core import board as core_board
import session_hosts
from tatai.remote import crypto_available
from tatai.remote import routes as remote_routes
from tatai.remote.constants import ErrorCode
from tatai.remote.link import websockets_available
from tatai.remote.share_store import ShareScope, ShareStore, share_id_for_secret
from tatai.web import auth as web_auth
from tatai.web import handler as web_handler
from tatai.web.handlers import followups as web_followups

SID_1 = '11111111-2222-4333-8444-555555555555'
SID_2 = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'

DEPS = crypto_available() and websockets_available()
requires_deps = unittest.skipUnless(DEPS, 'cryptography 或 websockets 未安装：跳过分享端到端测试')

if DEPS:
    from websockets.sync.client import connect as sync_connect

    from tatai.remote import envelope
    from tatai.remote.agent import AgentConnector, ConnectionEnded, MemoryDeviceRegistry, ShareSessionOpened
    from tatai.remote.constants import EnvelopeType, InnerType
    from tatai.remote.keys import Identity, SystemRandomness
    from tatai.remote.messages import parse_alert, peek_type
    from tatai.remote.session import DataReceived, ResponseReceived, SecureSession, SessionClosed
    from tatai.remote.share_auth import AgentShareAuth, GuestShareAuth, SharePasscodeRequired, parse_share_link
    from tatai.remote.wire import b64url_encode
    from tests.test_relay_connector import FakeRelay, fast_policy, wait_for


class ShareStoreUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1_760_000_000.0
        self.store = ShareStore(self.tmp.name, clock=lambda: self.now).load()

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_persist_reload_and_passcode_lockout(self):
        rec = self.store.create(
            SID_1,
            mode='chat',
            tool_policy='owner_approval',
            expires_in='24h',
            passcode='secret42',
            label='给产品同学',
        )
        self.assertEqual(rec.session_id, SID_1)
        self.assertEqual(rec.mode, 'chat')
        self.assertEqual(rec.tool_policy, 'owner_approval')
        self.assertTrue(rec.has_passcode)
        self.assertEqual(share_id_for_secret(rec.secret), rec.share_id)

        # File must be 0600 and must NEVER contain plaintext passcode.
        st = os.stat(self.store.path)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        raw_text = Path(self.store.path).read_text(encoding='utf-8')
        self.assertNotIn('secret42', raw_text)

        # Reloading restores record identically.
        reloaded = ShareStore(self.tmp.name, clock=lambda: self.now).load()
        got = reloaded.get_active_by_id_str(rec.share_id_str)
        self.assertIsNotNone(got)
        self.assertEqual(got.session_id, SID_1)
        self.assertEqual(got.tool_policy, 'owner_approval')

        # 5 wrong passcodes trigger 60s lockout.
        for i in range(4):
            ok, locked = reloaded.verify_passcode(rec.share_id, 'wrong')
            self.assertFalse(ok)
            self.assertFalse(locked, f'attempt {i + 1}')
        ok, locked = reloaded.verify_passcode(rec.share_id, 'wrong')
        self.assertFalse(ok)
        self.assertTrue(locked)
        _, err_code = reloaded.get_active(rec.share_id)
        self.assertEqual(err_code, ErrorCode.PIN_LOCKED)

        # After cooldown, correct passcode succeeds.
        self.now += 61.0
        ok, locked = reloaded.verify_passcode(rec.share_id, 'secret42')
        self.assertTrue(ok)
        self.assertFalse(locked)

        # Expiry works cleanly.
        self.now += 24 * 3600 + 1
        _, err_code = reloaded.get_active(rec.share_id)
        self.assertEqual(err_code, ErrorCode.SHARE_EXPIRED)

    def test_view_mode_forces_readonly_policy_and_revoke(self):
        rec = self.store.create(SID_1, mode='view', tool_policy='trusted', expires_in='never')
        self.assertEqual(rec.tool_policy, 'readonly')
        self.assertTrue(self.store.revoke(rec.share_id))
        self.assertFalse(self.store.revoke(rec.share_id))
        _, err_code = self.store.get_active(rec.share_id)
        self.assertEqual(err_code, ErrorCode.SHARE_INVALID)


class ShareRouteIsolationTest(unittest.TestCase):
    def test_video_uploads_and_reads_keep_single_session_isolation(self):
        prefix = f'/api/sessions/{SID_1}/uploads'
        name = 'A' * 24
        for mode in ('view', 'chat'):
            scope = ShareScope(b'\x01' * 16, SID_1, mode, 'readonly', '访客')
            for ext in ('mp4', 'mov', 'webm', 'm4v', 'poster.jpg'):
                path = f'{prefix}/{name}.{ext}'
                self.assertTrue(remote_routes.check_share_request('GET', path, [], 0, scope).allowed)
                self.assertTrue(web_auth.share_path_allowed('GET', path, SID_1, mode))
                other = path.replace(SID_1, SID_2)
                self.assertEqual(remote_routes.check_share_request('GET', other, [], 0, scope).status, 403)
                self.assertFalse(web_auth.share_path_allowed('GET', other, SID_1, mode))
            for ext in ('meta.json', 'frames.jpg', 'svg', 'posterXjpg'):
                path = f'{prefix}/{name}.{ext}'
                self.assertEqual(remote_routes.check_share_request('GET', path, [], 0, scope).status, 403)
                self.assertFalse(web_auth.share_path_allowed('GET', path, SID_1, mode))
            for types, limit in ((remote_routes.IMAGE_TYPES, 8 * 1024 * 1024),
                                 (remote_routes.VIDEO_TYPES, 64 * 1024 * 1024)):
                for kind in types:
                    headers = [('content-type', kind)]
                    self.assertEqual(remote_routes.check_share_request(
                        'POST', prefix, headers, limit, scope).allowed, mode == 'chat')
                    self.assertEqual(remote_routes.check_share_request(
                        'POST', prefix, headers, limit + 1, scope).status, 413 if mode == 'chat' else 403)
                    self.assertEqual(remote_routes.check_share_request(
                        'POST', prefix.replace(SID_1, SID_2), headers, 1, scope).status, 403)
            self.assertEqual(remote_routes.check_share_request(
                'POST', prefix, [('content-type', 'video/avi')], 1, scope).status,
                415 if mode == 'chat' else 403)

    def test_check_share_request_hard_isolates_single_session(self):
        scope_view = ShareScope(b'\x01' * 16, SID_1, 'view', 'readonly', '小明')
        scope_chat = ShareScope(b'\x02' * 16, SID_1, 'chat', 'readonly', '小红')
        for scope in (scope_view, scope_chat):
            path = f'/api/sessions/{SID_1}/archive-binding'
            self.assertEqual(remote_routes.check_share_request('GET', path, [], 0, scope).status, 403)

        # Allowed read routes on SID_1.
        for path in (
            '/api/share/session',
            '/api/events',
            '/api/host-icons/antigravity.png',
            f'/api/sessions/{SID_1}/messages',
            f'/api/sessions/{SID_1}/messages?since=5',
            f'/api/sessions/{SID_1}/messages?tail=40&pv=3',
            f'/api/sessions/{SID_1}/messages?before=80&limit=40&pv=3',
            f'/api/sessions/{SID_1}/messages?since=100&ws=60&max_delta=80&tail_fallback=40&pv=3',
            f'/api/sessions/{SID_1}/messages?since=5&rev=12&stamp=12345%3Arunning%3Ao1%3A1796105619.123456%3Aabcdef',
            f'/api/sessions/{SID_1}/messages?since=5&rev=12&stamp=12345%3Arunning%3Ao1%3A1796105619.123456%3Aabcdef&pv=2',
            f'/api/sessions/{SID_1}/followup',
            f'/api/sessions/{SID_1}/questions',
            f'/api/sessions/{SID_1}/images/0/0',
            f'/api/sessions/{SID_1}/uploads/' + 'A' * 24 + '.png',
        ):
            self.assertTrue(remote_routes.check_share_request('GET', path, [], 0, scope_view).allowed, path)

        for mode in ('view', 'chat'):
            scope = scope_view if mode == 'view' else scope_chat
            for key in ('ws', 'max_delta', 'tail_fallback', 'before', 'limit'):
                for value in ('', '-1', 'abc', '1&' + key + '=2'):
                    path = f'/api/sessions/{SID_1}/messages?{key}={value}'
                    self.assertEqual(remote_routes.check_share_request('GET', path, [], 0, scope).status, 400)
            for key in ('max_delta', 'tail_fallback', 'limit'):
                path = f'/api/sessions/{SID_1}/messages?{key}=0'
                self.assertEqual(remote_routes.check_share_request('GET', path, [], 0, scope).status, 400)

        # Forbidden read routes (other session, session list, approvals, file preview, shares, remote, admin).
        for path in (
            '/api/sessions',
            '/api/ui-preferences',
            '/api/summary',
            '/api/models',
            '/api/projects',
            '/api/folders',
            '/api/approvals',
            '/api/shares',
            '/api/permissions',
            '/api/remote/status',
            '/api/admin/health',
            f'/api/sessions/{SID_2}/messages',
            f'/api/sessions/{SID_2}/followup',
            f'/api/sessions/{SID_1}/file?path=README.md',
            f'/api/sessions/{SID_1}/file-raw?path=README.md',
            f'/api/sessions/{SID_1}/confirmation',
        ):
            self.assertEqual(remote_routes.check_share_request('GET', path, [], 0, scope_chat).status, 403, path)

        # Write routes denied in view mode, allowed only for followup/uploads/questions in chat mode.
        json_hdr = [('content-type', 'application/json')]
        img_hdr = [('content-type', 'image/png')]
        self.assertEqual(
            remote_routes.check_share_request('POST', f'/api/sessions/{SID_1}/followup', json_hdr, 20, scope_view).status,
            403,
        )
        self.assertTrue(
            remote_routes.check_share_request('POST', f'/api/sessions/{SID_1}/followup', json_hdr, 20, scope_chat).allowed
        )
        self.assertTrue(
            remote_routes.check_share_request('POST', f'/api/sessions/{SID_1}/uploads', img_hdr, 64, scope_chat).allowed
        )
        self.assertTrue(
            remote_routes.check_share_request('POST', f'/api/sessions/{SID_1}/questions', json_hdr, 20, scope_chat).allowed
        )

        # Sensitive write routes ALWAYS 403 even in chat mode.
        for path in (
            '/api/ui-preferences',
            f'/api/sessions/{SID_2}/followup',
            f'/api/sessions/{SID_1}/interrupt',
            f'/api/sessions/{SID_1}/approval',
            f'/api/sessions/{SID_1}/archive',
            f'/api/sessions/{SID_1}/pin',
            f'/api/sessions/{SID_1}/title',
            f'/api/sessions/{SID_1}/read',
            f'/api/sessions/{SID_1}/shares',
            '/api/threads',
            '/api/approvals/apr_' + '0' * 32 + '/decide',
            '/api/shares/' + 'B' * 22 + '/revoke',
        ):
            self.assertEqual(
                remote_routes.check_share_request('POST', path, json_hdr, 20, scope_chat).status,
                403,
                path,
            )


@requires_deps
class ShareAuthCryptoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1_760_000_000.0
        self.store = ShareStore(self.tmp.name, clock=lambda: self.now).load()
        self.rand = SystemRandomness()
        self.agent_id_obj = Identity.generate()

    def tearDown(self):
        self.tmp.cleanup()

    def test_handshake_with_passcode_and_prompt_before_sending_secret(self):
        rec = self.store.create(SID_1, mode='chat', tool_policy='readonly', passcode='pass-999')
        from tatai.remote.schedule import agent_id_for
        url = rec.url('https://jofun.net/tower', agent_id_for(self.agent_id_obj.public_raw))
        link = parse_share_link(url)

        # Pass 1: no passcode provided -> GuestShareAuth verifies agent, then raises SharePasscodeRequired.
        guest1 = GuestShareAuth(link, self.rand, passcode='', nickname='访客A')
        agent1 = AgentShareAuth(self.agent_id_obj, rec, self.rand)
        reply1 = agent1.receive_hello(guest1.start())
        with self.assertRaises(SharePasscodeRequired) as ctx:
            guest1.receive_reply(reply1)
        self.assertEqual(ctx.exception.code, ErrorCode.SHARE_PASSCODE_REQUIRED)
        self.assertTrue(ctx.exception.can_chat)

        # Pass 2: with passcode -> derives matching forward-secret AES-GCM traffic keys.
        guest2 = GuestShareAuth(link, self.rand, passcode='pass-999', nickname='小明')
        agent2 = AgentShareAuth(self.agent_id_obj, rec, self.rand)
        auth_msg = guest2.receive_reply(agent2.receive_hello(guest2.start()))
        agent_res = agent2.receive_auth(auth_msg)
        self.assertEqual(agent_res.passcode, 'pass-999')
        self.assertEqual(agent_res.nickname, '小明')
        self.assertEqual(agent_res.keys.a2d.key, guest2.result.keys.a2d.key)
        self.assertEqual(agent_res.keys.d2a.key, guest2.result.keys.d2a.key)

    def test_connector_revoke_and_expiry_kick_live_guest(self):
        rec = self.store.create(SID_1, mode='view', expires_in=300)
        wall = [self.now]
        connector = AgentConnector(
            self.agent_id_obj,
            MemoryDeviceRegistry(),
            'relay.test',
            '测试机',
            share_store=self.store,
            wall_clock=lambda: wall[0],
        )
        connector.link_opened()
        # Authenticate link quickly via receive().
        nonce = os.urandom(32)
        connector.receive(envelope.encode_challenge(nonce), 1.0)
        connector.data_to_send()
        connector.receive(envelope.encode_agent_ready(connector.agent_id, 8, 5, 16512, 0), 1.0)
        connector.data_to_send()

        # Open conn 1 as guest.
        connector.receive(envelope.encode_conn(EnvelopeType.CONN_OPEN, 1), 2.0)
        link = parse_share_link(rec.url('https://jofun.net/tower', connector.agent_id))
        guest = GuestShareAuth(link, self.rand, nickname='访客')
        connector.receive(envelope.encode_data(1, guest.start()), 2.0)
        outs = connector.data_to_send()
        reply = envelope.parse_envelope(outs[0]).payload
        auth = guest.receive_reply(reply)
        events = connector.receive(envelope.encode_data(1, auth), 2.0)
        self.assertTrue(any(isinstance(e, ShareSessionOpened) and e.share_scope.session_id == SID_1 for e in events))
        connector.data_to_send()

        # Advance wall clock past expiry -> tick() kicks live guest with SHARE_EXPIRED.
        wall[0] += 301.0
        events = connector.tick(3.0)
        self.assertTrue(
            any(isinstance(e, ConnectionEnded) and e.code == ErrorCode.SHARE_EXPIRED for e in events)
        )


@requires_deps
class ShareEndToEndBoardTest(unittest.TestCase):
    """Full-stack test: real Board + Handler (auth.enforce=True) + RelayService + FakeRelay + ShareGuest."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / 'data'
        self.data_dir.mkdir(mode=0o700)
        self.patchers = [
            patch.object(paths, 'DATA_DIR', self.data_dir),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data_dir / 'created-threads.json'),
            patch.object(paths, 'READ_MARKERS_FILE', self.data_dir / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data_dir / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data_dir / 'followup-requests.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data_dir / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data_dir / 'drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.data_dir),
            patch.object(session_hosts, 'DB', self.data_dir / 'session-hosts.sqlite3'),
            patch.object(core_board, 'observation_boundary', return_value=time.time() - 60),
        ]
        for p in self.patchers:
            p.start()
        self.relay = FakeRelay()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.auth.enforce = True
        now = time.time()
        self.sid1 = session_hosts.register('antigravity', SID_1, '/Users/secret/private-repo')
        self.board.sessions[self.sid1] = {
            'session_id': self.sid1,
            'provider': 'antigravity',
            'native_session_id': SID_1,
            'title': '共享测试会话',
            'cwd': '/Users/secret/private-repo',
            'project_name': 'private-repo',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
            'origin': 'app',
            'endpoint': 'antigravity_app',
        }
        self.board.sessions[SID_2] = {
            'session_id': SID_2,
            'provider': 'codex',
            'native_session_id': SID_2,
            'title': '机密私有会话-绝不可泄露',
            'cwd': '/Users/secret/other-repo',
            'project_name': 'other-repo',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
            'created_by_board': True,
        }
        self.http_thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.http_thread.start()
        self.board.configure_relay(
            {'enabled': True, 'relay_url': self.relay.url, 'agent_name': '主人电脑'},
            allow_insecure_loopback=True,
            reconnect=fast_policy(),
        )
        wait_for(lambda: self.board.remote_status().get('state') == 'online', timeout=10.0)

    def tearDown(self):
        self.board.stop_relay()
        self.board.shutdown()
        self.board.server_close()
        self.relay.stop()
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    def _local_request(self, method, path, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.board.server_port, timeout=5)
        headers = {'X-Board-Token': self.board.token}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode('utf-8'))
        conn.close()
        return resp.status, data

    def _connect_guest(self, url, *, passcode='', nickname='小明'):
        link = parse_share_link(url)
        ws = sync_connect(self.relay.client_url)
        ws.send(envelope.encode_client_open(link.agent_id))
        opened = envelope.parse_envelope(ws.recv(timeout=5))
        self.assertEqual(opened.type, EnvelopeType.CLIENT_OPENED)
        flow = GuestShareAuth(link, SystemRandomness(), passcode=passcode, nickname=nickname)
        ws.send(envelope.encode_client_data(flow.start()))
        env_reply = envelope.parse_envelope(ws.recv(timeout=5))
        self.assertEqual(env_reply.type, EnvelopeType.CLIENT_DATA)
        _, kind = peek_type(env_reply.payload)
        if kind == InnerType.ALERT:
            code = parse_alert(env_reply.payload)
            ws.close()
            return None, None, code
        auth_msg = flow.receive_reply(env_reply.payload)
        ws.send(envelope.encode_client_data(auth_msg))
        session = SecureSession('device', flow.result.keys, flow.result.version, time.monotonic())
        env_next = envelope.parse_envelope(ws.recv(timeout=5))
        if env_next.type == EnvelopeType.ERROR:
            ws.close()
            return None, None, env_next.code
        _, kind = peek_type(env_next.payload)
        if kind == InnerType.ALERT:
            code = parse_alert(env_next.payload)
            ws.close()
            return None, None, code
        session.receive(env_next.payload, time.monotonic())
        return ws, session, None

    def _guest_http(self, ws, session, method, path, body=None):
        headers = []
        raw = b''
        if body is not None:
            raw = json.dumps(body).encode('utf-8')
            headers = [('content-type', 'application/json')]
        sid = session.open_request(method, path, headers, len(raw))
        if raw:
            session.send_data(sid, raw)
        for rec in session.data_to_send():
            ws.send(envelope.encode_client_data(rec))
        status = None
        chunks = []
        while True:
            env = envelope.parse_envelope(ws.recv(timeout=5))
            self.assertEqual(env.type, EnvelopeType.CLIENT_DATA)
            events = session.receive(env.payload, time.monotonic())
            for rec in session.data_to_send():
                ws.send(envelope.encode_client_data(rec))
            for ev in events:
                if isinstance(ev, ResponseReceived) and ev.stream_id == sid:
                    status = ev.status
                    if ev.end_stream:
                        return status, b''.join(chunks)
                elif isinstance(ev, DataReceived) and ev.stream_id == sid:
                    chunks.append(ev.data)
                    if ev.end_stream:
                        return status, b''.join(chunks)
                elif isinstance(ev, SessionClosed):
                    return -ev.code, b''

    def test_full_share_isolation_and_instant_revocation(self):
        # Owner creates a view-only share with passcode for self.sid1.
        st, created = self._local_request(
            'POST',
            f'/api/sessions/{self.sid1}/shares',
            {'mode': 'view', 'expires_in': '1h', 'passcode': 'hello123', 'label': '只读评审'},
        )
        self.assertEqual(st, 201)
        share_info = created['share']
        self.assertIn('/share#v=1&a=', share_info['url'])
        self.assertEqual(share_info['tool_policy'], 'readonly')

        # Wrong passcode rejected.
        ws_bad, _, err_code = self._connect_guest(share_info['url'], passcode='wrong', nickname='路人')
        self.assertIsNone(ws_bad)
        self.assertEqual(err_code, ErrorCode.PIN_INVALID)

        # Correct passcode connects.
        ws, session, err_code = self._connect_guest(share_info['url'], passcode='hello123', nickname='小李')
        self.assertIsNone(err_code)
        try:
            # Guest can read sanitized single session (no cwd / native_session_id).
            code, raw = self._guest_http(ws, session, 'GET', '/api/share/session')
            self.assertEqual(code, 200)
            payload = json.loads(raw.decode('utf-8'))
            self.assertEqual(payload['session']['session_id'], self.sid1)
            self.assertNotIn('cwd', payload['session'])
            self.assertNotIn('native_session_id', payload['session'])
            self.assertEqual(payload['share']['guest_name'], '小李')
            self.assertEqual(payload['share']['mode'], 'view')

            code, _ = self._guest_http(ws, session, 'GET',
                                       f'/api/sessions/{self.sid1}/messages?include_meta=1&resolve_alias=1')
            self.assertEqual(code, 400)

            # Guest CANNOT read /api/sessions, other session SID_2, /api/shares, /api/approvals, or file preview.
            for forbidden in (
                '/api/sessions',
                f'/api/sessions/{SID_2}/messages',
                f'/api/sessions/{self.sid1}/file?path=README.md',
                f'/api/sessions/{self.sid1}/archive-binding',
                '/api/shares',
                '/api/approvals',
            ):
                code, _ = self._guest_http(ws, session, 'GET', forbidden)
                self.assertEqual(code, 403, forbidden)

            # View-only guest CANNOT post followup.
            code, _ = self._guest_http(ws, session, 'POST', f'/api/sessions/{self.sid1}/followup', {'prompt': 'hi'})
            self.assertEqual(code, 403)

            # Owner revokes share -> live guest gets immediate authenticated CLOSE(REVOKED)!
            st_rev, _ = self._local_request('POST', f"/api/shares/{share_info['share_id']}/revoke", {})
            self.assertEqual(st_rev, 200)
            env = envelope.parse_envelope(ws.recv(timeout=5))
            events = session.receive(env.payload, time.monotonic())
            self.assertTrue(any(isinstance(e, SessionClosed) and e.code == ErrorCode.REVOKED for e in events))
        finally:
            ws.close()

        # Reconnect after revocation fails with SHARE_INVALID.
        ws2, _, err_code2 = self._connect_guest(share_info['url'], passcode='hello123', nickname='小李')
        self.assertIsNone(ws2)
        self.assertEqual(err_code2, ErrorCode.SHARE_INVALID)

    def test_guest_chat_readonly_and_owner_approval_enforcement_on_antigravity(self):
        # Create readonly chat share.
        st, created_ro = self._local_request(
            'POST',
            f'/api/sessions/{self.sid1}/shares',
            {'mode': 'chat', 'tool_policy': 'readonly', 'expires_in': '1h'},
        )
        self.assertEqual(st, 201)
        ws, session, err = self._connect_guest(created_ro['share']['url'], nickname='王工')
        self.assertIsNone(err)
        try:
            with patch.object(web_followups, 'direct_bridge_available', return_value=True), \
                 patch.object(web_followups, 'start_direct_antigravity_send') as mock_send, \
                 patch.object(web_followups, 'read_transcript', return_value={'messages': []}):
                code, raw = self._guest_http(
                    ws,
                    session,
                    'POST',
                    f'/api/sessions/{self.sid1}/followup',
                    {'prompt': '帮我解释下这段代码'},
                )
                self.assertEqual(code, 202, raw)
                self.assertTrue(mock_send.called)
                sent_prompt = mock_send.call_args.kwargs['prompt']
                self.assertIn('[访客 · 王工] 帮我解释下这段代码', sent_prompt)
                self.assertIn('<tower-guest-policy>', sent_prompt)

            # Antigravity PreToolUse hook enforces readonly: read_file allowed, run_command denied!
            st_read, res_read = self._local_request('POST', '/internal/antigravity-hooks', {
                'hookEventName': 'PreToolUse',
                'conversationId': SID_1,
                'toolCall': {'name': 'read_file', 'args': {'Path': '/tmp/a.py'}},
            })
            self.assertEqual(st_read, 200, res_read)
            self.assertEqual(res_read['output']['decision'], 'allow')

            st_cmd, res_cmd = self._local_request('POST', '/internal/antigravity-hooks', {
                'hookEventName': 'PreToolUse',
                'conversationId': SID_1,
                'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'rm -rf /'}},
            })
            self.assertEqual(st_cmd, 200, res_cmd)
            self.assertEqual(res_cmd['output']['decision'], 'deny')
            self.assertIn('只读问答模式', res_cmd['output']['reason'])
        finally:
            ws.close()

        # Reset followup state + mark turn completed and test owner_approval policy!
        with self.board.lock:
            self.board.followups.pop(self.sid1, None)
            self.board.sessions[self.sid1]['status'] = 'completed'
        st, created_ap = self._local_request(
            'POST',
            f'/api/sessions/{self.sid1}/shares',
            {'mode': 'chat', 'tool_policy': 'owner_approval', 'expires_in': '1h'},
        )
        self.assertEqual(st, 201)
        ws2, session2, err2 = self._connect_guest(created_ap['share']['url'], nickname='赵工')
        self.assertIsNone(err2)
        try:
            with patch.object(web_followups, 'direct_bridge_available', return_value=True), \
                 patch.object(web_followups, 'start_direct_antigravity_send'), \
                 patch.object(web_followups, 'read_transcript', return_value={'messages': []}):
                code, _ = self._guest_http(
                    ws2,
                    session2,
                    'POST',
                    f'/api/sessions/{self.sid1}/followup',
                    {'prompt': '跑一下单测'},
                )
                self.assertEqual(code, 202)

            # Antigravity PreToolUse opens wait ticket + owner ApprovalStore ticket!
            st_hook, res_hook = self._local_request('POST', '/internal/antigravity-hooks', {
                'hookEventName': 'PreToolUse',
                'conversationId': SID_1,
                'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'pytest'}},
            })
            self.assertEqual(st_hook, 200, res_hook)
            self.assertIsNotNone(res_hook['wait'])
            wait_id = res_hook['wait']['ticket']
            pending_tickets = self.board.approvals.pending()
            self.assertEqual(len(pending_tickets), 1)
            tid = pending_tickets[0]['id']
            self.assertIn('[访客 · 赵工]', pending_tickets[0]['title'])

            # Guest gets 403 trying to approve it!
            g_code, _ = self._guest_http(
                ws2, session2, 'POST', f'/api/approvals/{tid}/decide', {'decision': 'allow_once'}
            )
            self.assertEqual(g_code, 403)

            # Owner approves locally -> Antigravity wait resolves to auto_approve!
            st_dec, _ = self._local_request(
                'POST', f'/api/approvals/{tid}/decide', {'decision': 'allow_once'}
            )
            self.assertEqual(st_dec, 200)
            st_wait, res_wait = self._local_request(
                'POST', '/internal/antigravity-hooks/wait', {'ticket': wait_id}
            )
            self.assertEqual(st_wait, 200)
            self.assertTrue(res_wait['done'])
            self.assertEqual(res_wait['output']['decision'], 'auto_approve')
        finally:
            ws2.close()


if __name__ == '__main__':
    unittest.main()


class ShareEventFilteringTest(unittest.TestCase):
    def test_unrelated_changes_do_not_push_and_target_or_revocation_does(self):
        from io import BytesIO
        from types import SimpleNamespace
        from unittest.mock import Mock
        from tatai.web.handlers import shares
        from tatai.core import teams
        from contextlib import ExitStack
        clock = [0.0]
        record = [SimpleNamespace(session_id=SID_1, mode='view', tool_policy='readonly',
                                  label='', expires_at=None)]
        board = SimpleNamespace(lock=threading.RLock(), events=threading.Condition(), event_seq=0,
                                booted_at=1, sessions={SID_1: {'session_id': SID_1, 'status': 'completed',
                                                              'title': 'shared'}}, followups={})
        board.share_store = lambda: SimpleNamespace(get_active_by_id_str=lambda _: record[0])
        principal = SimpleNamespace(kind='share_guest', is_local=False, share_session_id=SID_1, share_id='share')
        output = BytesIO()
        handler = SimpleNamespace(server=board, command='GET', current_principal=lambda: principal,
                                  send_response=Mock(), send_header=Mock(), end_headers=Mock(), wfile=output)
        count = [0]
        def wake(*args, **kwargs):
            count[0] += 1
            if count[0] <= 13:
                clock[0] += 1
                core_board.Board.bump_event_seq(board)
                if count[0] == 11:
                    self.assertEqual(output.getvalue().count(b'data: 1.'), 1)
                    board.sessions[SID_1]['title'] = 'changed'
                elif count[0] == 12:
                    record[0].mode = 'chat'
                elif count[0] == 13:
                    record[0] = None
            else:
                clock[0] = 20
        with ExitStack() as stack:
            stack.enter_context(patch.object(board.events, 'wait_for', side_effect=wake))
            stack.enter_context(patch.object(web_handler.time, 'monotonic', side_effect=lambda: clock[0]))
            stack.enter_context(patch.object(web_handler, 'EVENT_STREAM_SECONDS', 20))
            stack.enter_context(patch.object(shares, 'content_stamp', return_value='stamp'))
            stack.enter_context(patch.object(shares, 'board_approvals', return_value=SimpleNamespace(pending_count=lambda _: 0)))
            stack.enter_context(patch.object(shares.followup_outbox, 'session_stamp', return_value=''))
            stack.enter_context(patch.object(shares.goal_ledger, 'list_public_ledger_summaries', return_value={}))
            for name, value in (('resolve_single_model_target', None), ('get_team_session', None),
                                ('session_stamp_meta', None), ('ledger_stamp', 'team:0')):
                stack.enter_context(patch.object(teams, name, return_value=value))
            web_handler.BaseHandler.stream_events(handler)
        self.assertEqual(output.getvalue().count(b'data: 1.'), 4)
        self.assertIn(b': ping', output.getvalue())
