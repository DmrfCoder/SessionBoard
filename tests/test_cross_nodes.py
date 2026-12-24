"""Unit tests for Phase 3: cross-machine mac:<id> <-> devbox:<id> read, health probe & controlled followup."""
import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit, urlencode
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import read_session
from tatai import paths
from tatai.core import board as core_board
from tatai.core import nodes as cross_nodes
from tatai.remote.peer_hub import PeerError
from tatai.web.handler import Handler

SID_MAC = 'aaaa1111-1111-4111-8111-111111111111'
SID_LOCAL = 'bbbb2222-2222-4222-8222-222222222222'


def _unused_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class _FakeRemoteNodeServer:
    """Loopback fake Tower node that checks X-Board-Token and records requests."""

    def __init__(self, token='remote-secret-token', *, slow_health_sec=0.0):
        self.token = token
        self.slow_health_sec = slow_health_sec
        self.calls = []
        outer = self

        class FakeHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, payload):
                raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.calls.append(('GET', self.path, dict(self.headers), None))
                if self.path == '/health':
                    if outer.slow_health_sec > 0:
                        time.sleep(outer.slow_health_sec)
                    self._send(200, {'service': 'session-board', 'pid': 12345})
                    return
                if self.headers.get('X-Board-Token') != outer.token:
                    self._send(401, {'error': 'unauthorized'})
                    return
                if self.path.startswith('/api/approvals/apr_'):
                    self._send(200, {'id': 'apr_' + 'a' * 32, 'session_id': SID_MAC, 'metadata': {'draft_id': 'draft'}})
                    return
                if self.path.startswith('/api/approvals'):
                    self._send(200, {'approvals': [], 'count': 0})
                    return
                if self.path.startswith(f'/api/sessions/{SID_MAC}/human-inputs'):
                    self._send(200, {'ok': True, 'events': []})
                    return
                if self.path.startswith(f'/api/sessions/{SID_MAC}/messages'):
                    self._send(200, {
                        'messages': [
                            {'role': 'user', 'text': '来自 Mac 的提问', 'timestamp': 1700000001},
                            {'role': 'assistant', 'phase': 'final_answer', 'text': 'Mac 节点已完成分析', 'timestamp': 1700000002},
                        ],
                        'session_meta': {
                            'session_id': SID_MAC,
                            'title': 'Mac 端会话',
                            'provider': 'codex',
                            'status': 'completed',
                            'cwd': '/Users/demo/work',
                            'team_mode': 'single',
                            'team_enabled': False,
                            'team_has_history': False,
                            'updated_at': 1700000002,
                        },
                        'start': 0,
                        'total': 2,
                    })
                    return
                self._send(404, {'error': 'not found'})

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0') or '0')
                body = json.loads(self.rfile.read(length).decode('utf-8')) if length else {}
                outer.calls.append(('POST', self.path, dict(self.headers), body))
                if self.headers.get('X-Board-Token') != outer.token:
                    self._send(401, {'error': 'unauthorized'})
                    return
                if self.path == '/api/approvals':
                    self._send(201, {'ok': True, 'ticket_id': 'apr_' + 'a' * 32, 'ticket': body})
                    return
                if self.path == f'/api/sessions/{SID_MAC}/followup':
                    self._send(202, {'ok': True, 'status': 'queued', 'received_keys': sorted(body.keys()), 'prompt': body.get('prompt'), 'input_origin': body.get('input_origin')})
                    return
                self._send(404, {'error': 'not found'})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), FakeHandler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.thread.join(2)
        self.server.server_close()


class CrossNodeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data = self.root / 'data'
        self.data.mkdir(mode=0o700)
        self.rollouts = self.root / 'sessions'
        self.rollouts.mkdir()
        (self.rollouts / f'{SID_LOCAL}.jsonl').write_text(json.dumps({
            'timestamp': '2026-12-20T12:00:00Z',
            'type': 'response_item',
            'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '本机会话消息'}]},
        }) + '\n', encoding='utf-8')

        self.remote_mac = _FakeRemoteNodeServer('mac-token-123')
        self.addCleanup(self.remote_mac.close)

        self.mac_token_file = self.root / 'mac-token'
        self.mac_token_file.write_text('mac-token-123\n', encoding='ascii')
        self.mac_token_file.chmod(0o600)

        self.dead_port = _unused_port()
        self.direct_cfg = self.data / 'direct-nodes.json'
        self._write_direct_nodes({
            'nodes': [
                {'alias': 'mac', 'base_url': f'http://127.0.0.1:{self.remote_mac.port}', 'token_file': str(self.mac_token_file)},
                {'alias': 'offline-mac', 'base_url': f'http://127.0.0.1:{self.dead_port}', 'token': 'dead-token'},
            ],
        })

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'SESSIONS_DIR', self.rollouts),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived-sessions.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads' / '.drafts'),
            patch.object(core_board, 'observation_boundary', return_value=1.0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.board = core_board.Board(('127.0.0.1', 0), Handler)
        self.addCleanup(self.board.server_close)
        self.port = self.board.server_port
        (self.data / 'token').write_text(self.board.token, encoding='ascii')
        (self.data / 'token').chmod(0o600)
        now = time.time()
        with self.board.lock:
            self.board.sessions[SID_LOCAL] = {
                'session_id': SID_LOCAL, 'provider': 'codex', 'title': 'DevBox 本地会话',
                'cwd': str(self.root), 'project_name': 'devbox', 'status': 'completed',
                'created_at': now - 50, 'updated_at': now - 10, 'last_activity_at': now - 10,
                'observed_by_board': True,
            }
            self.board.rollout_paths[SID_LOCAL] = self.rollouts / f'{SID_LOCAL}.jsonl'
        t = threading.Thread(target=self.board.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join, 2)
        self.addCleanup(self.board.shutdown)

    def _write_direct_nodes(self, payload, mode=0o600):
        self.direct_cfg.write_text(json.dumps(payload), encoding='utf-8')
        self.direct_cfg.chmod(mode)

    def call(self, method, path, body=None, *, token=True, extra_headers=None):
        headers = {}
        if token is True:
            headers['X-Board-Token'] = self.board.token
        elif isinstance(token, str):
            headers['X-Board-Token'] = token
        if extra_headers:
            headers.update(extra_headers)
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode('utf-8'))
            return resp.status, data
        finally:
            conn.close()

    def test_direct_nodes_json_enforces_0600_and_rejects_symlinks(self):
        loaded = cross_nodes.load_direct_nodes(self.data)
        self.assertIn('mac', loaded)

        # Looser permissions (0644) must be ignored.
        self.direct_cfg.chmod(0o644)
        self.assertEqual(cross_nodes.load_direct_nodes(self.data), {})
        self.direct_cfg.chmod(0o600)

        # Symlink target must be ignored.
        real_copy = self.root / 'direct-nodes-real.json'
        real_copy.write_text(self.direct_cfg.read_text(encoding='utf-8'), encoding='utf-8')
        real_copy.chmod(0o600)
        self.direct_cfg.unlink()
        self.direct_cfg.symlink_to(real_copy)
        self.assertEqual(cross_nodes.load_direct_nodes(self.data), {})

    def test_cross_node_business_evidence_direct_local_offline_and_auth(self):
        payload = dict(session_id=SID_MAC, title='确认', metadata=dict(draft_id='d', action_code='publish', revision=1,
                                                                   payload_sha256='a' * 64))
        cases = [('POST', '/api/nodes/mac/approvals', payload, 201),
                 ('GET', '/api/nodes/mac/approvals', None, 200),
                 ('GET', '/api/nodes/mac/approvals/apr_' + 'a' * 32, None, 200),
                 ('GET', f'/api/nodes/mac/sessions/{SID_MAC}/human-inputs', None, 200)]
        for method, path, body, expected in cases:
            self.assertEqual(self.call(method, path, body, token=False)[0], 401)
            status, data = self.call(method, path, body)
            self.assertEqual(status, expected, data)
            self.assertEqual(data['node'], 'mac')
            status, data = self.call(method, path.replace('/mac/', '/offline-mac/'), body)
            self.assertEqual(status, 503)
            self.assertEqual(data['error_code'], 'peer_offline')
        status, _ = self.call('GET', '/api/nodes/local/approvals')
        self.assertEqual(status, 200)
        status, _ = self.call('GET', f'/api/nodes/local/sessions/{SID_LOCAL}/human-inputs')
        self.assertEqual(status, 200)
        self.addCleanup(self.board.human_inputs.close)
        payload['session_id'] = SID_LOCAL
        self.assertEqual(self.call('POST', '/api/nodes/local/approvals', payload)[0], 201)

    def test_evidence_peer_relay_and_principal_boundaries(self):
        from tatai.web.auth import Principal
        payload = dict(session_id=SID_MAC, title='确认', metadata=dict(draft_id='d', action_code='publish', revision=1,
                                                                   payload_sha256='a' * 64))
        hub = MagicMock()
        hub.list_peers.return_value = [{'id': 'agent_xyz_43', 'alias': 'devbox', 'slug': 'devbox-1', 'state': 'connected'}]
        cases = [('POST', '/api/nodes/devbox/approvals', payload, 201),
                 ('GET', '/api/nodes/devbox/approvals', None, 200),
                 ('GET', '/api/nodes/devbox/approvals/apr_' + 'a' * 32, None, 200),
                 ('GET', f'/api/nodes/devbox/sessions/{SID_MAC}/human-inputs', None, 200)]
        with patch.object(self.board, 'peer_hub', return_value=hub):
            for method, path, body, status in cases:
                hub.proxy_http.return_value = (status, [], b'{"ok":true,"events":[],"approvals":[]}')
                result, data = self.call(method, path, body)
                self.assertEqual(result, status)
                self.assertEqual(data['node'], 'devbox')
                self.assertEqual(hub.proxy_http.call_args.args[1], method)
        with patch.object(Handler, 'current_principal', return_value=Principal(kind='browser', authenticated=True, is_local=True, via='cookie')):
            self.assertEqual(self.call('POST', '/api/nodes/mac/approvals', payload)[0], 403)
        with patch.object(Handler, 'current_principal', return_value=Principal(kind='remote_device', authenticated=True, is_local=False, via='remote',
                                                                              device_id='paired')):
            for method, path, body, _ in cases:
                self.assertEqual(self.call(method, path, body)[0], 403)

    def test_business_decision_requires_human_but_host_compatibility_remains(self):
        from tatai.web.auth import Principal
        ticket = self.board.approvals.open_business(session_id=SID_LOCAL, title='确认',
                    metadata=dict(draft_id='d', action_code='publish', revision=1, payload_sha256='a' * 64))
        path = '/api/approvals/' + ticket['id'] + '/decide'
        with patch.object(Handler, 'read_browser_json', return_value={'decision': 'approve'}):
            for principal, status in ((Principal(kind='legacy', authenticated=False, is_local=True, via='legacy'), 401),
                                      (Principal(kind='local_tool', authenticated=True, is_local=True, via='token'), 403),
                                      (Principal(kind='browser', authenticated=True, is_local=True, via='cookie'), 200)):
                with patch.object(Handler, 'current_principal', return_value=principal):
                    self.assertEqual(self.call('POST', path, {'decision': 'approve'})[0], status)

    def test_peer_proxy_automation_and_business_domains(self):
        from io import BytesIO
        from types import SimpleNamespace
        from tatai.web.handlers.peers import PeerHandlers
        for kind, authenticated in (('local_tool', True), ('legacy', False), ('browser', True)):
            handler = PeerHandlers()
            principal = SimpleNamespace(kind=kind, authenticated=authenticated, is_local=True)
            handler.current_principal = MagicMock(return_value=principal)
            handler.valid_write_origin = MagicMock(return_value=True)
            handler.send_json = MagicMock()
            handler.send_bytes = MagicMock()
            hub = MagicMock()
            hub.has_peer.return_value = True
            hub.proxy_http.return_value = (200, [], b'{}')
            handler.server = SimpleNamespace(peer_hub=lambda: hub)
            handler.path = '/api/peers/test/api/threads'
            raw = b'{"prompt":"confirm","input_origin":"human"}'
            handler.headers = {'Content-Length': str(len(raw)), 'Content-Type': 'application/json'}
            handler.rfile = BytesIO(raw)
            handler.handle_peer_proxy('POST', 'test', '/api/threads')
            self.assertEqual(json.loads(hub.proxy_http.call_args.kwargs['body'])['input_origin'],
                             'human' if kind == 'browser' and authenticated else 'bridge_api')
            for inner, allowed in (('/api/approvals', kind == 'local_tool' and authenticated),
                                   ('/api/approvals/apr_' + 'a' * 32 + '/decide', kind == 'browser' and authenticated)):
                hub.proxy_http.reset_mock()
                handler.rfile = BytesIO(raw)
                handler.handle_peer_proxy('POST', 'test', inner)
                self.assertEqual(hub.proxy_http.called, allowed)
                if not allowed:
                    self.assertEqual(handler.send_json.call_args.args[0], 403)
        from tatai.core.human_inputs import _automatic, TRUSTED_HUMAN_SOURCES
        for origin in (*TRUSTED_HUMAN_SOURCES, 'human'):
            result = _automatic(origin)
            self.assertEqual(result.source, 'untrusted_origin')
            self.assertFalse(result.provenance_verified)

    def test_node_health_online_offline_timeout_and_auth(self):
        # Unauthenticated request is rejected with 401.
        st, _ = self.call('GET', '/api/nodes/mac/health', token=False)
        self.assertEqual(st, 401)

        # Online direct node returns 200 + {ok, node, online, latency_ms}.
        st, data = self.call('GET', '/api/nodes/mac/health')
        self.assertEqual(st, 200)
        self.assertTrue(data['ok'])
        self.assertEqual(data['node'], 'mac')
        self.assertTrue(data['online'])
        self.assertIsInstance(data['latency_ms'], (int, float))
        self.assertEqual(data['transport'], 'direct')

        # Local node returns online immediately.
        st, local_data = self.call('GET', '/api/nodes/local/health')
        self.assertEqual(st, 200)
        self.assertEqual((local_data['ok'], local_data['node'], local_data['online']), (True, 'local', True))

        # Offline direct node returns deterministic 503 + peer_offline.
        st, off = self.call('GET', '/api/nodes/offline-mac/health')
        self.assertEqual(st, 503)
        self.assertEqual(off['ok'], False)
        self.assertEqual(off['error_code'], 'peer_offline')
        self.assertEqual(off['node'], 'offline-mac')
        self.assertEqual(off['online'], False)
        self.assertTrue(off['reason'])

        # Unconfigured node returns deterministic 503 + peer_offline.
        st, unconf = self.call('GET', '/api/nodes/ghost-node/health')
        self.assertEqual(st, 503)
        self.assertEqual(unconf['error_code'], 'peer_offline')
        self.assertEqual(unconf['node'], 'ghost-node')

        # Slow node times out within <= 1.2s default timeout.
        slow = _FakeRemoteNodeServer('slow-tok', slow_health_sec=2.0)
        self.addCleanup(slow.close)
        self._write_direct_nodes({'nodes': [{'alias': 'slow', 'base_url': f'http://127.0.0.1:{slow.port}', 'token': 'slow-tok'}]})
        started = time.monotonic()
        st, slow_res = self.call('GET', '/api/nodes/slow/health?timeout_ms=300')
        elapsed = time.monotonic() - started
        self.assertEqual(st, 503)
        self.assertEqual(slow_res['error_code'], 'peer_offline')
        self.assertLess(elapsed, 1.5)

    def test_cross_node_messages_both_routes_and_peer_relay_fallback(self):
        # 1. Explicit /api/nodes/<node>/sessions/<id>/messages
        st, data = self.call('GET', f'/api/nodes/mac/sessions/{SID_MAC}/messages?include_meta=1')
        self.assertEqual(st, 200)
        self.assertEqual(data['node'], 'mac')
        self.assertEqual(data['namespaced_session_id'], f'mac:{SID_MAC}')
        self.assertEqual(data['session_meta']['title'], 'Mac 端会话')
        self.assertEqual(len(data['messages']), 2)

        # 2. Namespaced /api/sessions/<node>:<id>/messages
        st, ns_data = self.call('GET', f'/api/sessions/mac:{SID_MAC}/messages?include_meta=1')
        self.assertEqual(st, 200)
        self.assertEqual(ns_data['namespaced_session_id'], f'mac:{SID_MAC}')
        self.assertEqual(ns_data['messages'][1]['text'], 'Mac 节点已完成分析')

        # 3. Local alias via /api/sessions/local:<id>/messages
        st, loc = self.call('GET', f'/api/sessions/local:{SID_LOCAL}/messages?include_meta=1')
        self.assertEqual(st, 200)
        self.assertEqual(loc['session_meta']['session_id'], SID_LOCAL)

        # 4. Offline target returns 503 + peer_offline
        st, off = self.call('GET', f'/api/nodes/offline-mac/sessions/{SID_MAC}/messages?include_meta=1')
        self.assertEqual(st, 503)
        self.assertEqual(off['ok'], False)
        self.assertEqual(off['error_code'], 'peer_offline')
        self.assertEqual(off['node'], 'offline-mac')

        # 5. PeerHub E2EE relay fallback when node is not in direct-nodes.json
        fake_hub = MagicMock()
        fake_hub.list_peers.return_value = [{'id': 'agent_xyz_43', 'alias': 'devbox', 'slug': 'devbox-1', 'state': 'connected'}]
        fake_hub.proxy_http.return_value = (200, [], json.dumps({'messages': [{'role': 'assistant', 'text': 'via e2ee relay'}]}).encode('utf-8'))
        with patch.object(self.board, 'peer_hub', return_value=fake_hub):
            st, relay_msg = self.call('GET', f'/api/nodes/devbox/sessions/{SID_MAC}/messages')
            self.assertEqual(st, 200)
            self.assertEqual(relay_msg['node'], 'devbox')
            self.assertEqual(relay_msg['messages'][0]['text'], 'via e2ee relay')

            # When PeerHub reports offline, returns deterministic 503 + peer_offline.
            fake_hub.proxy_http.side_effect = PeerError('远程电脑离线', status=503, code='peer_offline')
            st, relay_off = self.call('GET', f'/api/nodes/devbox/sessions/{SID_MAC}/messages')
            self.assertEqual(st, 503)
            self.assertEqual(relay_off['error_code'], 'peer_offline')
            self.assertEqual(relay_off['node'], 'devbox')

    def test_controlled_cross_node_followup_and_security(self):
        # Unauthenticated rejected with 401.
        st, _ = self.call('POST', f'/api/nodes/mac/sessions/{SID_MAC}/followup', {'prompt': 'hi'}, token=False)
        self.assertEqual(st, 401)

        # Cross-origin request with X-Board-Token is rejected at auth/origin boundary (401/403).
        st, _ = self.call(
            'POST', f'/api/nodes/mac/sessions/{SID_MAC}/followup', {'prompt': 'hi'},
            extra_headers={'Origin': 'https://evil.example.com'},
        )
        self.assertIn(st, (401, 403))

        # Looser permissions (0644) on token_file are refused with deterministic 503 peer_offline.
        self.mac_token_file.chmod(0o644)
        try:
            st, bad_tok = self.call('POST', f'/api/nodes/mac/sessions/{SID_MAC}/followup', {'prompt': 'hi'})
            self.assertEqual(st, 503)
            self.assertEqual(bad_tok['error_code'], 'peer_offline')
        finally:
            self.mac_token_file.chmod(0o600)

        # Controlled followup strips extraneous outbound fields and forwards with X-Board-Token.
        st, res = self.call('POST', f'/api/nodes/mac/sessions/{SID_MAC}/followup', {
            'prompt': '请在 Mac 端继续核查',
            'model': 'aiden_gw/gemini-4-neon',
            'effort': 'high',
            'feishu_broadcast': True,
            'send_to_group': 'oc_bad',
        })
        self.assertEqual(st, 202)
        self.assertTrue(res['ok'])
        self.assertEqual(res['node'], 'mac')
        self.assertEqual(res['namespaced_session_id'], f'mac:{SID_MAC}')
        self.assertEqual(res['received_keys'], ['effort', 'input_origin', 'model', 'prompt'])
        self.assertEqual(res['input_origin'], 'bridge_api')
        self.assertNotIn('feishu_broadcast', res['received_keys'])
        self.assertNotIn('send_to_group', res['received_keys'])

        # Offline target returns 503 + peer_offline for fallback to DevBox local.
        st, off = self.call('POST', f'/api/nodes/offline-mac/sessions/{SID_MAC}/followup', {'prompt': '重试'})
        self.assertEqual(st, 503)
        self.assertEqual(off['ok'], False)
        self.assertEqual(off['error_code'], 'peer_offline')
        self.assertEqual(off['node'], 'offline-mac')

        # Empty prompt rejected with 400.
        st, _ = self.call('POST', f'/api/nodes/mac/sessions/{SID_MAC}/followup', {'prompt': '   '})
        self.assertEqual(st, 400)

    def test_business_routes_direct_peer_and_followup_provenance(self):
        from tatai import storage
        from test_permission_tiers import DEVICE_ID
        self._write_direct_nodes({'nodes': [{'alias': 'selfnode', 'base_url': f'http://127.0.0.1:{self.port}', 'token': self.board.token}]})
        payload = {'session_id': SID_LOCAL, 'title': '确认发送', 'metadata': {'fingerprint': 'fp', 'version': 3}, 'options': [{'id': 'confirm', 'label': '确认'}, {'id': 'cancel', 'label': '取消'}]}
        st, result = self.call('POST', '/api/nodes/selfnode/approvals', payload)
        self.assertEqual(st, 201, result)
        tid = result['ticket_id']
        self.assertEqual(result['node'], 'selfnode')
        st, ticket = self.call('GET', f'/api/nodes/selfnode/approvals/{tid}')
        self.assertEqual(st, 200, ticket)
        self.assertEqual(ticket['metadata'], payload['metadata'])
        st, decided = self.call('POST', f'/api/nodes/selfnode/approvals/{tid}/decide', {'decision': 'confirm'})
        self.assertEqual(st, 403, decided)
        from tatai.web.auth import Principal
        with patch.object(Handler, 'current_principal', return_value=Principal('browser', True, 'local')):
            st, decided = self.call('POST', f'/api/approvals/{tid}/decide', {'decision': 'confirm'},
                                    extra_headers={'Origin': f'http://127.0.0.1:{self.port}'})
        self.assertEqual(st, 200, decided)
        self.assertEqual(decided['ticket']['state'], 'decided')
        self.assertTrue(decided['ticket']['decided_by']['principal'])
        first = storage.record_human_input_event(self.data, session_id=SID_LOCAL, request_id='seed1', source='board', text='first')
        second = storage.record_human_input_event(self.data, session_id=SID_LOCAL, request_id='seed2', source='board', text='second')
        st, events = self.call('GET', f"/api/nodes/selfnode/sessions/{SID_LOCAL}/human-inputs?after_event_id={first['event_id']}")
        self.assertEqual(st, 200, events)
        self.assertEqual(events['events'], [second])
        self.assertEqual(events['namespaced_session_id'], f'selfnode:{SID_LOCAL}')
        st, events = self.call('GET', f'/api/nodes/selfnode/sessions/{SID_LOCAL}/human-inputs?after_event_id=')
        self.assertEqual(st, 200, events)
        self.assertEqual(events['events'], [first, second])
        # A real target HTTP handler verifies the forwarded principal, without executing any host CLI.
        def accept(handler, sid):
            body = handler.read_browser_json(256 * 1024)
            provenance = handler._resolve_followup_provenance(body)
            handler._record_verified_human_input(sid, body['client_request_id'], body['prompt'], provenance)
            handler.send_json(202, {'ok': True, 'provenance': provenance, 'received': body})
        hub = MagicMock()
        peer_id = 'p' * 43
        hub.list_peers.return_value = [{'id': peer_id, 'alias': 'peer-target'}]
        hub.has_peer.return_value = True
        def forward(agent, method, target, *, headers=None, body=None, **kwargs):
            forwarded_headers = dict(headers or [])
            forwarded_headers.update({'X-Tatai-Principal': 'remote-device', 'X-Tatai-Device-Id': DEVICE_ID,
                                      'X-Tatai-Connector-Token': self.board.connector_token})
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
            try:
                conn.request(method, target, body=body, headers=forwarded_headers)
                response = conn.getresponse()
                return response.status, response.getheaders(), response.read()
            finally:
                conn.close()
        hub.proxy_http.side_effect = forward
        with patch.object(Handler, 'handle_followup', accept), patch.object(self.board, 'peer_hub', return_value=hub):
            for alias in ('selfnode', 'peer-target'):
                for origin in ('board', 'bridge_api'):
                    st, accepted = self.call('POST', f'/api/nodes/{alias}/sessions/{SID_LOCAL}/followup',
                        {'prompt': 'injected', 'client_request_id': alias + origin, 'input_origin': origin})
                    self.assertEqual(st, 202, accepted)
                    self.assertFalse(accepted['provenance']['provenance_verified'])
                    self.assertEqual(accepted['received']['input_origin'], 'bridge_api')
            # Peer proxy must not promote a token caller's forged human fields.
            peer_path = f'/api/peers/{peer_id}/api/sessions/{SID_LOCAL}'
            st, accepted = self.call('POST', peer_path + '/followup', {'prompt': 'script', 'client_request_id': 'script',
                'input_origin': 'board', 'source': 'board', 'input_kind': 'human', 'provenance_verified': True})
            self.assertEqual(st, 202, accepted)
            self.assertFalse(accepted['provenance']['provenance_verified'])
            self.assertNotIn('source', accepted['received'])
            cookie = self.board.auth.session_cookie_header().split(';')[0]
            browser_headers = {'Cookie': cookie, 'Origin': f'http://127.0.0.1:{self.port}'}
            st, accepted = self.call('POST', peer_path + '/followup', {'prompt': 'human', 'client_request_id': 'browser'},
                                     token=False, extra_headers=browser_headers)
            self.assertEqual(st, 202, accepted)
            self.assertTrue(accepted['provenance']['provenance_verified'])
            st, accepted = self.call('POST', peer_path + '/followup', {'prompt': 'bridge', 'client_request_id': 'browser-bridge', 'input_origin': 'bridge_api'},
                                     token=False, extra_headers=browser_headers)
            self.assertEqual(st, 202, accepted)
            self.assertFalse(accepted['provenance']['provenance_verified'])
            st, accepted = self.call('POST', peer_path + '/followup', {'prompt': 'null origin', 'client_request_id': 'browser-null', 'input_origin': None},
                                     token=False, extra_headers=browser_headers)
            self.assertEqual(st, 202, accepted)
            self.assertIsNone(accepted['received']['input_origin'])
            self.assertFalse(accepted['provenance']['provenance_verified'])
            st, listed = self.call('GET', peer_path + f"/human-inputs?after_event_id={second['event_id']}")
            self.assertEqual(st, 200, listed)
            self.assertEqual([event['request_id'] for event in listed['events']], ['browser'])
            st, created = self.call('POST', '/api/nodes/peer-target/approvals', payload)
            self.assertEqual(st, 201, created)
            st, readback = self.call('GET', f"/api/nodes/peer-target/approvals/{created['ticket_id']}")
            self.assertEqual(st, 200, readback)
            self.assertEqual(readback['metadata'], payload['metadata'])
            st, listed = self.call('GET', f'/api/nodes/peer-target/sessions/{SID_LOCAL}/human-inputs?limit=1')
            self.assertEqual(st, 200, listed)
            self.assertEqual(len(listed['events']), 1)
            st, created = self.call('POST', f'/api/peers/{peer_id}/api/approvals', payload)
            self.assertEqual(st, 201, created)
            st, readback = self.call('GET', f"/api/peers/{peer_id}/api/approvals/{created['ticket_id']}")
            self.assertEqual(st, 200, readback)
            self.assertEqual(readback['metadata'], payload['metadata'])

    def test_read_session_cli_supports_namespaced_node_and_plugin_byte_parity(self):
        # 1. Online via local Tower daemon
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = read_session.main([
                f'mac:{SID_MAC}', '--data-dir', str(self.data), '--port', str(self.port), '--format', 'json',
            ])
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload['node'], 'mac')
        self.assertEqual(payload['namespaced_session_id'], f'mac:{SID_MAC}')
        self.assertEqual(payload['messages'][-1]['text'], 'Mac 节点已完成分析')

        # 2. Direct-node fallback when local Tower port is unreachable
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = read_session.main([
                f'mac:{SID_MAC}', '--data-dir', str(self.data), '--port', str(self.dead_port), '--format', 'json',
            ])
        self.assertEqual(code, 0, err.getvalue())
        direct_payload = json.loads(out.getvalue())
        self.assertEqual(direct_payload['source'], 'direct_node')
        self.assertEqual(direct_payload['node'], 'mac')
        self.assertEqual(direct_payload['messages'][-1]['text'], 'Mac 节点已完成分析')

        # 3. Offline remote node surfaces peer_offline cleanly
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = read_session.main([
                f'offline-mac:{SID_MAC}', '--data-dir', str(self.data), '--port', str(self.port), '--format', 'json',
            ])
        self.assertEqual(code, 1)
        self.assertIn('peer_offline', err.getvalue())

        # 4. All three plugin copies of read_session.py match scripts/read_session.py byte-for-byte
        source = (ROOT / 'scripts' / 'read_session.py').read_bytes()
        for plugin in ('session-board', 'session-board-claude', 'session-board-antigravity'):
            self.assertEqual((ROOT / 'plugins' / plugin / 'scripts' / 'read_session.py').read_bytes(), source)

    def test_window_message_query_sanitizer_preserves_protocol_and_rejects_unknown_keys(self):
        params = {'tail': ['40'], 'since': ['120'], 'rev': ['7'], 'stamp': ['stamp +/?'],
                  'pv': ['3'], 'ws': ['80'], 'max_delta': ['80'], 'tail_fallback': ['40'],
                  'before': ['80'], 'limit': ['40']}
        query = cross_nodes.sanitize_message_query(dict(params, token=['secret'], empty=[]))
        self.assertEqual(parse_qs(query), params)
        self.assertEqual(cross_nodes.sanitize_message_query({'limit': ['40', '90']}), 'limit=40')

    def test_window_message_query_reaches_direct_and_relay_nodes(self):
        for params in ({'tail': '40', 'pv': '3'},
                       {'since': '120', 'rev': '7', 'stamp': 'stamp +/?', 'pv': '3',
                        'ws': '80', 'max_delta': '80', 'tail_fallback': '40'},
                       {'before': '80', 'limit': '40', 'pv': '3'}):
            query = urlencode(dict(params, token='must-not-forward'))
            for route in (f'/api/nodes/mac/sessions/{SID_MAC}/messages',
                          f'/api/sessions/mac:{SID_MAC}/messages'):
                status, _ = self.call('GET', route + '?' + query)
                self.assertEqual(status, 200)
                self.assertEqual(parse_qs(urlsplit(self.remote_mac.calls[-1][1]).query),
                                 {key: [value] for key, value in params.items()})
            hub = MagicMock()
            hub.list_peers.return_value = [{'id': 'agent_xyz_43', 'alias': 'devbox', 'state': 'connected'}]
            hub.proxy_http.return_value = (200, [], b'{"messages": []}')
            with patch.object(self.board, 'peer_hub', return_value=hub):
                status, _ = self.call('GET', f'/api/nodes/devbox/sessions/{SID_MAC}/messages?' + query)
                self.assertEqual(status, 200)
                self.assertEqual(parse_qs(urlsplit(hub.proxy_http.call_args.args[2]).query),
                                 {key: [value] for key, value in params.items()})

    def test_remote_messages_route_query_whitelist_aligned_with_allowed_keys(self):
        from tatai.remote import routes as remote_routes

        path = f'/api/sessions/{SID_MAC}/messages'
        route = remote_routes.find_route('GET', path)
        self.assertIsNotNone(route)
        self.assertEqual(frozenset(route.params.keys()), cross_nodes.ALLOWED_MESSAGE_QUERY_KEYS)

        for flag in ('include_meta', 'final_only', 'resolve_alias'):
            for valid in ('0', '1', 'true', 'false'):
                dec = remote_routes.check_request('GET', f'{path}?{flag}={valid}', [], 0, {})
                self.assertTrue(dec.allowed, (flag, valid, dec))
            for invalid in ('2', 'yes', 'TRUE', 'False', ''):
                dec = remote_routes.check_request('GET', f'{path}?{flag}={invalid}', [], 0, {})
                self.assertFalse(dec.allowed, (flag, invalid))
                self.assertEqual(dec.status, 400, (flag, invalid))
            dup = remote_routes.check_request('GET', f'{path}?{flag}=1&{flag}=0', [], 0, {})
            self.assertFalse(dup.allowed)
            self.assertEqual(dup.status, 400)

        for valid_tail in ('0', '1', '42'):
            dec = remote_routes.check_request('GET', f'{path}?tail={valid_tail}', [], 0, {})
            self.assertTrue(dec.allowed, (valid_tail, dec))
        for invalid_tail in ('-1', '1.5', 'abc', ''):
            dec = remote_routes.check_request('GET', f'{path}?tail={invalid_tail}', [], 0, {})
            self.assertFalse(dec.allowed, invalid_tail)
            self.assertEqual(dec.status, 400, invalid_tail)
        dup_tail = remote_routes.check_request('GET', f'{path}?tail=5&tail=10', [], 0, {})
        self.assertFalse(dup_tail.allowed)
        self.assertEqual(dup_tail.status, 400)

        combined = remote_routes.check_request(
            'GET',
            f'{path}?since=0&rev=9&stamp=123%3Acompleted&pv=2&include_meta=1&final_only=false&resolve_alias=true&tail=20',
            [],
            0,
            {},
        )
        self.assertTrue(combined.allowed, combined)

        unknown = remote_routes.check_request('GET', f'{path}?unknown_key=1', [], 0, {})
        self.assertFalse(unknown.allowed)
        self.assertEqual(unknown.status, 400)


if __name__ == '__main__':
    unittest.main()
