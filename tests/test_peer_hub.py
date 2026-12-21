"""Tests for multi-computer E2EE PeerHub and local-only /api/peers* HTTP handlers."""

import asyncio
from contextlib import closing
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from tatai import paths
from tatai.core import board as core_board
from tatai.remote import crypto_available
from tatai.remote.link import websockets_available
from tatai.remote.peer_hub import PeerError, PeerHub, PeerStore, _PeerWorker, parse_target_input
from tatai.remote.relay_server import RelayServer
from tatai.remote.service import RelayConfig, RelayService
from tatai.storage import wal_keeper
from tatai.web import auth as web_auth, handler as web_handler
from tatai.web.handlers import peers as peer_handlers

DEPS = crypto_available() and websockets_available()
requires_deps = unittest.skipUnless(DEPS, 'cryptography or websockets unavailable')

if DEPS:
    from tests.test_relay_connector import fast_policy, free_port, wait_for

SAMPLE_SID = '0f8fad5b-d9cb-469f-a165-70867728950e'


class PeerLocalAttentionTest(unittest.TestCase):
    def test_peer_event_history_evicts_oldest_without_a_removal(self):
        board = SimpleNamespace(events=threading.Condition(), peer_event_seq=0, peer_event_snapshots={})
        for i in range(65):
            core_board.Board.notify_peer_change(board, {'id': str(i), 'state': 'connected'})
        self.assertEqual(list(board.peer_event_snapshots), [str(i) for i in range(1, 65)])
        core_board.Board.notify_peer_change(board, {'id': '64', 'state': 'removed'})
        core_board.Board.notify_peer_change(board, {'id': '65', 'state': 'connected'})
        self.assertIn('1', board.peer_event_snapshots)
        self.assertNotIn('64', board.peer_event_snapshots)

    def test_every_new_remote_token_notifies_once_even_when_already_live(self):
        worker = SimpleNamespace(_lock=threading.Lock(), _mirror_token=None, _mirror_sse_live=False,
                                 _mirror_event_buffer=b'', _mirror_generation=0,
                                 _sessions_mirror={'dirty': False}, _mirror_wake=threading.Event())
        events = []

        def notify():
            with worker._lock:
                events.append((worker._mirror_token, worker._mirror_sse_live, worker._sessions_mirror['dirty']))

        worker._notify_change = notify
        worker._invalidate_mirror = lambda: _PeerWorker._invalidate_mirror(worker)
        _PeerWorker._consume_mirror_events(worker, b'data: boot.1\n\ndata: boot.1\n\nevent: ping\ndata: {}\n\n')
        _PeerWorker._consume_mirror_events(worker, b'data: boot.2\n\n')
        self.assertEqual(events, [(b'boot.1', True, True), (b'boot.2', True, True)])

    def test_active_watch_and_deploy_callback_mute_counts_but_human_attention_survives(self):
        watch = {'session_id': SAMPLE_SID, 'status': 'completed', 'app_unread': True, 'last_activity_at': 8}
        deploy = dict(watch, session_id='deploy-parent')
        handler = peer_handlers.PeerHandlers()
        handler.server = SimpleNamespace(
            sessions={SAMPLE_SID: watch, 'deploy-parent': deploy}, lock=threading.Lock(),
        )
        deployment = {'meta': {'deploy_handoff': {'integrator_session_id': 'integrator'}}}

        def projected_counts():
            view = handler._local_computer_info()
            return view['unreadCount'], view['attentionCount'], view['runningCount']

        with (
            patch.object(peer_handlers.schedule_store, 'active_watch_armed_times', return_value={SAMPLE_SID: 5}),
            patch.object(peer_handlers.worktree, 'deployment_records', return_value={'deploy-parent': deployment}),
            patch.object(peer_handlers.worktree, 'conflict_records', return_value={}),
            patch.object(peer_handlers.worktree, 'handoff_completion_suppressed', return_value=True),
            patch.object(peer_handlers.worktree, '_deploy_status', return_value='queued'),
            patch.object(peer_handlers.teams, 'all_team_summaries', return_value={}) as summaries,
        ):
            self.assertEqual(projected_counts(), (0, 0, 2))
            self.assertTrue(deploy['app_unread'])
            self.assertNotIn('handoff_report_pending', deploy)
            watch['last_error'] = '查询失败，待处理'
            self.assertEqual(projected_counts(), (1, 1, 2))
            watch.pop('last_error')
            watch['prompt_at'] = 6
            self.assertEqual(projected_counts(), (1, 1, 2))
            handler.server.read_markers = {SAMPLE_SID: 8}
            self.assertEqual(projected_counts(), (0, 0, 2))
            del handler.server.read_markers
            watch.pop('prompt_at')
            summaries.return_value = {SAMPLE_SID: {'public': {'status': 'idle', 'last_turn_outcome': 'completed'}}}
            self.assertEqual(projected_counts(), (1, 1, 2))
            summaries.return_value = {SAMPLE_SID: {'public': {'checkpoint': {'kind': 'design_confirm'}}}}
            self.assertEqual(projected_counts(), (1, 1, 2))

    def test_legacy_session_metrics_include_watches_and_background_execution(self):
        worker = SimpleNamespace(_lock=threading.Lock())
        watch = {'status': 'completed', 'async_watches': [{'status': 'active'}]}
        sessions = [
            dict(watch, unread=True, last_error='本轮报错'),
            dict(watch, board_archived=True),
            dict(watch, needs_approval=True),
            dict(watch, team={'enabled': True, 'status': 'idle', 'final_gate_state': {'status': 'fuse_warning'}}),
            {'status': 'running', 'team': {'enabled': True, 'status': 'running', 'checkpoint': {'kind': 'confirm'}}},
            {'status': 'launching'},
            {'status': 'completed', 'is_draft_creating': True},
            {'status': 'completed', 'deploy_callback': {'state': 'armed', 'batch_state': 'queued'}},
            {'status': 'completed', 'worktree_deploy_running': True, 'last_error': '部署失败'},
            {'status': 'completed', 'worktree_conflict_running': True,
             'last_error': '终验门禁熔断，待人工裁决。', 'team': {'final_gate_state': {'status': 'accepted'}}},
            {'status': 'completed', 'async_watches': [{'status': 'paused_error'}]},
        ]
        _PeerWorker._ingest_sessions_metrics(worker, json.dumps({'sessions': sessions}).encode())
        self.assertEqual(worker.metrics, {'total': 10, 'running': 5, 'unread': 1, 'pending': 3, 'attention': 4})


class _PeerMockBoard:
    """Minimal local HTTP/SSE stub pretending to be Computer B's Tower daemon."""

    def __init__(self, sessions_payload):
        self.sessions_payload = sessions_payload
        self.events = threading.Condition()
        self.event_seq = 1
        self.sessions_gets = 0
        self.not_modified = 0
        self.stopped = False
        owner = self

        class _H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send_json(self, status, data, etag=None):
                raw = json.dumps(data).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(raw)))
                if etag is not None:
                    self.send_header('ETag', etag)
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == '/api/sessions':
                    with owner.events:
                        owner.sessions_gets += 1
                        data = {'sessions': owner.sessions_payload}
                        tag = '"' + hashlib.sha256(json.dumps(data).encode()).hexdigest()[:24] + '"'
                        if self.headers.get('If-None-Match') == tag:
                            owner.not_modified += 1
                            self.send_response(304)
                            self.send_header('ETag', tag)
                            self.end_headers()
                            return
                    return self._send_json(200, data, tag)
                if self.path == '/api/events':
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    try:
                        seen = None
                        while True:
                            with owner.events:
                                owner.events.wait_for(lambda: owner.event_seq != seen or owner.stopped, 1)
                                if owner.stopped:
                                    break
                                current = owner.event_seq
                            if current != seen:
                                self.wfile.write(f'data: 1.{current}\n\n'.encode())
                                seen = current
                            else:
                                self.wfile.write(b': ping\n\nevent: ping\ndata: {}\n\n')
                            self.wfile.flush()
                    except OSError:
                        pass
                    return
                self._send_json(404, {'error': 'not found'})

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0') or '0')
                raw = self.rfile.read(length) if length > 0 else b'{}'
                if self.path == f'/api/sessions/{SAMPLE_SID}/pin':
                    with owner.events:
                        owner.sessions_payload = [{**s, 'pinned': True} for s in owner.sessions_payload]
                    return self._send_json(200, {'ok': True, 'pinned': True, 'echo': json.loads(raw.decode('utf-8') or '{}')})
                self._send_json(404, {'error': 'not found'})

        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def publish(self, sessions):
        with self.events:
            self.sessions_payload = sessions
            self.event_seq += 1
            self.events.notify_all()

    def stop(self):
        with self.events:
            self.stopped = True
            self.events.notify_all()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)


class _LoopbackRelay:
    def __init__(self):
        self.port = free_port()
        self.host = f'127.0.0.1:{self.port}'
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name='test-peer-relay', daemon=True)
        self.thread.start()
        self.server = RelayServer(
            listen_host='127.0.0.1',
            listen_port=self.port,
            relay_hosts=(self.host,),
        )
        asyncio.run_coroutine_threadsafe(self.server.start(), self.loop).result(10)

    def stop(self):
        try:
            asyncio.run_coroutine_threadsafe(self.server.stop(), self.loop).result(10)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(5)
            if not self.thread.is_alive():
                self.loop.close()


class ParseTargetInputTest(unittest.TestCase):
    def test_parses_bare_slug_and_full_urls(self):
        relay, slug = parse_target_input('Home-Mac', default_relay_url='https://jofun.net/tower')
        self.assertEqual(relay, 'https://jofun.net/tower')
        self.assertEqual(slug, 'home-mac')

        relay2, slug2 = parse_target_input('https://jofun.net/tower/Office-Mac/')
        self.assertEqual(relay2, 'https://jofun.net/tower')
        self.assertEqual(slug2, 'office-mac')

        relay3, slug3 = parse_target_input('http://127.0.0.1:9999/tower/studio-1')
        self.assertEqual(relay3, 'http://127.0.0.1:9999/tower')
        self.assertEqual(slug3, 'studio-1')

        relay4, slug4 = parse_target_input('https://relay.example.com/my-box')
        self.assertEqual(relay4, 'https://relay.example.com')
        self.assertEqual(slug4, 'my-box')

    def test_rejects_empty_or_invalid_inputs(self):
        with self.assertRaises(PeerError) as ctx1:
            parse_target_input('')
        self.assertEqual(ctx1.exception.status, 400)

        with self.assertRaises(PeerError) as ctx2:
            parse_target_input('https://jofun.net/')
        self.assertEqual(ctx2.exception.status, 400)

        with self.assertRaises(PeerError) as ctx3:
            parse_target_input('a')
        self.assertEqual(ctx3.exception.status, 400)


class PeerStoreTest(unittest.TestCase):
    def test_save_and_load_with_0600_mode(self):
        with tempfile.TemporaryDirectory(prefix='tower-peer-store-') as tmp:
            store = PeerStore(tmp)
            self.assertEqual(store.load(), [])
            sample = [{
                'agent_id': 'A' * 43,
                'agent_public': 'B' * 86,
                'device_private_pkcs8': 'C' * 120,
                'agent_name': 'Studio Mac',
                'alias': '家里主力机',
                'slug': 'studio-mac',
                'relay_url': 'https://jofun.net/tower',
            }]
            store.save(sample)
            loaded = store.load()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]['alias'], '家里主力机')
            peers_file = Path(tmp) / 'relay' / 'peers.json'
            mode = stat.S_IMODE(os.stat(peers_file).st_mode)
            self.assertEqual(mode, 0o600)


@requires_deps
class PeerHubEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.relay = _LoopbackRelay()
        self.peer_local = _PeerMockBoard([
            {
                'session_id': SAMPLE_SID,
                'title': '远程电脑 B 的任务',
                'status': 'running',
                'unread': False,
                'needs_approval': True,
                'board_archived': False,
            },
            {
                'session_id': '11111111-1111-4111-8111-111111111111',
                'title': '远程电脑 B 已完成未读',
                'status': 'completed',
                'unread': True,
                'needs_approval': False,
                'board_archived': False,
            },
        ])
        self.peer_data_dir = tempfile.mkdtemp(prefix='tower-peer-b-')
        self.addCleanup(shutil.rmtree, self.peer_data_dir, True)
        self.hub_data_dir = tempfile.mkdtemp(prefix='tower-peer-a-')
        self.addCleanup(shutil.rmtree, self.hub_data_dir, True)
        self.connector_token = 'peer-b-connector-token-0123456789'
        self.relay_url = f'http://{self.relay.host}/tower'

        cfg = RelayConfig(
            data_dir=self.peer_data_dir,
            enabled=True,
            relay_url=self.relay_url,
            local_port=self.peer_local.port,
            connector_token=self.connector_token,
            allow_insecure_loopback=True,
            reconnect=fast_policy(),
            agent_name='办公室 Mac Studio',
            custom_slug='office-mac',
            access_pin='246810',
        )
        self.peer_svc = RelayService(cfg)
        self.peer_svc.start()
        wait_for(lambda: self.peer_svc.status().get('state') == 'online', timeout=10, message='peer B failed to register on relay')
        self.peer_agent_id = self.peer_svc.status()['agent_id']
        self.hubs = []

    def tearDown(self):
        for hub in self.hubs:
            hub.stop()
        self.peer_svc.stop()
        self.peer_local.stop()
        self.relay.stop()

    def _make_hub(self):
        hub = PeerHub(self.hub_data_dir, allow_insecure_loopback=True)
        self.hubs.append(hub)
        return hub

    def test_bind_proxy_sse_rename_restart_and_remove(self):
        hub = self._make_hub()

        # 1. Wrong PIN is rejected cleanly
        with self.assertRaises(PeerError) as wrong_ctx:
            hub.bind_with_pin(f'{self.relay_url}/office-mac', '000000')
        self.assertIn(wrong_ctx.exception.status, (400, 403))
        self.assertEqual(hub.list_peers(), [])

        # 2. Self-bind is prevented
        with self.assertRaises(PeerError) as self_ctx:
            hub.bind_with_pin(f'{self.relay_url}/office-mac', '246810', local_agent_id=self.peer_agent_id)
        self.assertEqual(self_ctx.exception.code, 'self_bind')

        # 3. Valid SPAKE2 PIN bind with full URL + custom alias
        bound = hub.bind_with_pin(f'{self.relay_url}/office-mac', '246810', alias='公司主力机')
        self.assertEqual(bound['id'], self.peer_agent_id)
        self.assertEqual(bound['name'], '公司主力机')
        self.assertEqual(bound['agentName'], '办公室 Mac Studio')
        self.assertEqual(bound['slug'], 'office-mac')

        # Wait for persistent E2EE worker to connect & run initial session probe
        wait_for(
            lambda: any(p['id'] == self.peer_agent_id and p['state'] == 'connected' for p in hub.list_peers()),
            timeout=10,
            message='peer worker failed to connect',
        )
        wait_for(
            lambda: any(p['id'] == self.peer_agent_id and p['totalCount'] == 2 for p in hub.list_peers()),
            timeout=10,
            message='peer background session probe did not populate metrics',
        )
        snap = hub.list_peers()[0]
        self.assertEqual(snap['runningCount'], 0)
        self.assertEqual(snap['unreadCount'], 1)
        self.assertEqual(snap['pendingCount'], 1)
        self.assertEqual(snap['attentionCount'], 2)

        # 4. Transparent E2EE HTTP GET and POST proxy
        status, _hdrs, body = hub.proxy_http(self.peer_agent_id, 'GET', '/api/sessions', (('accept', 'application/json'),))
        self.assertEqual(status, 200)
        parsed = json.loads(body.decode('utf-8'))
        self.assertEqual(len(parsed['sessions']), 2)
        self.assertEqual(parsed['sessions'][0]['title'], '远程电脑 B 的任务')

        pstatus, _phdrs, pbody = hub.proxy_http(
            self.peer_agent_id,
            'POST',
            f'/api/sessions/{SAMPLE_SID}/pin',
            (('content-type', 'application/json'),),
            json.dumps({'pinned': True}).encode('utf-8'),
        )
        self.assertEqual(pstatus, 200)
        self.assertTrue(json.loads(pbody.decode('utf-8'))['ok'])

        # 5. Live SSE stream over E2EE peer tunnel
        chunks = []

        def on_chunk(chunk):
            chunks.append(chunk)
            if b'data:' in b''.join(chunks):
                raise BrokenPipeError('stop after first event')

        try:
            hub.stream_sse(self.peer_agent_id, '/api/events', on_chunk, max_seconds=5.0)
        except BrokenPipeError:
            pass
        self.assertIn(b'data:', b''.join(chunks))

        # 6. Rename persists across PeerHub restart without needing PIN again
        renamed = hub.rename_peer(self.peer_agent_id, '新备注名')
        self.assertEqual(renamed['name'], '新备注名')
        hub.stop()
        self.hubs.remove(hub)

        reloaded = self._make_hub()
        wait_for(
            lambda: any(p['id'] == self.peer_agent_id and p['state'] == 'connected' for p in reloaded.list_peers()),
            timeout=10,
            message='reloaded PeerHub failed to auto-reconnect without PIN',
        )
        self.assertEqual(reloaded.list_peers()[0]['name'], '新备注名')

        # 7. Remove clears worker and persisted peers.json
        reloaded.remove_peer(self.peer_agent_id)
        self.assertEqual(reloaded.list_peers(), [])
        self.assertEqual(PeerStore(self.hub_data_dir).load(), [])


@requires_deps
class PeerHandlersHttpSecurityTest(unittest.TestCase):
    def setUp(self):
        self.relay = _LoopbackRelay()
        self.peer_local = _PeerMockBoard([
            {'session_id': SAMPLE_SID, 'title': 'Peer B Session', 'status': 'completed'},
        ])
        self.peer_data_dir = tempfile.mkdtemp(prefix='tower-peer-http-b-')
        self.addCleanup(shutil.rmtree, self.peer_data_dir, True)
        self.board_data_dir = Path(tempfile.mkdtemp(prefix='tower-board-http-a-'))
        self.addCleanup(shutil.rmtree, self.board_data_dir, True)
        self.addCleanup(wal_keeper.close_wal_keeper, self.board_data_dir)
        self.relay_url = f'http://{self.relay.host}/tower'

        cfg = RelayConfig(
            data_dir=self.peer_data_dir,
            enabled=True,
            relay_url=self.relay_url,
            local_port=self.peer_local.port,
            connector_token='peer-b-http-token-0123456789',
            allow_insecure_loopback=True,
            reconnect=fast_policy(),
            agent_name='Peer B Machine',
            custom_slug='peer-b-box',
            access_pin='135790',
        )
        self.peer_svc = RelayService(cfg)
        self.peer_svc.start()
        wait_for(lambda: self.peer_svc.status().get('state') == 'online', timeout=10, message='peer B did not connect')

        self._patches = [
            patch.object(paths, 'DATA_DIR', self.board_data_dir),
            patch.object(paths, 'CREATED_THREADS_FILE', self.board_data_dir / 'created-threads.json'),
            patch.object(paths, 'READ_MARKERS_FILE', self.board_data_dir / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.board_data_dir / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.board_data_dir / 'followup-requests.json'),
        ]
        for p in self._patches:
            p.start()

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.auth.enforce = True
        self.board.set_peer_hub_options(allow_insecure_loopback=True)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()

        # Bootstrap a real local session cookie.
        ticket = self.board.auth.issue_bootstrap_ticket(ttl=30)
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        conn.request('GET', f'/auth/bootstrap?ticket={ticket}')
        resp = conn.getresponse()
        resp.read()
        set_cookie = resp.getheader('Set-Cookie') or ''
        conn.close()
        self.cookie = set_cookie.split(';', 1)[0]

    def tearDown(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(5)
        for p in reversed(self._patches):
            p.stop()
        self.peer_svc.stop()
        self.peer_local.stop()
        self.relay.stop()

    def _open_request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        hdrs = {'Host': f'127.0.0.1:{self.port}'}
        if headers:
            hdrs.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
        conn.request(method, path, body=data, headers=hdrs)
        return conn, conn.getresponse()

    def _req(self, method, path, body=None, headers=None):
        conn, resp = self._open_request(method, path, body, headers)
        with closing(conn):
            raw = resp.read()
            status = resp.status
        try:
            parsed = json.loads(raw.decode('utf-8'))
        except Exception:
            parsed = raw.decode('utf-8', errors='replace')
        return status, parsed

    def test_local_management_and_remote_principal_forbidden(self):
        local_headers = {'Cookie': self.cookie, 'Origin': self.origin}

        # 1. Remote device principal is strictly rejected on /api/peers
        remote_headers = {
            web_auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.REMOTE_PRINCIPAL_VALUE,
            web_auth.HEADER_REMOTE_DEVICE_ID: 'A' * 43,
        }
        st_rem, _ = self._req('GET', '/api/peers', headers=remote_headers)
        self.assertEqual(st_rem, 403)

        # 2. Local principal lists local computer
        st, data = self._req('GET', '/api/peers', headers=local_headers)
        self.assertEqual(st, 200)
        self.assertEqual(data['local']['id'], 'local')
        self.assertEqual(data['peers'], [])

        # 3. Local principal binds peer B via POST /api/peers/bind
        st_bind, bound = self._req(
            'POST',
            '/api/peers/bind',
            body={'slug': f'{self.relay_url}/peer-b-box', 'pin': '135790', 'alias': '副机 B'},
            headers=local_headers,
        )
        self.assertEqual(st_bind, 200, bound)
        peer_id = bound['peer']['id']

        wait_for(
            lambda: any(
                p['id'] == peer_id and p['state'] == 'connected'
                for p in self._req('GET', '/api/peers', headers=local_headers)[1]['peers']
            ),
            timeout=10,
            message='peer B did not reach connected state via /api/peers',
        )

        # The mirror warms without a browser request and serves both 200 and 304 locally.
        hub = self.board.peer_hub()
        worker = hub._workers[peer_id]
        wait_for(
            lambda: worker.snapshot()['mirrorLive'] and worker._sessions_mirror
            and not worker._sessions_mirror['dirty'],
            timeout=5, message='peer mirror did not warm',
        )
        sessions_path = f'/api/peers/{peer_id}/api/sessions'
        before = self.peer_local.sessions_gets
        conn, resp = self._open_request('GET', sessions_path, headers=local_headers)
        with closing(conn):
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader('X-Tower-Mirror'), 'hit')
            tag = resp.getheader('ETag')
            self.assertIsNotNone(tag)
            self.assertEqual(json.loads(resp.read())['sessions'][0]['title'], 'Peer B Session')
        conn, resp = self._open_request('GET', sessions_path, headers={**local_headers, 'If-None-Match': tag})
        with closing(conn):
            self.assertEqual((resp.status, resp.read()), (304, b''))
        self.assertEqual(self.peer_local.sessions_gets, before)

        # An already open local stream receives the update without a separate peer connection.
        conn, resp = self._open_request('GET', '/api/events', headers=local_headers)
        with closing(conn):
            self.assertEqual(resp.status, 200)
            self.assertTrue(resp.readline().startswith(b'retry:'))
            self.assertTrue(resp.readline().startswith(b'data:'))
            rev = worker.snapshot()['mirrorRev']
            sessions = [{'session_id': SAMPLE_SID, 'title': 'Live', 'status': 'running', 'unread': True}]
            self.peer_local.publish(sessions)
            while True:
                line = resp.readline()
                self.assertTrue(line)
                if line == b'event: peer\n':
                    event = json.loads(resp.readline().removeprefix(b'data: '))
                    if event['mirrorRev'] > rev:
                        break
            self.assertEqual(event['id'], peer_id)
            self.assertTrue(event['mirrorLive'])
            self.assertEqual((event['totalCount'], event['runningCount'], event['unreadCount']), (1, 1, 1))

        # A new event with an unchanged representation validates the existing ETag.
        previous = worker.snapshot()
        not_modified = self.peer_local.not_modified
        conn, resp = self._open_request('GET', '/api/events', headers=local_headers)
        with closing(conn):
            self.assertEqual(resp.status, 200)
            self.peer_local.publish(sessions)
            while True:
                line = resp.readline()
                self.assertTrue(line)
                if line == b'event: peer\n':
                    event = json.loads(resp.readline().removeprefix(b'data: '))
                    if event['eventToken'] != previous['eventToken']:
                        self.assertEqual(event['eventToken'], f'1.{self.peer_local.event_seq}')
                        self.assertEqual(event['mirrorRev'], previous['mirrorRev'])
                        break
        wait_for(
            lambda: worker.snapshot()['mirrorSyncedAt'] > previous['mirrorSyncedAt'],
            timeout=5, message='mirror did not revalidate its ETag',
        )
        self.assertEqual(self.peer_local.not_modified, not_modified + 1)
        self.assertEqual(worker.snapshot()['mirrorRev'], previous['mirrorRev'])

        # The peer deliberately emits no event for the write. Reading immediately must still see it.
        status, _ = self._req('POST', f'{sessions_path}/{SAMPLE_SID}/pin', {'pinned': True}, local_headers)
        self.assertEqual(status, 200)
        status, payload = self._req('GET', sessions_path, headers=local_headers)
        self.assertEqual(status, 200)
        self.assertTrue(payload['sessions'][0]['pinned'])

        share = self.board.share_store().create(SAMPLE_SID)
        guest_headers = {
            web_auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.SHARE_GUEST_PRINCIPAL_VALUE,
            web_auth.HEADER_SHARE_ID: share.share_id_str,
        }
        with patch.object(web_handler, 'EVENT_STREAM_SECONDS', 0.15):
            for headers in (remote_headers, guest_headers):
                with self.subTest(principal=headers[web_auth.HEADER_REMOTE_PRINCIPAL]):
                    conn, resp = self._open_request('GET', '/api/events', headers=headers)
                    with closing(conn):
                        self.assertEqual(resp.status, 200)
                        data = resp.read()
                        self.assertIn(b'data:', data)
                        self.assertNotIn(b'event: peer', data)

        # 5. Recursive chaining /api/peers/<id>/api/peers is blocked with 403
        st_rec, _ = self._req('GET', f'/api/peers/{peer_id}/api/peers', headers=local_headers)
        self.assertEqual(st_rec, 403)

        # 6. Rename & remove work via HTTP
        st_ren, ren = self._req('POST', f'/api/peers/{peer_id}/rename', body={'alias': '研发副机'}, headers=local_headers)
        self.assertEqual(st_ren, 200)
        self.assertEqual(ren['peer']['name'], '研发副机')

        st_del, rem = self._req('POST', f'/api/peers/{peer_id}/remove', body={}, headers=local_headers)
        self.assertEqual(st_del, 200)
        self.assertEqual(rem['peers'], [])


if __name__ == '__main__':
    unittest.main()
