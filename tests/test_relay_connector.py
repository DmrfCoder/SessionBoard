"""Relay connector I/O layer (tatai/remote: storage, identity_store, device_store, routes, forward, link, service).

Skipped as a whole when `cryptography` or `websockets` is missing (system python3); `make test` uses .venv.

Everything runs on loopback and in temporary directories: a minimal fake relay (specification section 9, enough
to route envelopes) on 127.0.0.1, devices driven by the Python device-side core in tatai/remote over a real
WebSocket, and a fake local service (http.server) standing in for scripts/server.py.

RealRelayTest additionally runs the private relay server as a process when TATAI_RELAY_REPO points at its checkout
(skipped otherwise); see docs/design/relay-connector.md for how to run it through the isolated test entry.
"""
import asyncio
import contextlib
import gzip
import hashlib
import http.server
import json
import re
import logging
import os
from pathlib import Path
import queue
import select
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tatai.remote import crypto_available  # noqa: E402
from tatai.remote.constants import SUPPORTED_VERSIONS  # noqa: E402
from tatai.remote.link import websockets_available  # noqa: E402

DEPS = crypto_available() and websockets_available()
requires_deps = unittest.skipUnless(DEPS, 'cryptography 或 websockets 未安装：跳过中继连接器测试（用 .venv 运行）')

if DEPS:
    from websockets.asyncio.client import connect as async_connect
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect as sync_connect

    from tatai.remote import envelope, routes
    from tatai.remote.agent import DeviceRecord
    from tatai.remote.constants import EnvelopeType, ErrorCode, InnerType, MAX_ENVELOPE_SIZE, STREAM_WINDOW
    from tatai.remote.device_store import PersistentDeviceRegistry
    from tatai.remote.forward import ForwardTimeouts
    from tatai.remote.handshake import DeviceHandshake
    from tatai.remote.identity_store import IdentityStore
    from tatai.remote.keys import Identity, SystemRandomness
    from tatai.remote.link import (FATAL, NETWORK, RATE_LIMITED, REPLACED, ReconnectPolicy, RelayEndpoint, RelayLink,
                                   classify, verified_context)
    from tatai.remote.pairing import DevicePairing, parse_pairing_link
    from tatai.remote import peer_hub
    from tatai.remote.schedule import agent_id_for, device_id_for
    from tatai.remote.service import RelayConfig, RelayService, RelayUnavailable
    from tatai.remote.session import (DataReceived, PongReceived, ResponseReceived, SecureSession, SessionClosed,
                                      StreamCancelled)
    from tatai.remote.storage import StorageError
    from tatai.remote.wire import b64url_encode

SID = '0f8fad5b-d9cb-469f-a165-70867728950e'
TOKEN = 'connector-token-0123456789abcdef'
SENTINEL = 'SENTINEL-路径-7f3a'


def wait_for(predicate, timeout=10.0, interval=0.02, message='condition not met'):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(message)


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def fast_policy(**overrides):
    values = dict(initial=0.05, maximum=0.2, stable_after=60.0, replaced_initial=0.8, replaced_maximum=5.0,
                  rate_limited_initial=0.8, rate_limited_maximum=5.0, fatal_delay=0.8, jitter=0.0,
                  ready_timeout=3.0, idle_timeout=45.0, open_timeout=3.0, tick_interval=0.05)
    values.update(overrides)
    return ReconnectPolicy(**values)


# ----- fake relay (specification 9, minimal) --------------------------------------------------------------------

class _AgentLink:
    def __init__(self, ws):
        self.ws = ws
        self.conns = {}
        self.next_conn = 1


class FakeRelay:
    """Challenge, verify, AGENT_READY, CONN_OPEN / DATA / CONN_CLOSE routing, last-connection-wins."""

    def __init__(self, ssl_context=None):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.agents = {}
        self.agent_dials = []
        self.auths = 0
        self.refuse = []                 # error codes for the next agent connections (before CHALLENGE)
        self.limits = (8, 5, MAX_ENVELOPE_SIZE, 0)
        self.scheme = 'wss' if ssl_context else 'ws'
        async def start():
            return await serve(self._handler, '127.0.0.1', 0, compression=None, max_size=MAX_ENVELOPE_SIZE,
                               ping_interval=None, ssl=ssl_context)
        self.server = self.run(start())
        self.port = self.server.sockets[0].getsockname()[1]
        self.host = '127.0.0.1:%d' % self.port
        self.url = '%s://%s' % (self.scheme, self.host)
        self.client_url = '%s/v1/client' % self.url

    def run(self, coro, timeout=10):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self):
        async def close():
            self.server.close()
            for link in list(self.agents.values()):
                await link.ws.close()
            await self.server.wait_closed()
        try:
            self.run(close())
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(5)
            if not self.thread.is_alive():
                self.loop.close()

    async def _handler(self, ws):
        path = ws.request.path
        if path == '/v1/agent':
            await self._agent(ws)
        elif path == '/v1/client':
            await self._client(ws)
        else:
            await ws.close(4010)

    async def _agent(self, ws):
        self.agent_dials.append(time.monotonic())
        if self.refuse:
            code = self.refuse.pop(0)
            await ws.send(envelope.encode_error(code))
            await ws.close(4000 + code)
            return
        nonce = os.urandom(32)
        await ws.send(envelope.encode_challenge(nonce))
        try:
            auth = envelope.parse_envelope(await ws.recv())
        except ConnectionClosed:
            return
        agent_id = envelope.verify_relay_auth(self.host, nonce, auth.agent_public, auth.signature)
        self.auths += 1
        link = _AgentLink(ws)
        old = self.agents.get(agent_id)
        self.agents[agent_id] = link
        if old is not None:
            await old.ws.send(envelope.encode_error(ErrorCode.REPLACED))
            await old.ws.close(4000 + ErrorCode.REPLACED)
            for client in old.conns.values():
                await client.close(4000 + ErrorCode.REPLACED)
        await ws.send(envelope.encode_agent_ready(agent_id, *self.limits))
        try:
            async for raw in ws:
                message = envelope.parse_envelope(raw)
                if message.type == EnvelopeType.PING:
                    await ws.send(envelope.encode_ping(EnvelopeType.PONG, message.payload))
                elif message.type == EnvelopeType.DATA:
                    client = link.conns.get(message.conn_id)
                    if client is not None:
                        try:
                            await client.send(envelope.encode_client_data(message.payload))
                        except ConnectionClosed:
                            pass
                elif message.type == EnvelopeType.CONN_CLOSE:
                    client = link.conns.pop(message.conn_id, None)
                    if client is not None:
                        asyncio.ensure_future(client.close(4000 + message.code))
        except ConnectionClosed:
            pass
        finally:
            if self.agents.get(agent_id) is link:
                del self.agents[agent_id]
                for client in list(link.conns.values()):
                    asyncio.ensure_future(client.close(4000 + ErrorCode.AGENT_OFFLINE))

    async def _client(self, ws):
        opened = envelope.parse_envelope(await ws.recv())
        link = self.agents.get(opened.agent_id)
        if opened.type != EnvelopeType.CLIENT_OPEN or link is None:
            await ws.send(envelope.encode_error(ErrorCode.AGENT_OFFLINE))
            await ws.close(4000 + ErrorCode.AGENT_OFFLINE)
            return
        conn_id = link.next_conn
        link.next_conn += 1
        link.conns[conn_id] = ws
        await link.ws.send(envelope.encode_conn(EnvelopeType.CONN_OPEN, conn_id))
        await ws.send(envelope.encode_client_opened())
        try:
            async for raw in ws:
                message = envelope.parse_envelope(raw)
                if message.type == EnvelopeType.PING:
                    await ws.send(envelope.encode_ping(EnvelopeType.PONG, message.payload))
                elif message.type == EnvelopeType.CLIENT_DATA and link.conns.get(conn_id) is ws:
                    await link.ws.send(envelope.encode_data(conn_id, message.payload))
        except ConnectionClosed:
            pass
        finally:
            if link.conns.pop(conn_id, None) is ws:
                code = ws.close_code or 1006
                code = 0 if code == 1000 else code - 4000 if 4000 <= code <= 4999 else ErrorCode.SHUTDOWN
                try:
                    await link.ws.send(envelope.encode_conn(EnvelopeType.CONN_CLOSED, conn_id, code))
                except ConnectionClosed:
                    pass

    # test controls
    def agent_count(self):
        return len(self.agents)

    def kick_agents(self, code=1011):
        async def kick():
            for link in list(self.agents.values()):
                await link.ws.close(code)
        self.run(kick())

    def error_to_agents(self, code):
        async def send():
            for link in list(self.agents.values()):
                await link.ws.send(envelope.encode_error(code))
                await link.ws.close(4000 + code)
        self.run(send())


# ----- device (Python device-side core over a real WebSocket) ---------------------------------------------------

class DeviceError(Exception):
    def __init__(self, code):
        super().__init__('device error %s' % code)
        self.code = code


class _TlsDeviceSocket:
    """Keep TLS reads and writes on one event loop, as the relay connector does."""

    def __init__(self, url, **options):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name='test-wss-device', daemon=True)
        self.thread.start()
        try:
            self.socket = self._run(self._connect(url, options))
        except BaseException:
            self._stop_loop()
            raise

    @staticmethod
    async def _connect(url, options):
        return await async_connect(url, **options)

    def _run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()

    def send(self, data):
        self._run(self.socket.send(data))

    def recv(self, timeout):
        return self._run(asyncio.wait_for(self.socket.recv(), timeout))

    def close(self):
        if self.loop.is_closed():
            return
        try:
            self._run(self.socket.close())
        finally:
            self._stop_loop()

    def _stop_loop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join()
        self.loop.close()


class Device:
    def __init__(self, client_url, agent_id, timeout=15, ssl_context=None):
        self.timeout = timeout
        extra = {'ssl': ssl_context} if ssl_context is not None else {}
        connect = _TlsDeviceSocket if client_url.startswith('wss://') else sync_connect
        self.ws = connect(client_url, compression=None, max_size=MAX_ENVELOPE_SIZE, open_timeout=10,
                          proxy=None, ping_interval=None, **extra)
        try:
            self.ws.send(envelope.encode_client_open(agent_id))
            opened = envelope.parse_envelope(self.ws.recv(timeout))
            if opened.type != EnvelopeType.CLIENT_OPENED:
                raise DeviceError(opened.code)
        except BaseException:
            self.close()
            raise
        self.agent_id = agent_id
        self.session = None
        self.close_code = None

    def send(self, payload):
        self.ws.send(envelope.encode_client_data(payload))

    def recv(self, timeout=None):
        """Next inner payload; answers relay PINGs; raises DeviceError on ERROR or close (code from 4000+)."""
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            try:
                raw = self.ws.recv(max(0.01, deadline - time.monotonic()))
            except TimeoutError:
                raise AssertionError('device timed out waiting for the agent') from None
            except ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd is not None else None
                self.close_code = code
                raise DeviceError(code - 4000 if code and code >= 4000 else code) from None
            message = envelope.parse_envelope(raw)
            if message.type == EnvelopeType.PING:
                self.ws.send(envelope.encode_ping(EnvelopeType.PONG, message.payload))
            elif message.type == EnvelopeType.CLIENT_DATA:
                return message.payload
            elif message.type == EnvelopeType.ERROR:
                raise DeviceError(message.code)

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass

    # pairing and handshake
    def pair(self, url, name, on_code):
        link = parse_pairing_link(url)
        identity = Identity.generate()
        flow = DevicePairing(link, identity, name, SystemRandomness())
        self.send(flow.start())
        self.send(flow.receive_reply(self.recv()))
        message = self.recv()
        if message[1] == InnerType.PAIR_WAIT:
            flow.receive_wait(message)
            on_code(flow.verification_code)
            message = self.recv(30)
        result = flow.receive_done(message)
        return identity, result

    def handshake(self, identity, agent_public, versions=SUPPORTED_VERSIONS):
        flow = DeviceHandshake(agent_id_for(agent_public), agent_public, identity, SystemRandomness(), versions=versions)
        self.send(flow.start())
        self.send(flow.receive_reply(self.recv()))
        self.session = SecureSession('device', flow.result.keys, flow.result.version, time.monotonic())
        events = self.session.receive(self.recv(), time.monotonic())
        if isinstance(events[0], SessionClosed):
            raise DeviceError(events[0].code)
        return events[0]

    # requests
    def flush(self):
        for record in self.session.data_to_send():
            self.send(record)

    def events(self, timeout=None):
        events = self.session.receive(self.recv(timeout), time.monotonic())
        self.flush()
        return events

    def closed_code(self, timeout=None):
        """Wait for the agent's encrypted CLOSE and return its code."""
        while True:
            for event in self.events(timeout):
                if isinstance(event, SessionClosed):
                    return event.code

    def open(self, method, path, headers=(), body=b''):
        stream_id = self.session.open_request(method, path, list(headers), len(body))
        if body:
            self.session.send_data(stream_id, body)
        self.flush()
        return stream_id

    def response(self, stream_id, timeout=None, stop_after_head=False):
        status, headers, body = None, None, bytearray()
        while True:
            for event in self.events(timeout):
                if isinstance(event, SessionClosed):
                    raise DeviceError(event.code)
                if getattr(event, 'stream_id', None) != stream_id:
                    continue
                if isinstance(event, StreamCancelled):
                    raise DeviceError(event.code)
                if isinstance(event, ResponseReceived):
                    status, headers = event.status, dict(event.headers)
                    if event.end_stream or stop_after_head:
                        return status, headers, bytes(body)
                elif isinstance(event, DataReceived):
                    body += event.data
                    self.session.ack(stream_id, len(event.data))
                    self.flush()
                    if event.end_stream:
                        return status, headers, bytes(body)

    def request(self, method, path, headers=(), body=b'', timeout=None):
        return self.response(self.open(method, path, headers, body), timeout)

    def next_chunk(self, stream_id, timeout=None):
        while True:
            for event in self.events(timeout):
                if isinstance(event, StreamCancelled) and event.stream_id == stream_id:
                    raise DeviceError(event.code)
                if isinstance(event, DataReceived) and event.stream_id == stream_id:
                    self.session.ack(stream_id, len(event.data))
                    self.flush()
                    return event.data, event.end_stream


# ----- fake local service ----------------------------------------------------------------------------------------

class LocalService:
    """Records every request (headers, body digest, read sizes) and answers like the board would."""

    def __init__(self):
        self.requests = []
        self.sse = queue.Queue()
        self.sse_closed = threading.Event()
        self.slow = 0.0
        self.summary = None
        self.summary_status = 200
        self.big = os.urandom(2 * 1024 * 1024 + 123)
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _record(self, body_info=None):
                entry = {'method': self.command, 'path': self.path, 'headers': list(self.headers.items())}
                entry.update(body_info or {})
                owner.requests.append(entry)
                return entry

            def _json(self, status, value, extra=()):
                data = json.dumps(value).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Set-Cookie', 'board_access=secret; HttpOnly')
                self.send_header('Location', '/elsewhere')
                self.send_header('X-Internal', 'nope')
                for name, value in extra:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                entry = self._record()
                if self.path.startswith('/api/sessions?'):
                    return self._json(200, {'sessions': [], 'sessions_rev': 'fixture1', 'include_archived': False, 'archived_count': 0})
                if self.path == '/api/summary' and owner.summary is not None:
                    return self._summary(entry)
                if self.path == '/api/events':
                    return self._events()
                if self.path == '/api/models':
                    time.sleep(owner.slow)
                if self.path.startswith('/api/sessions/%s/images/' % SID):
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/png')
                    self.send_header('Content-Length', str(len(owner.big)))
                    self.end_headers()
                    self.wfile.write(owner.big)
                    return
                self._json(200, {'ok': True, 'seen': entry['path']}, [('Retry-After', '5')])

            def _summary(self, entry):
                plain = json.dumps(owner.summary).encode()
                tag = '"' + hashlib.sha256(plain).hexdigest()[:24] + '"'
                not_modified = self.headers.get('If-None-Match') == tag and owner.summary_status == 200
                status = entry['status'] = 304 if not_modified else owner.summary_status
                self.send_response(status)
                self.send_header('ETag', tag)
                if not_modified:
                    self.end_headers()
                    return
                self.send_header('Content-Type', 'application/json')
                if 'gzip' in self.headers.get('Accept-Encoding', ''):
                    plain = gzip.compress(plain)
                    self.send_header('Content-Encoding', 'gzip')
                self.send_header('Content-Length', str(len(plain)))
                self.end_headers()
                self.wfile.write(plain)

            def _body(self):
                length = int(self.headers.get('Content-Length', '0'))
                digest, reads, total = hashlib.sha256(), [], 0
                while total < length:
                    chunk = self.rfile.read(min(65536, length - total))
                    if not chunk:
                        break
                    digest.update(chunk)
                    reads.append(len(chunk))
                    total += len(chunk)
                return {'bytes': total, 'sha256': digest.hexdigest(), 'reads': len(reads)}

            def do_POST(self):
                info = self._body()
                self._record(info)
                self._json(201 if self.path.endswith('/uploads') else 200,
                           {'bytes': info['bytes'], 'sha256': info['sha256']})

            do_PUT = do_POST

            def _closed(self):
                readable, _, _ = select.select([self.connection], [], [], 0)
                if not readable:
                    return False
                try:
                    return self.connection.recv(1, socket.MSG_PEEK) == b''
                except OSError:
                    return True

            def _events(self):
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(b'retry: 3000\n\n')
                self.wfile.flush()
                while True:
                    try:
                        item = owner.sse.get(timeout=0.05)
                    except queue.Empty:
                        if self._closed():
                            owner.sse_closed.set()
                            return
                        continue
                    if item is None:
                        return
                    try:
                        self.wfile.write(('data: %s\n\n' % item).encode('utf-8'))
                        self.wfile.flush()
                    except OSError:
                        owner.sse_closed.set()
                        return

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()

    def stop(self):
        self.sse.put(None)
        self.server.shutdown()
        self.server.server_close()

    def last(self):
        return self.requests[-1]


def headers_of(entry):
    return {name.lower(): value for name, value in entry['headers']}


# ----- fixtures ---------------------------------------------------------------------------------------------------

class Harness:
    """A fake relay, a fake local service and a running RelayService on a temporary data directory."""

    def __init__(self, test, data_dir=None, relay=None, local=None, **config):
        self.test = test
        self.relay = relay or FakeRelay()
        self.local = local or LocalService()
        self._owns_data_dir = data_dir is None
        self.data_dir = data_dir or tempfile.mkdtemp(prefix='tatai-connector-')
        self.events = []
        options = dict(data_dir=self.data_dir, enabled=True, relay_url=self.relay.url, local_port=self.local.port,
                       connector_token=TOKEN, allow_insecure_loopback=True, reconnect=fast_policy(),
                       agent_name='测试 Mac')
        options.update(config)
        self.config = RelayConfig(**options)
        self.service = RelayService(self.config, listener=lambda kind, data: self.events.append((kind, data)))
        self.devices = []

    def start(self):
        self.service.start()
        wait_for(lambda: self.service.status()['state'] == 'online', message='service never came online')
        return self

    def close(self):
        for device in self.devices:
            device.close()
        self.service.stop()
        self.relay.stop()
        self.local.stop()
        if self._owns_data_dir:
            shutil.rmtree(self.data_dir, ignore_errors=True)

    def agent_id(self):
        return agent_id_for(self.service._connector.identity.public_raw)

    def device(self):
        device = Device(self.relay.client_url, self.agent_id(), ssl_context=self.config.ssl_context)
        self.devices.append(device)
        return device

    def pair(self, name='张三的 iPhone'):
        """Pair a new device, confirming on the computer after checking the codes match."""
        url = self.service.create_pairing_link()
        device = self.device()

        def confirm(code):
            pending = wait_for(self.service.pending_pairings)
            self.test.assertEqual(len(pending), 1)
            self.test.assertEqual(pending[0]['verification_code'], '%03d %03d' % divmod(code, 1000))
            self.test.assertEqual(pending[0]['device_name'], name)
            self.test.assertTrue(self.service.confirm_pairing(pending[0]['attempt_id']))
        identity, result = device.pair(url, name, confirm)
        self.test.assertEqual(result.status, ErrorCode.OK)
        device.close()
        return identity, result.agent_public

    def session(self, identity, agent_public):
        device = self.device()
        accepted = device.handshake(identity, agent_public)
        self.test.assertEqual(accepted.agent_name, '测试 Mac')
        return device


# ----- storage ----------------------------------------------------------------------------------------------------

@requires_deps
class IdentityStoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='tatai-identity-')
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_generated_on_first_use_with_owner_only_permissions_and_reloaded(self):
        store = IdentityStore(self.dir)
        self.assertFalse(store.exists())
        identity = store.load_or_create()
        self.assertEqual(stat.S_IMODE(os.stat(store.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(store.directory).st_mode), 0o700)
        with open(store.path, 'rb') as handle:
            self.assertTrue(handle.read().startswith(b'-----BEGIN PRIVATE KEY-----'))    # PKCS#8
        again = IdentityStore(self.dir).load_or_create()
        self.assertEqual(again.public_raw, identity.public_raw)
        self.assertEqual(os.listdir(store.directory), ['agent-identity.pem'])           # no temp files left
        self.assertNotIn('PRIVATE', repr(store) + repr(again))

    def test_unsafe_permissions_are_refused_with_a_clear_error(self):
        store = IdentityStore(self.dir)
        store.load_or_create()
        os.chmod(store.path, 0o644)
        with self.assertRaises(StorageError) as caught:
            store.load()
        self.assertIn('chmod 600', str(caught.exception))
        self.assertNotIn('PRIVATE', str(caught.exception))
        os.chmod(store.path, 0o600)
        os.chmod(store.directory, 0o777)
        with self.assertRaises(StorageError):
            store.load()

    def test_wrong_owner_symlink_and_corruption_are_refused(self):
        store = IdentityStore(self.dir)
        store.load_or_create()
        with self.assertRaises(StorageError) as caught:
            IdentityStore(self.dir, uid=os.getuid() + 1).load()
        self.assertIn('不属于当前用户', str(caught.exception))
        target = os.path.join(self.dir, 'elsewhere.pem')
        os.rename(store.path, target)
        os.symlink(target, store.path)
        with self.assertRaises(StorageError) as caught:
            store.load()
        self.assertIn('符号链接', str(caught.exception))
        os.unlink(store.path)
        with open(store.path, 'wb') as handle:
            handle.write(b'-----BEGIN PRIVATE KEY-----\nnot a key\n-----END PRIVATE KEY-----\n')
        os.chmod(store.path, 0o600)
        with self.assertRaises(StorageError) as caught:
            store.load()
        self.assertNotIn('not a key', str(caught.exception))

    def test_reset_replaces_the_identity(self):
        store = IdentityStore(self.dir)
        first = store.load_or_create()
        second = store.reset()
        self.assertNotEqual(first.public_raw, second.public_raw)
        self.assertEqual(store.load().public_raw, second.public_raw)
        self.assertEqual(stat.S_IMODE(os.stat(store.path).st_mode), 0o600)


@requires_deps
class DeviceRegistryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='tatai-registry-')
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.now = [1_763_800_000.0]

    def registry(self, **kwargs):
        return PersistentDeviceRegistry(self.dir, clock=lambda: self.now[0], **kwargs).load()

    def record(self, name='手机'):
        key = Identity.generate().public_raw
        return DeviceRecord(device_id_for(key), key, name, 12.5)      # 12.5: the connector's monotonic clock

    def test_persisted_atomically_and_restored(self):
        registry = self.registry()
        record = self.record()
        registry.add(record)
        self.assertEqual(stat.S_IMODE(os.stat(registry.path).st_mode), 0o600)
        with open(registry.path, encoding='utf-8') as handle:
            document = json.load(handle)
        self.assertEqual(document['format'], 1)
        self.assertEqual(document['devices'][0]['device_id'], b64url_encode(record.device_id))
        self.assertEqual(document['devices'][0]['paired_at'], self.now[0])     # wall clock, not the monotonic one
        restored = self.registry()
        self.assertEqual(restored.count(), 1)
        got = restored.get(record.device_id)
        self.assertEqual((got.public_key, got.name, got.paired_at), (record.public_key, '手机', self.now[0]))
        got.last_seen = 99      # the connector writes into what it gets; must not leak into the registry
        self.assertEqual(restored.get(record.device_id).last_seen, self.now[0])
        self.assertEqual(sorted(os.listdir(registry.directory)), ['devices.json'])

    def test_rename_and_remove_are_written_at_once(self):
        registry = self.registry()
        record = self.record()
        registry.add(record)
        self.assertTrue(registry.rename(record.device_id, '新名字'))
        self.assertEqual(self.registry().get(record.device_id).name, '新名字')
        with self.assertRaises(ValueError):
            registry.rename(record.device_id, 'x' * 97)
        with self.assertRaises(ValueError):
            registry.rename(record.device_id, 'bad\x07name')
        self.assertFalse(registry.rename(b'\x00' * 32, 'nobody'))
        self.assertTrue(registry.remove(record.device_id))
        self.assertFalse(registry.remove(record.device_id))
        self.assertEqual(self.registry().count(), 0)

    def test_last_seen_is_throttled(self):
        registry = self.registry(last_seen_interval=300)
        record = self.record()
        registry.add(record)
        writes = registry.writes
        for step in range(1, 50):
            self.now[0] += 1
            registry.touch(record.device_id)
        self.assertEqual(registry.writes, writes)                         # in memory only
        self.assertEqual(registry.get(record.device_id).last_seen, self.now[0])
        self.now[0] += 300
        registry.touch(record.device_id)
        self.assertEqual(registry.writes, writes + 1)
        self.now[0] += 5
        registry.touch(record.device_id)
        self.assertEqual(registry.writes, writes + 1)
        registry.flush()
        self.assertEqual(registry.writes, writes + 2)
        self.assertEqual(self.registry().get(record.device_id).last_seen, self.now[0])
        registry.flush()
        self.assertEqual(registry.writes, writes + 2)                     # nothing dirty

    def write_raw(self, document):
        path = os.path.join(self.dir, 'relay', 'devices.json')
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(document if isinstance(document, str) else json.dumps(document))
        os.chmod(path, 0o600)
        return path

    def test_unknown_format_or_corrupt_file_is_refused_and_kept(self):
        path = self.write_raw({'format': 2, 'devices': []})
        with self.assertRaises(StorageError) as caught:
            self.registry()
        self.assertIn('格式 2', str(caught.exception))
        with open(path, encoding='utf-8') as handle:
            self.assertEqual(json.load(handle)['format'], 2)              # not overwritten
        self.write_raw('{not json')
        with self.assertRaises(StorageError):
            self.registry()
        key = Identity.generate().public_raw
        self.write_raw({'format': 1, 'devices': [{'device_id': b64url_encode(b'\x01' * 32),
                                                  'public_key': b64url_encode(key), 'name': 'x', 'paired_at': 1}]})
        with self.assertRaises(StorageError):                              # id does not match the key
            self.registry()
        path = self.write_raw({'format': 1, 'devices': []})
        os.chmod(path, 0o640)
        with self.assertRaises(StorageError):
            self.registry()


# ----- whitelist --------------------------------------------------------------------------------------------------

def decide(method, target, content_type=None, body_length=0, **capabilities):
    headers = [('content-type', content_type)] if content_type else []
    caps = {routes.FOLDER_BROWSE: capabilities.get('folders', True),
            routes.GLOBAL_SETTINGS: capabilities.get('settings', False)}
    decision = routes.check_request(method, target, headers, body_length, caps)
    return 200 if decision.allowed else decision.status


S = '/api/sessions/' + SID
CAPABILITY_SYNC_WRITES = (
    ('PUT', '/api/capability-sync/config', 64 * 1024),
    ('POST', '/api/capability-sync/repos/probe', 64 * 1024),
    ('POST', '/api/capability-sync/inventory/scan', 64 * 1024),
    ('POST', '/api/capability-sync/initialize', 512 * 1024),
    ('POST', '/api/capability-sync/sync', 64 * 1024),
    ('POST', '/api/capability-sync/dedup', 64 * 1024),
    ('POST', '/api/capability-sync/skills/create', 512 * 1024),
    ('POST', '/api/capability-sync/quarantine/resolve', 64 * 1024),
    ('POST', '/api/capability-sync/conflicts/resolve', 64 * 1024),
    ('POST', '/api/capability-sync/cli/align', 64 * 1024),
    ('POST', '/api/capability-sync/rollback', 64 * 1024),
    ('POST', '/api/capability-sync/uninstall', 64 * 1024),
)


@requires_deps
class WhitelistTest(unittest.TestCase):
    """One test per row of the table in specification 11.3, then the explicit refusals and the general rules."""

    def assertOnly(self, method, target, content_type=None, body_length=0):
        """Allowed with ``method``; every other method gets 403."""
        self.assertEqual(decide(method, target, content_type, body_length), 200, target)
        for other in ('GET', 'POST', 'PUT', 'HEAD'):
            if other != method:
                self.assertEqual(decide(other, target, content_type, body_length), 403, (other, target))

    def assertNoQuery(self, method, target, content_type=None, body_length=0):
        for query in ('?', '?x=1', '?since=1', '?refresh=1'):
            self.assertEqual(decide(method, target + query, content_type, body_length), 400, target + query)

    def test_capability_sync_reads(self):
        base = '/api/capability-sync'
        for endpoint in ('status', 'devices', 'assets', 'history'):
            with self.subTest(endpoint=endpoint):
                self.assertOnly('GET', f'{base}/{endpoint}')
        self.assertEqual(decide('GET', f'{base}/history?scope=company&limit=20'), 200)
        for target in ('status?a=1', 'devices?a=1', 'assets?a=1', 'history?a=1',
                       'history?scope=other', 'history?limit=101'):
            with self.subTest(target=target):
                self.assertEqual(decide('GET', f'{base}/{target}'), 400)

    def test_capability_sync_writes_only_forwarded_for_owner(self):
        guest_routes = {mode: routes.share_routes_for(SID, mode) for mode in ('view', 'chat')}
        for method, target, max_body in CAPABILITY_SYNC_WRITES:
            with self.subTest(target=target):
                self.assertOnly(method, target, 'application/json', max_body)
                self.assertEqual(decide(method, target, 'text/plain', 2), 415)
                self.assertEqual(decide(method, target, body_length=2), 415)
                self.assertEqual(decide(method, target, 'application/json', max_body + 1), 413)
                self.assertNoQuery(method, target, 'application/json', 2)
                for mode, table in guest_routes.items():
                    self.assertIsNone(routes.find_route(method, target, table), mode)

    def test_external_approvals_and_human_events_whitelist(self):
        self.assertEqual(decide('POST', '/api/approvals', 'application/json', 100), 200)
        self.assertEqual(decide('GET', S + '/human-inputs?after_event_id=hin_000000000001&limit=20'), 200)
        self.assertEqual(decide('GET', '/api/approvals?state=decided'), 200)
        for mode in ('view', 'chat'):
            table = routes.share_routes_for(SID, mode)
            for method, target in [('POST', '/api/approvals'), ('GET', S + '/human-inputs')]:
                self.assertIsNone(routes.find_route(method, target, table))

    def test_row_get_summary(self):
        self.assertOnly('GET', '/api/summary')
        self.assertNoQuery('GET', '/api/summary')

    def test_rows_extension_panels_only_forwarded_for_owner(self):
        base = '/api/extensions/panels'
        cases = [('GET', base, None, 0), ('GET', base + '/ext-1/page', None, 0),
                 ('POST', base + '/ext-1/rpc', 'application/json', 512 * 1024)]
        for method, target, content_type, length in cases:
            with self.subTest(target=target):
                self.assertOnly(method, target, content_type, length)
                self.assertNoQuery(method, target, content_type, length)
                headers = [('content-type', content_type)] if content_type else []
                for mode in ('view', 'chat'):
                    decision = routes.check_request(
                        method, target, headers, length, {}, routes.share_routes_for(SID, mode)
                    )
                    self.assertFalse(decision.allowed, mode)
        rpc = base + '/ext-1/rpc'
        self.assertEqual(decide('POST', rpc, 'application/json', 512 * 1024 + 1), 413)
        self.assertEqual(decide('POST', rpc, 'text/plain', 2), 415)
        for extension_id in ('_bad', 'a' * 65):
            self.assertEqual(decide('GET', f'{base}/{extension_id}/page'), 403)

    def test_row_get_sessions(self):
        self.assertOnly('GET', '/api/sessions')
        self.assertNoQuery('GET', '/api/sessions')
        self.assertEqual(decide('GET', '/api/sessions?detail=slim&group_id=group-1'
                                '&source_kind=feishu_group&topic_limit=20&include_archived=false'), 200)
        self.assertEqual(decide('GET', '/api/sessions?include_archived=0&since_rev=r0123456789abcdef0123'), 200)
        self.assertEqual(decide('GET', '/api/sessions?since_rev=bad%20rev'), 400)
        self.assertEqual(decide('GET', '/api/sessions', body_length=1), 400)

    def test_row_get_session_search(self):
        path = '/api/sessions/search'
        target = path + '?q=%E6%B6%88%E6%81%AF&limit=20&include_archived=1'
        self.assertOnly('GET', target)
        self.assertEqual(decide('GET', path + '?q=C%2B%2B+R%26D'), 200)
        for query in ('q=', 'q=+%20', 'q=%bad%', 'q=%FF', 'q=x%00y', 'q=x%0Dy', 'q=x%0Ay',
                      'q=' + 'x' * 201, 'q=' + '%61' * 334, 'q=x&q=y', 'q=x&limit=no',
                      'q=x&include_archived=yes', 'q=x&unknown=1'):
            with self.subTest(query=query):
                self.assertEqual(decide('GET', path + '?' + query), 400)
        for mode in ('view', 'chat'):
            scope = mock.Mock(session_id=SID, mode=mode)
            decision = routes.check_share_request('GET', target, [], 0, scope)
            self.assertEqual((decision.allowed, decision.status), (False, 403))

    def test_row_get_events(self):
        self.assertOnly('GET', '/api/events')
        self.assertNoQuery('GET', '/api/events')

    def test_row_get_models(self):
        self.assertOnly('GET', '/api/models')
        self.assertNoQuery('GET', '/api/models')

    def test_row_get_projects(self):
        for host in ('claude', 'antigravity'):
            self.assertOnly('GET', '/api/projects?host=' + host)
        self.assertEqual(decide('GET', '/api/projects'), 200)
        for bad in ('?host=codex', '?host=', '?host=claude&host=claude', '?host=claude&x=1', '?hosts=claude'):
            self.assertEqual(decide('GET', '/api/projects' + bad), 400, bad)

    def test_row_get_folders(self):
        self.assertOnly('GET', '/api/folders?path=%2FUsers%2Fme%2FMy%20Dir')
        self.assertEqual(decide('GET', '/api/folders?path=/Users/me/project'), 200)
        self.assertEqual(decide('GET', '/api/folders?path=%E4%B8%AD%E6%96%87'), 400)       # not absolute
        self.assertEqual(decide('GET', '/api/folders'), 200)
        for bad in ('?path=relative', '?path=%2Fa%00', '?path=%ZZ', '?path=%2F&path=%2F', '?depth=1', '?path=%FF'):
            self.assertEqual(decide('GET', '/api/folders' + bad), 400, bad)

    def test_row_get_usage_limits(self):
        self.assertOnly('GET', '/api/usage-limits')
        self.assertNoQuery('GET', '/api/usage-limits')

    def test_row_get_aiden_usage_limits(self):
        self.assertOnly('GET', '/api/aiden-usage-limits')
        self.assertEqual(decide('GET', '/api/aiden-usage-limits?refresh=1'), 200)
        for bad in ('?refresh=0', '?refresh=1&refresh=1', '?force=1'):
            self.assertEqual(decide('GET', '/api/aiden-usage-limits' + bad), 400, bad)

    def test_row_get_quota_usage(self):
        path = '/api/quota-usage'
        self.assertOnly('GET', path)
        self.assertEqual(decide('GET', path + '?host=antigravity&window=5h&model=Gemini+%28Preview%29&refresh=1'), 200)
        self.assertEqual(decide('GET', path + '?host=codex&window=24h&model=gemini-4-neon&refresh=0'), 200)
        for bad in ('?host=trae', '?window=1h', '?model=%00', '?model=%FF', '?model=%XX', '?refresh=2',
                    '?model=x&model=y', '?other=1'):
            self.assertEqual(decide('GET', path + bad), 400, bad)

    def test_row_get_claude_usage_limits(self):
        self.assertOnly('GET', '/api/claude-usage-limits')
        self.assertEqual(decide('GET', '/api/claude-usage-limits?refresh=1'), 200)
        for bad in ('?refresh=0', '?refresh=1&refresh=1', '?force=1'):
            self.assertEqual(decide('GET', '/api/claude-usage-limits' + bad), 400, bad)

    def test_row_get_antigravity_usage_limits(self):
        self.assertOnly('GET', '/api/antigravity-usage-limits')
        self.assertEqual(decide('GET', '/api/antigravity-usage-limits?refresh=1'), 200)
        for bad in ('?refresh=0', '?refresh=1&refresh=1', '?force=1'):
            self.assertEqual(decide('GET', '/api/antigravity-usage-limits' + bad), 400, bad)

    def test_row_get_antigravity_transport(self):
        self.assertEqual(decide('GET', '/api/antigravity-transport'), 200)
        self.assertNoQuery('GET', '/api/antigravity-transport')

    def test_row_team_aiden_gemini_retired(self):
        for method in ('GET', 'POST'):
            self.assertEqual(decide(method, '/api/teams/aiden-gemini', 'application/json', 15, settings=True), 403)

    def test_row_get_session_team_trace(self):
        path = S + '/team/trace'
        self.assertOnly('GET', path)
        self.assertEqual(decide('GET', path + '?handoff_id=ho_0123456789abcdef'), 200)
        self.assertEqual(decide('GET', path + '?max_runs=10'), 200)
        self.assertEqual(decide('GET', path + '?handoff_id=ho_0123456789abcdef&max_runs=10'), 200)
        self.assertEqual(decide('POST', path, 'application/json', 2), 403)
        for bad in ('?handoff_id=../x', '?handoff_id=ab', '?handoff_id=' + 'a' * 65,
                    '?max_runs=0', '?max_runs=-1', '?max_runs=abc', '?unknown=1',
                    '?handoff_id=ho_0123&handoff_id=ho_4567'):
            self.assertEqual(decide('GET', path + bad), 400, bad)
        for mode in ('view', 'chat'):
            scope = mock.Mock(session_id=SID, mode=mode)
            decision = routes.check_share_request('GET', path, [], 0, scope)
            self.assertEqual((decision.allowed, decision.status), (False, 403))

    def test_row_get_teams_effectiveness(self):
        path = '/api/teams/effectiveness'
        self.assertOnly('GET', path)
        self.assertEqual(decide('GET', path + '?window_days=7'), 200)
        self.assertEqual(decide('GET', path + '?split_at=1700000000'), 200)
        self.assertEqual(decide('GET', path + '?split_at=1700000000.5&preset=tiered-dev&window_days=14'), 200)
        self.assertEqual(decide('POST', path, 'application/json', 2), 403)
        for bad in ('?window_days=0', '?window_days=-7', '?split_at=abc', '?split_at=1.2.3',
                    '?preset=../bad', '?preset=' + 'a' * 65, '?unknown=1', '?window_days=7&window_days=14'):
            self.assertEqual(decide('GET', path + bad), 400, bad)
        for mode in ('view', 'chat'):
            scope = mock.Mock(session_id=SID, mode=mode)
            decision = routes.check_share_request('GET', path, [], 0, scope)
            self.assertEqual((decision.allowed, decision.status), (False, 403))

    def test_row_get_antigravity_launch(self):
        self.assertOnly('GET', '/api/antigravity-launch/' + SID)
        self.assertEqual(decide('GET', '/api/antigravity-launch/' + SID.upper()), 403)
        self.assertEqual(decide('GET', '/api/antigravity-launch/not-a-uuid'), 403)
        self.assertNoQuery('GET', '/api/antigravity-launch/' + SID)

    def test_row_get_host_icons(self):
        for app in ('codex', 'claude', 'antigravity'):
            self.assertOnly('GET', '/api/host-icons/%s.png' % app)
        self.assertEqual(decide('GET', '/api/host-icons/trae.png'), 403)
        self.assertEqual(decide('GET', '/api/host-icons/codexXpng'), 403)

    def test_row_get_permissions(self):
        self.assertOnly('GET', '/api/permissions')
        self.assertNoQuery('GET', '/api/permissions')

    def test_row_put_permissions_needs_global_settings_switch(self):
        target = '/api/permissions'
        self.assertEqual(decide('PUT', target, 'application/json', 20), 403)                  # default off
        self.assertEqual(decide('PUT', target, 'application/json', 16 * 1024, settings=True), 200)
        self.assertEqual(decide('PUT', target, 'application/json', 16 * 1024 + 1, settings=True), 413)
        self.assertEqual(decide('PUT', target, 'text/plain', 20, settings=True), 415)
        self.assertEqual(decide('POST', target, 'application/json', 20, settings=True), 403)
        self.assertEqual(decide('PUT', target + '?x=1', 'application/json', 20, settings=True), 400)

    def test_row_approvals_routes(self):
        ticket_id = 'apr_' + '0123456789abcdef' * 2
        self.assertEqual(decide('GET', '/api/approvals'), 200)
        self.assertEqual(decide('POST', '/api/approvals', 'application/json', 32768), 200)
        self.assertEqual(decide('POST', '/api/approvals', 'application/json', 32769), 413)
        self.assertEqual(decide('POST', '/api/approvals', 'text/plain', 10), 415)
        self.assertNoQuery('POST', '/api/approvals', 'application/json', 10)
        self.assertEqual(decide('GET', '/api/approvals?session_id=' + SID), 200)
        self.assertEqual(decide('GET', '/api/approvals?state=pending'), 200)
        self.assertEqual(decide('GET', '/api/approvals?session_id=%s&state=pending,approved' % SID), 200)
        self.assertEqual(decide('GET', '/api/approvals?session_id=%s&state=pending%%2Capproved' % SID), 200)
        self.assertEqual(decide('GET', '/api/approvals?state=pending%2cdenied%2Cexpired'), 200)
        for bad in ('?session_id=bad', '?state=unknown', '?state=pending,', '?state=pending%2C',
                    '?state=%2Cpending', '?state=pending%2Cunknown', '?state=pending&state=denied', '?limit=5'):
            self.assertEqual(decide('GET', '/api/approvals' + bad), 400, bad)
        self.assertOnly('GET', '/api/approvals/' + ticket_id)
        self.assertNoQuery('GET', '/api/approvals/' + ticket_id)
        for bad_id in ('not_apr', 'apr_1234', 'apr_' + 'G' * 32, 'apr_' + '0' * 33):
            self.assertEqual(decide('GET', '/api/approvals/' + bad_id), 403, bad_id)
            self.assertEqual(decide('POST', '/api/approvals/%s/decide' % bad_id, 'application/json', 10), 403, bad_id)
        decide_path = '/api/approvals/%s/decide' % ticket_id
        self.assertOnly('POST', decide_path, 'application/json', 8 * 1024)
        self.assertEqual(decide('POST', decide_path, 'application/json', 8 * 1024 + 1), 413)
        self.assertEqual(decide('POST', decide_path, 'text/plain', 10), 415)
        self.assertNoQuery('POST', decide_path, 'application/json', 10)

    def test_row_share_owner_routes(self):
        share_id = 'B' * 22
        self.assertOnly('GET', '/api/shares')
        self.assertEqual(decide('GET', '/api/shares?session_id=' + SID), 200)
        self.assertEqual(decide('GET', '/api/shares?session_id=%s&include_inactive=1' % SID), 200)
        for bad in ('?session_id=bad', '?include_inactive=maybe', '?extra=1'):
            self.assertEqual(decide('GET', '/api/shares' + bad), 400, bad)
        create_path = S + '/shares'
        self.assertOnly('POST', create_path, 'application/json', 4 * 1024)
        self.assertEqual(decide('POST', create_path, 'application/json', 4 * 1024 + 1), 413)
        self.assertEqual(decide('POST', create_path, 'text/plain', 10), 415)
        revoke_path = '/api/shares/%s/revoke' % share_id
        self.assertOnly('POST', revoke_path, 'application/json', 1024)
        self.assertEqual(decide('POST', revoke_path, 'application/json', 1025), 413)
        self.assertEqual(decide('POST', '/api/shares/too-short/revoke', 'application/json', 2), 403)
        self.assertEqual(decide('GET', '/api/share/session'), 403)

    def test_row_remote_pairing_confirmation_routes(self):
        attempt = '0123456789abcdef'
        self.assertOnly('GET', '/api/remote/pairing/requests')
        self.assertNoQuery('GET', '/api/remote/pairing/requests')
        for action in ('confirm', 'reject'):
            target = '/api/remote/pairing/requests/%s/%s' % (attempt, action)
            self.assertOnly('POST', target, 'application/json', 1024)
            self.assertEqual(decide('POST', target, 'application/json', 0), 200)
            self.assertEqual(decide('POST', target, 'application/json', 1025), 413)
            self.assertEqual(decide('POST', target, 'text/plain', 2), 415)
            self.assertNoQuery('POST', target, 'application/json', 2)
            for bad_attempt in ('short', '0123456789ABCDEF', '0123456789abcdef0', 'not-hex-attempt1'):
                self.assertEqual(
                    decide('POST', '/api/remote/pairing/requests/%s/%s' % (bad_attempt, action),
                           'application/json', 2),
                    403,
                    (bad_attempt, action),
                )

    def test_row_get_session_file_and_file_raw(self):
        self.assertOnly('GET', S + '/file?path=docs%2Ffoo.md')
        self.assertEqual(decide('GET', S + '/file?path=file%3A%2F%2F%2FUsers%2Fme%2Fapp.py%23L10-L20'), 200)
        self.assertEqual(decide('GET', S + '/file?path=file%3A%2F%2F%7E%2Fv2rayN-jp-configs%2Fa.json%23L1'), 200)
        self.assertEqual(decide('GET', S + '/file?path=foo.py:10&base=%2FUsers%2Fme%2Fproj'), 200)
        self.assertEqual(decide('GET', S + '/file?path=a.json&base=%7E%2Fv2rayN-jp-configs'), 200)
        self.assertEqual(decide('GET', S + '/file?path=a.json&base=%7E'), 200)
        self.assertEqual(decide('GET', S + '/file?path=a.json&base=%7E%2F'), 200)
        for bad in ('?path=%2Fa%00b', '?path=a%00', '?path=%20%20', '?path=%ZZ', '?path=%FF',
                    '?path=a.md&base=relative', '?path=a.md&base=%7Eother%2Fdir', '?path=a.md&base=%2Fdir%00',
                    '?path=a.md&base=%7E%2Fdir%0d%0a', '?path=a.md&download=1',
                    '?path=a.md&path=b.md'):
            self.assertEqual(decide('GET', S + '/file' + bad), 400, bad)
        self.assertOnly('GET', S + '/file-raw?path=docs%2Fshot.png')
        for dl in ('1', 'true', 'yes'):
            self.assertEqual(decide('GET', S + '/file-raw?path=docs%2Fshot.png&base=%2FUsers%2Fme&download=' + dl), 200)
            self.assertEqual(decide('GET', S + '/file-raw?path=a.png&base=%7E%2Fv2rayN-jp-configs&download=' + dl), 200)
        for bad in ('?path=%00', '?path=a.png&download=0', '?path=a.png&download=2', '?path=a.png&base=rel',
                    '?path=a.png&base=%7Eother', '?path=a.png&extra=1'):
            self.assertEqual(decide('GET', S + '/file-raw' + bad), 400, bad)
        # /api/folders keeps strict _absolute_path (does not accept ~/)
        self.assertEqual(decide('GET', '/api/folders?path=%7E%2Fv2rayN-jp-configs'), 400)

    def test_row_get_messages(self):
        from tatai.core.nodes import ALLOWED_MESSAGE_QUERY_KEYS

        self.assertOnly('GET', S + '/messages')
        route = routes.find_route('GET', S + '/messages')
        self.assertIsNotNone(route)
        self.assertEqual(frozenset(route.params.keys()), ALLOWED_MESSAGE_QUERY_KEYS |
                         {'ws', 'max_delta', 'tail_fallback', 'before', 'limit'})
        self.assertEqual(decide('GET', S + '/messages?since=0'), 200)
        self.assertEqual(decide('GET', S + '/messages?since=42'), 200)
        self.assertEqual(decide('GET', S + '/messages?since=42&rev=17&stamp=12345%3Acompleted'), 200)
        self.assertEqual(decide('GET', S + '/messages?since=42&rev=17&stamp=123+456:running:o9'), 200)
        self.assertEqual(decide('GET', S + '/messages?since=42&rev=17&stamp=12345%3Acompleted&pv=2'), 200)
        for flag in ('include_meta', 'final_only', 'resolve_alias'):
            for ok_val in ('0', '1', 'true', 'false'):
                self.assertEqual(decide('GET', f'{S}/messages?{flag}={ok_val}'), 200, (flag, ok_val))
            for bad_val in ('2', 'yes', 'TRUE', 'False', '', '1&' + flag + '=0'):
                self.assertEqual(decide('GET', f'{S}/messages?{flag}={bad_val}'), 400, (flag, bad_val))
        for ok_tail in ('0', '1', '200'):
            self.assertEqual(decide('GET', f'{S}/messages?tail={ok_tail}'), 200, ok_tail)
        self.assertEqual(
            decide('GET', S + '/messages?since=0&rev=3&stamp=123%3Arunning&pv=2&include_meta=1&final_only=true&resolve_alias=false&tail=25'),
            200,
        )
        for bad in ('?since=-1', '?since=a', '?since=', '?since=1&since=2', '?limit=0', '?since=1&rev=-2',
                    '?since=1&rev=abc', '?since=1&pv=abc', '?since=1&pv=-1', '?since=1&pv=', '?since=1&pv=1&pv=2',
                    '?tail=-1', '?tail=abc', '?tail=1.5', '?tail=', '?tail=1&tail=2'):
            self.assertEqual(decide('GET', S + '/messages' + bad), 400, bad)

    def test_message_window_query_whitelist(self):
        for query in ('tail=40&pv=3', 'before=80&limit=40&pv=3',
                      'since=100&ws=60&max_delta=80&tail_fallback=40&pv=3',
                      'before=0&ws=0', 'limit=01'):
            self.assertEqual(decide('GET', S + '/messages?' + query), 200, query)
        for key in ('ws', 'max_delta', 'tail_fallback', 'before', 'limit'):
            for value in ('', '-1', '1.2', 'abc', '1&' + key + '=2'):
                query = key + '=' + value
                self.assertEqual(decide('GET', S + '/messages?' + query), 400, query)
        for key in ('max_delta', 'tail_fallback', 'limit'):
            self.assertEqual(decide('GET', S + '/messages?' + key + '=0'), 400)

    def test_row_get_archive_binding(self):
        target = S + '/archive-binding'
        self.assertOnly('GET', target)
        self.assertNoQuery('GET', target)
        self.assertEqual(decide('GET', '/api/sessions/not-a-uuid/archive-binding'), 403)

    def test_row_ui_preferences(self):
        self.assertEqual(decide('GET', '/api/ui-preferences'), 200)
        self.assertNoQuery('GET', '/api/ui-preferences')
        self.assertEqual(decide('POST', '/api/ui-preferences', 'application/json', 256), 200)
        self.assertEqual(decide('POST', '/api/ui-preferences', 'application/json', 16 * 1024), 200)
        self.assertEqual(decide('POST', '/api/ui-preferences', 'application/json', 384 * 1024 + 1), 413)
        self.assertEqual(decide('POST', '/api/ui-preferences', 'application/json', 384 * 1024), 200)
        self.assertEqual(decide('PUT', '/api/ui-preferences', 'application/json', 64), 403)

    def test_worktree_routes(self):
        session_worktree = f'/api/sessions/{SID}/worktree'
        for path in ('/api/worktrees', session_worktree + '/status'):
            self.assertOnly('GET', path)
            self.assertNoQuery('GET', path)

        diff = session_worktree + '/diff'
        self.assertOnly('GET', diff)
        self.assertEqual(decide('GET', diff + '?file=src%2F%E8%AF%B4%E6%98%8E+file.txt'), 200)
        for query in (
            'file=', 'file=%2Fetc%2Fhosts', 'file=src%2F%2e%2e%2Ffile', 'file=src%5Cfile',
            'file=bad%00name', 'file=bad%0Dname', 'file=bad%0Aname', 'file=%GG', 'file=%FF',
            'file=a&file=b', 'path=a',
        ):
            self.assertEqual(decide('GET', diff + '?' + query), 400, query)

        for path in (
            '/api/worktrees/preflight', '/api/worktrees/preference',
            *(session_worktree + '/' + operation for operation in
              ('merge-preview', 'merge', 'resolve-conflict', 'skip-integration', 'integrator-deploy',
               'integrator-troubleshoot', 'integrator-dismiss-blocker', 'integrator-cancel-queue',
               'remove', 'wait-promote', 'wait-cancel')),
        ):
            self.assertOnly('POST', path, 'application/json', 16 * 1024)
            self.assertNoQuery('POST', path, 'application/json', 2)
            self.assertEqual(decide('POST', path, 'application/json', 16 * 1024 + 1), 413)
            self.assertEqual(decide('POST', path, 'text/plain', 2), 415)

    def test_worktree_settings_require_paired_device_and_global_capability(self):
        global_path = '/api/worktrees/settings'
        session_path = S + '/worktree/settings'
        payload_size = len(b'{"auto_commit_main_after_deploy":false}')
        self.assertEqual(decide('POST', global_path, 'application/json', payload_size), 403)
        self.assertEqual(decide('POST', global_path, 'application/json', payload_size, settings=True), 200)
        self.assertEqual(decide('POST', global_path, 'application/json', 1024, settings=True), 200)
        self.assertOnly('POST', session_path, 'application/json', 1024)
        for path in (global_path, session_path):
            self.assertEqual(decide('POST', path, 'application/json', 1025, settings=True), 413)
            self.assertEqual(decide('POST', path, 'text/plain', 32, settings=True), 415)
            self.assertEqual(decide('POST', path + '?extra=1', 'application/json', 32, settings=True), 400)
            self.assertEqual(decide('DELETE', path, 'application/json', 32, settings=True), 403)
            for mode in ('view', 'chat'):
                decision = routes.check_share_request(
                    'POST', path, [('content-type', 'application/json')], payload_size,
                    mock.Mock(session_id=SID, mode=mode),
                )
                self.assertEqual((decision.allowed, decision.status), (False, 403), (path, mode))

    def test_row_get_images(self):
        self.assertOnly('GET', S + '/images/3/0')
        for bad in ('/images/a/0', '/images/1', '/images/1/2/3', '/images/-1/2'):
            self.assertEqual(decide('GET', S + bad), 403, bad)
        self.assertNoQuery('GET', S + '/images/3/0')

    def test_row_get_uploads(self):
        name = 'Ab3_-' * 4 + 'Zz09'
        for ext in ('jpg', 'png', 'webp', 'gif', 'mp4', 'mov', 'webm', 'm4v', 'poster.jpg'):
            self.assertOnly('GET', '%s/uploads/%s.%s' % (S, name, ext))
        for bad in (name + '.meta.json', name + '.frames.jpg', name + '.posterXjpg', name + '.svg', name[:-1] + '.png', name + 'x.png', name[:-1] + '!.png'):
            self.assertEqual(decide('GET', '%s/uploads/%s' % (S, bad)), 403, bad)

    def test_row_get_followup_questions_confirmation(self):
        for suffix in ('/followup', '/questions', '/confirmation'):    # also POST / PUT targets, checked in their rows
            self.assertEqual(decide('GET', S + suffix), 200)
            self.assertNoQuery('GET', S + suffix)
        self.assertEqual(decide('PUT', S + '/followup', 'application/json', 10), 403)
        self.assertEqual(decide('POST', S + '/confirmation', 'application/json', 10), 403)

    def test_row_post_threads(self):
        self.assertOnly('POST', '/api/threads', 'application/json', 100)
        self.assertEqual(decide('POST', '/api/threads', 'application/json; charset=utf-8', 256 * 1024), 200)
        self.assertEqual(decide('POST', '/api/threads', 'application/json', 256 * 1024 + 1), 413)
        self.assertEqual(decide('POST', '/api/threads', 'text/plain', 10), 415)
        self.assertEqual(decide('POST', '/api/threads', None, 10), 415)
        self.assertNoQuery('POST', '/api/threads', 'application/json', 10)

    def test_row_post_antigravity_transport_needs_the_global_settings_switch(self):
        target = '/api/antigravity-transport'
        self.assertEqual(decide('POST', target, 'application/json', 20), 403)               # default off
        self.assertEqual(decide('POST', target, 'application/json', 20, settings=True), 200)
        self.assertEqual(decide('POST', target, 'application/json', 1025, settings=True), 413)
        self.assertEqual(decide('POST', target, 'text/plain', 20, settings=True), 415)
        self.assertEqual(decide('PUT', target, 'application/json', 20, settings=True), 403)
        self.assertEqual(decide('GET', target, settings=False), 200)                       # reading is fine

    def test_row_post_followup(self):
        self.assertEqual(decide('POST', S + '/followup', 'application/json', 256 * 1024), 200)
        self.assertEqual(decide('POST', S + '/followup', 'application/json', 256 * 1024 + 1), 413)
        self.assertEqual(decide('POST', S + '/followup', 'image/png', 10), 415)

    def test_row_post_questions(self):
        self.assertEqual(decide('POST', S + '/questions', 'application/json', 32 * 1024), 200)
        self.assertEqual(decide('POST', S + '/questions', 'application/json', 32 * 1024 + 1), 413)

    def test_row_post_approval(self):
        self.assertOnly('POST', S + '/approval', 'application/json', 1024)
        self.assertEqual(decide('POST', S + '/approval', 'application/json', 1025), 413)

    def test_row_post_small_session_actions(self):
        for suffix in ('/interrupt', '/confirmation/resolve', '/read', '/archive', '/pin', '/title'):
            self.assertOnly('POST', S + suffix, 'application/json', 1024)
            self.assertEqual(decide('POST', S + suffix, 'application/json', 1025), 413, suffix)
            self.assertEqual(decide('POST', S + suffix, 'text/json', 2), 415, suffix)

    def test_peer_upload_proxy_has_extended_timeout(self):
        from tatai.web.handlers.peers import PeerHandlers
        from types import SimpleNamespace
        cases = [
                ('POST', S + '/uploads', 180.0), ('GET', S + '/messages', 25.0),
                ('POST', '/api/extensions/panels/demo/rpc', 120.0)]
        media_path = S + '/uploads/' + 'a' * 24
        cases.extend(('GET', media_path + '.' + ext, 180.0) for ext in ('mp4', 'mov', 'webm', 'm4v'))
        cases.extend(('GET', media_path + '.' + ext, 25.0) for ext in ('png', 'poster.jpg'))
        for method, path, timeout in cases:
            with self.subTest(method=method, path=path):
                handler = mock.Mock()
                handler.path = path
                handler.headers = {'Content-Length': '0'}
                handler.current_principal.return_value = SimpleNamespace(authenticated=True, kind='browser')
                hub = handler.server.peer_hub.return_value
                hub.proxy_http.return_value = (200, [], b'')
                PeerHandlers.handle_peer_proxy(handler, method, 'node', path)
                self.assertEqual(hub.proxy_http.call_args.kwargs['timeout'], timeout)

    def test_row_post_uploads(self):
        for target in (S + '/uploads', '/api/drafts/%s/uploads' % SID):
            for kind in ('jpeg', 'png', 'webp', 'gif', 'heic', 'heif'):
                self.assertEqual(decide('POST', target, 'image/' + kind, 8 * 1024 * 1024), 200, (target, kind))
            for kind in routes.IMAGE_TYPES:
                self.assertEqual(decide('POST', target, kind, 8 * 1024 * 1024 + 1), 413)
            for kind in routes.VIDEO_TYPES:
                self.assertEqual(decide('POST', target, kind, 64 * 1024 * 1024), 200)
                self.assertEqual(decide('POST', target, kind + '; charset=binary', 64 * 1024 * 1024), 200)
                self.assertEqual(decide('POST', target, kind, 64 * 1024 * 1024 + 1), 413)
            for kind in ('video/avi', 'application/octet-stream', 'image/svg+xml'):
                self.assertEqual(decide('POST', target, kind, 1), 415)
            for bad in ('image/svg+xml', 'application/json', None):
                self.assertEqual(decide('POST', target, bad, 10), 415, bad)
            self.assertEqual(decide('PUT', target, 'image/png', 10), 403)
            self.assertNoQuery('POST', target, 'image/png', 10)

    def test_row_put_confirmation(self):
        self.assertEqual(decide('PUT', S + '/confirmation', 'application/json', 1024), 200)
        self.assertEqual(decide('PUT', S + '/confirmation', 'application/json', 1025), 413)
        self.assertEqual(decide('PUT', S + '/confirmation', 'text/plain', 10), 415)

    def test_row_put_permission(self):
        self.assertOnly('PUT', S + '/permission', 'application/json', 1024)
        self.assertEqual(decide('PUT', S + '/permission', 'application/json', 1025), 413)
        self.assertEqual(decide('PUT', S + '/permission', 'text/plain', 10), 415)
        self.assertNoQuery('PUT', S + '/permission', 'application/json', 10)

    def test_explicitly_not_forwarded(self):
        """11.3: /, /tasks/*, /assets/*, /health, /auth/*, /api/hosts, /api/hook, /internal/*, /api/claude-launch/*, admin /api/remote/*, every HEAD."""
        dev_id = 'A' * 43
        for target in ('/', '/tasks/' + SID, '/tasks/x/y', '/assets/vendor/app.js', '/assets/dashboard.html',
                       '/health', '/health?scope=runtime', '/auth/bootstrap', '/auth/bootstrap?ticket=abc',
                       '/api/hosts', '/api/hosts?probe=0', '/api/hook', '/internal/feishu', '/internal/x/y',
                       '/internal/service/activity', '/internal/auth/bootstrap-ticket',
                       '/api/claude-launch/' + SID,
                       '/api/remote/status', '/api/remote/settings',
                       '/api/remote/pairing', '/api/remote/pairing/cancel', '/api/remote/devices',
                       '/api/remote/devices/%s/rename' % dev_id, '/api/remote/devices/%s/revoke' % dev_id,
                       '/api/remote/identity/reset', '/api/remote/reconnect'):
            for method in ('GET', 'POST', 'PUT', 'HEAD'):
                self.assertEqual(decide(method, target, 'application/json', 1 if method != 'GET' else 0), 403,
                                 (method, target))
        self.assertEqual(decide('PUT', '/api/permissions', 'application/json', 10), 403)
        for target in ('/api/sessions', '/api/events', S + '/messages', '/api/host-icons/codex.png'):
            self.assertEqual(decide('HEAD', target), 403)
        self.assertEqual(decide('DELETE', '/api/sessions'), 403)
        self.assertEqual(decide('GET', '/api/unknown'), 403)
        self.assertEqual(decide('GET', '/api/sessions/'), 403)

    def test_paths_are_matched_as_received(self):
        for target in ('//api/sessions', '/api//sessions', '/api/./sessions', '/api/../api/sessions',
                       '/api/sessions/.', '/api/sessions/..', '/api/%73essions', '/api\\sessions',
                       '/api/sessions/%s/messages%%3F' % SID, '/api/sessions;x', '/api/sessions/' + SID + '/read#x'):
            self.assertEqual(decide('GET', target), 403, target)

    def test_human_inputs_whitelist_and_share_isolation(self):
        target = '/api/sessions/' + SID + '/human-inputs'
        self.assertOnly('GET', target)
        self.assertEqual(decide('GET', target + '?after_event_id=hin_1234&limit=200'), 200)
        for query in ('?after_event_id=x', '?after_event_id=bad%20cursor', '?limit=-1', '?unknown=1', '?limit=1&limit=2'):
            self.assertEqual(decide('GET', target + query), 400)
        for mode in ('read', 'interact'):
            self.assertFalse(any(r.method == 'GET' and re.fullmatch(r.pattern, target) for r in routes.share_routes_for(SID, mode)))
            self.assertFalse(any(r.method == 'POST' and re.fullmatch(r.pattern, '/api/approvals') for r in routes.share_routes_for(SID, mode)))

    def test_folder_browse_switch(self):
        self.assertEqual(decide('GET', '/api/folders', folders=False), 403)
        self.assertEqual(decide('GET', '/api/folders?path=%2F', folders=False), 403)
        self.assertEqual(routes.CAPABILITY_DEFAULTS, {routes.FOLDER_BROWSE: True, routes.GLOBAL_SETTINGS: False})
        self.assertEqual(routes.check_request('GET', '/api/folders', [], 0, {}).allowed, True)
        self.assertEqual(routes.check_request('POST', '/api/antigravity-transport',
                                              [('content-type', 'application/json')], 2, {}).allowed, False)

    def test_route_table_is_exactly_the_specification(self):
        """Any change to the data must be deliberate: update the specification, this list and the row tests."""
        table = [(r.method, r.pattern, tuple(sorted(r.params)), r.body, r.max_body, r.capability)
                 for r in routes.ROUTES]
        u, s = routes.UUID, '/api/sessions/' + routes.UUID
        a, t, sh = routes.ATTEMPT_ID, routes.TICKET_ID, routes.SHARE_ID
        sched, run = '/api/schedules/' + routes.SCHED_ID, '/api/schedules/runs/' + routes.SRUN_ID
        panel = '/api/extensions/panels/[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
        j, k, m = 'json', 1024, 1024 * 1024
        self.assertEqual(table, [
            ('GET', '/api/capability-sync/status', (), None, 0, None),
            ('GET', '/api/capability-sync/devices', (), None, 0, None),
            ('GET', '/api/capability-sync/assets', (), None, 0, None),
            ('GET', '/api/capability-sync/history', ('limit', 'scope'), None, 0, None),
            *((method, target, (), j, max_body, None)
              for method, target, max_body in CAPABILITY_SYNC_WRITES),
            ('GET', '/api/extensions/panels', (), None, 0, None),
            ('GET', panel + '/page', (), None, 0, None),
            ('POST', panel + '/rpc', (), j, 512 * k, None),
            ('GET', '/api/schedules', ('job_kind', 'root_run_id', 'session_id', 'status'), None, 0, None),
            ('GET', '/api/schedules/runs', ('limit',), None, 0, None),
            ('GET', sched, ('include_script', 'limit'), None, 0, None),
            ('GET', sched + '/runs', ('limit',), None, 0, None),
            ('POST', '/api/schedules', (), j, 256 * k, None),
            ('POST', '/api/schedules/preview', (), j, 16 * k, None),
            ('PUT', sched, (), j, 256 * k, None),
            ('POST', sched + '/delete', (), j, 4 * k, None),
            ('POST', sched + '/pause', (), j, 4 * k, None),
            ('POST', sched + '/resume', (), j, 4 * k, None),
            ('POST', sched + '/extend', (), j, 4 * k, None),
            ('POST', sched + '/run-now', (), j, 4 * k, None),
            ('POST', run + '/cancel', (), j, 4 * k, None),
            ('GET', '/api/summary', (), None, 0, None),
            ('GET', '/api/sessions', ('detail', 'group_id', 'include_archived', 'since_rev', 'source_kind', 'topic_limit'),
             None, 0, None),
            ('GET', '/api/sessions/search', ('include_archived', 'limit', 'q'), None, 0, None),
            ('GET', '/api/events', (), None, 0, None),
            ('GET', '/api/models', (), None, 0, None), ('GET', '/api/projects', ('host',), None, 0, None),
            ('GET', '/api/folders', ('path',), None, 0, routes.FOLDER_BROWSE),
            ('GET', '/api/usage-limits', (), None, 0, None),
            ('GET', '/api/aiden-usage-limits', ('refresh',), None, 0, None),
            ('GET', '/api/quota-usage', ('host', 'model', 'refresh', 'window'), None, 0, None),
            ('GET', '/api/claude-usage-limits', ('refresh',), None, 0, None),
            ('GET', '/api/antigravity-usage-limits', ('refresh',), None, 0, None),
            ('GET', '/api/antigravity-transport', (), None, 0, None),
            ('GET', '/api/antigravity-launch/' + u, (), None, 0, None),
            ('GET', '/api/host-icons/(codex|claude|antigravity)\\.png', (), None, 0, None),
            ('GET', '/api/permissions', (), None, 0, None),
            ('GET', '/api/approvals', ('session_id', 'state'), None, 0, None),
            ('GET', '/api/approvals/' + t, (), None, 0, None),
            ('GET', s + '/human-inputs', ('after_event_id', 'limit'), None, 0, None),
            ('GET', '/api/remote/pairing/requests', (), None, 0, None),
            ('GET', '/api/shares', ('include_inactive', 'session_id'), None, 0, None),
            ('GET', '/api/feishu/status', (), None, 0, None),
            ('GET', '/api/feishu/settings', (), None, 0, None),
            ('GET', '/api/teams/catalog', (), None, 0, None),
            ('GET', '/api/teams/effectiveness', ('preset', 'split_at', 'window_days'), None, 0, None),
            ('GET', '/api/ui-preferences', (), None, 0, None),
            ('GET', '/api/worktrees', (), None, 0, None),
            ('GET', s + '/worktree/status', (), None, 0, None),
            ('GET', s + '/settlement', ('delivery_job_id', 'settle_seconds', 'wait_for_deploy', 'wait_for_watches'), None, 0, None),
            ('GET', s + '/worktree/diff', ('file',), None, 0, None),
            ('GET', s + '/team', (), None, 0, None),
            ('GET', s + '/team/trace', ('handoff_id', 'max_runs'), None, 0, None),
            ('GET', s + '/goals', (), None, 0, None),
            ('GET', s + '/messages', ('before', 'final_only', 'include_meta', 'limit', 'max_delta', 'pv', 'resolve_alias', 'rev', 'since', 'stamp', 'tail', 'tail_fallback', 'ws'), None, 0, None),
            ('GET', s + '/archive-binding', (), None, 0, None),
            ('GET', s + '/images/[0-9]+/[0-9]+', (), None, 0, None),
            ('GET', s + '/uploads/[A-Za-z0-9_-]{24}\\.(?:jpg|png|webp|gif|mp4|mov|webm|m4v|poster\\.jpg)', (), None, 0, None),
            ('GET', s + '/file', ('base', 'path'), None, 0, None),
            ('GET', s + '/file-raw', ('base', 'download', 'path'), None, 0, None),
            ('GET', s + '/followup', (), None, 0, None), ('GET', s + '/questions', (), None, 0, None),
            ('GET', s + '/confirmation', (), None, 0, None),
            ('POST', '/api/threads', (), j, 256 * k, None),
            ('POST', '/api/ui-preferences', (), j, 384 * k, None),
            ('POST', '/api/worktrees/preflight', (), j, 16 * k, None),
            ('POST', '/api/worktrees/preference', (), j, 16 * k, None),
            ('POST', '/api/worktrees/settings', (), j, k, routes.GLOBAL_SETTINGS),
            ('POST', s + '/worktree/merge-preview', (), j, 16 * k, None),
            ('POST', s + '/worktree/merge', (), j, 16 * k, None),
            ('POST', s + '/worktree/resolve-conflict', (), j, 16 * k, None),
            ('POST', s + '/worktree/skip-integration', (), j, 16 * k, None),
            ('POST', s + '/worktree/integrator-deploy', (), j, 16 * k, None),
            ('POST', s + '/worktree/integrator-troubleshoot', (), j, 16 * k, None),
            ('POST', s + '/worktree/integrator-dismiss-blocker', (), j, 16 * k, None),
            ('POST', s + '/worktree/integrator-cancel-queue', (), j, 16 * k, None),
            ('POST', s + '/worktree/remove', (), j, 16 * k, None),
            ('POST', s + '/worktree/wait-promote', (), j, 16 * k, None),
            ('POST', s + '/worktree/wait-cancel', (), j, 16 * k, None),
            ('POST', s + '/worktree/settings', (), j, k, None),
            ('POST', '/api/antigravity-transport', (), j, k, routes.GLOBAL_SETTINGS),
            ('POST', '/api/approvals', (), j, 32 * k, None),
            ('POST', '/api/approvals/' + t + '/decide', (), j, 8 * k, None),
            ('POST', '/api/approvals/' + t + '/sync', (), j, 8 * k, None),
            ('POST', '/api/remote/pairing/requests/' + a + '/confirm', (), j, k, None),
            ('POST', '/api/remote/pairing/requests/' + a + '/reject', (), j, k, None),
            ('POST', s + '/shares', (), j, 4 * k, None),
            ('POST', '/api/shares/' + sh + '/revoke', (), j, k, None),
            ('POST', '/api/feishu/bind-code', (), j, k, None),
            ('POST', '/api/feishu/bind-target', (), j, 4 * k, None),
            ('POST', '/api/feishu/unbind', (), j, k, None),
            ('POST', '/api/feishu/test-token', (), j, 8 * k, None),
            ('POST', '/api/feishu/test-card', (), j, 4 * k, None),
            ('POST', '/api/feishu/reconnect', (), j, k, None),
            ('POST', s + '/followup', (), j, 256 * k, None), ('POST', s + '/questions', (), j, 32 * k, None),
            ('POST', s + '/approval', (), j, k, None), ('POST', s + '/interrupt', (), j, k, None),
            ('POST', s + '/confirmation/resolve', (), j, k, None), ('POST', s + '/read', (), j, k, None),
            ('POST', s + '/viewed', (), j, k, None),
            ('POST', s + '/archive', (), j, k, None), ('POST', s + '/pin', (), j, k, None),
            ('POST', s + '/title', (), j, k, None),
            ('POST', s + '/topic', (), j, 4 * k, None),
            ('POST', s + '/team', (), j, 256 * k, None),
            ('POST', s + '/goals', (), j, 256 * k, None),
            ('POST', s + '/uploads', (), 'media', 64 * m, None),
            ('POST', '/api/drafts/' + u + '/uploads', (), 'media', 64 * m, None),
            ('PUT', '/api/permissions', (), j, 16 * k, routes.GLOBAL_SETTINGS),
            ('PUT', '/api/feishu/settings', (), j, 16 * k, None),
            ('PUT', '/api/teams/catalog', (), j, 256 * k, None),
            ('PUT', s + '/confirmation', (), j, k, None),
            ('PUT', s + '/permission', (), j, k, None),
            ('PUT', s + '/topic', (), j, 4 * k, None),
        ])


# ----- configuration, endpoint, policy ----------------------------------------------------------------------------

@requires_deps
class ConfigTest(unittest.TestCase):
    def test_endpoint_rules(self):
        endpoint = RelayEndpoint('wss://Relay.Example.cn')
        self.assertEqual((endpoint.agent_url, endpoint.relay_host, endpoint.pair_origin),
                         ('wss://relay.example.cn/v1/agent', 'relay.example.cn', 'https://relay.example.cn'))
        subpath = RelayEndpoint('https://jofun.net/tower')
        self.assertEqual((subpath.agent_url, subpath.relay_host, subpath.pair_origin),
                         ('wss://jofun.net/tower/v1/agent', 'jofun.net', 'https://jofun.net/tower'))
        self.assertEqual(RelayEndpoint('wss://relay.example.cn:8443/v1/agent').relay_host, 'relay.example.cn:8443')
        for bad in ('http://relay.example.cn', 'ws://relay.example.cn', 'wss://u:p@relay.example.cn',
                    'wss://relay.example.cn/../bad', 'wss://relay.example.cn?x=1', '', 'relay.example.cn'):
            with self.assertRaises(ValueError, msg=bad):
                RelayEndpoint(bad)
        with self.assertRaises(ValueError):                     # ws:// needs the explicit test switch
            RelayEndpoint('ws://127.0.0.1:9000')
        with self.assertRaises(ValueError):                     # and only on loopback
            RelayEndpoint('ws://10.0.0.1:9000', allow_insecure_loopback=True)
        loop = RelayEndpoint('ws://127.0.0.1:9000', allow_insecure_loopback=True)
        self.assertEqual((loop.secure, loop.pair_origin), (False, 'http://127.0.0.1:9000'))

    def test_tls_contexts_must_verify(self):
        self.assertEqual(verified_context().verify_mode, ssl.CERT_REQUIRED)
        loose = ssl.create_default_context()
        loose.check_hostname = False
        loose.verify_mode = ssl.CERT_NONE
        with self.assertRaises(ValueError):
            verified_context(loose)

    def test_config_validation_and_repr_hide_the_token(self):
        config = RelayConfig(data_dir='/tmp/x', enabled=True, relay_url='wss://relay.example.cn', local_port=8000,
                             connector_token=TOKEN)
        config.validate()
        self.assertNotIn(TOKEN, repr(config))
        self.assertIn('<set>', repr(config))
        for change in ({'local_port': 0}, {'connector_token': 'short'}, {'confirmation_timeout': 0},
                       {'confirmation_timeout': 3601}, {'relay_url': 'http://relay.example.cn'}, {'data_dir': ''},
                       {'agent_name': ''}):
            bad = RelayConfig(**dict(dict(data_dir='/tmp/x', enabled=True, relay_url='wss://relay.example.cn',
                                          local_port=8000, connector_token=TOKEN), **change))
            with self.assertRaises(ValueError, msg=change):
                bad.validate()

    def test_reconnect_policy(self):
        policy = ReconnectPolicy(initial=1, maximum=60, jitter=0.5)
        self.assertEqual([policy.delay(NETWORK, n, 0.0) for n in (1, 2, 3, 7, 8)], [1, 2, 4, 60, 60])
        self.assertEqual(policy.delay(NETWORK, 3, 1.0), 2.0)                # jitter shortens by up to half
        self.assertEqual(policy.delay(REPLACED, 1, 0.0), 60)
        self.assertEqual(policy.delay(REPLACED, 2, 1.0), 180)              # 120 plus jitter: never sooner
        self.assertEqual(policy.delay(REPLACED, 9, 0.0), 900)
        self.assertEqual(policy.delay(RATE_LIMITED, 1, 0.0), 60)
        self.assertEqual(policy.delay(RATE_LIMITED, 5, 0.0), 600)
        self.assertEqual(policy.delay(FATAL, 1, 0.0), 300)
        self.assertEqual([classify(c) for c in (ErrorCode.REPLACED, ErrorCode.RATE_LIMITED,
                                                ErrorCode.AGENT_AUTH_FAILED, ErrorCode.SHUTDOWN, None)],
                         [REPLACED, RATE_LIMITED, FATAL, NETWORK, NETWORK])

    def test_disabled_missing_dependency_and_bad_config(self):
        data_dir = tempfile.mkdtemp(prefix='tatai-status-')
        self.addCleanup(shutil.rmtree, data_dir, True)
        service = RelayService(RelayConfig(data_dir=data_dir))
        self.assertFalse(service.start())
        self.assertEqual(service.status()['state'], 'disabled')
        with self.assertRaises(RelayUnavailable):
            service.create_pairing_link()
        good = dict(data_dir=data_dir, enabled=True, relay_url='wss://relay.example.cn', local_port=8000,
                    connector_token=TOKEN)
        with mock.patch('tatai.remote.service.websockets_available', return_value=False):
            service = RelayService(RelayConfig(**good))
            self.assertFalse(service.start())
        status = service.status()
        self.assertEqual(status['state'], 'unavailable')
        self.assertIn('websockets', status['message'])
        with self.assertRaises(RelayUnavailable) as caught:
            service.list_devices()
        self.assertIn('websockets', str(caught.exception))
        with mock.patch('tatai.remote.backend.available', return_value=False):
            service = RelayService(RelayConfig(**good))
            self.assertFalse(service.start())
        self.assertIn('cryptography', service.status()['message'])
        service = RelayService(RelayConfig(**dict(good, relay_url='ws://relay.example.cn')))
        self.assertFalse(service.start())
        self.assertEqual((service.status()['state'], service.status()['reason']), ('error', 'config'))
        IdentityStore(data_dir).load_or_create()
        os.chmod(IdentityStore(data_dir).path, 0o644)
        service = RelayService(RelayConfig(**good))
        self.assertFalse(service.start())
        status = service.status()
        self.assertEqual((status['state'], status['reason']), ('error', 'storage'))
        self.assertIn('chmod 600', status['message'])


# ----- full flow through the fake relay ---------------------------------------------------------------------------

@requires_deps
class SessionHeartbeatTest(unittest.TestCase):
    def test_downstream_sse_still_probes_and_times_out_only_without_inbound_frames(self):
        from tests.test_relay_protocol import T0, session_pair, transfer

        chunk = b': ping\n\n'
        for reply in (True, False):
            with self.subTest(reply=reply):
                agent, device = session_pair()
                stream = device.open_request('GET', '/api/share/events')
                transfer(device, agent, T0)
                agent.send_response(stream, 200, [('content-type', 'text/event-stream')])
                transfer(agent, device, T0)

                probes, downstream = [], []
                for seconds in range(1, 91 if reply else 61):
                    now = T0 + seconds
                    if seconds % 15 == 0:
                        agent.send_data(stream, chunk)
                        downstream.extend(event.data for event in transfer(agent, device, now))
                    events = agent.tick(now)
                    if not reply and seconds == 60:
                        self.assertEqual(len(events), 1)
                        self.assertIsInstance(events[0], SessionClosed)
                        self.assertEqual(events[0].code, ErrorCode.TIMEOUT)
                        self.assertEqual(transfer(agent, device, now)[0].code, ErrorCode.TIMEOUT)
                        self.assertFalse(agent.is_open)
                        continue

                    self.assertEqual(events, [])
                    self.assertTrue(agent.is_open)
                    transfer(agent, device, now)
                    pongs = device.data_to_send()
                    if pongs:
                        self.assertEqual(len(pongs), 1)
                        probes.append(seconds)
                        if reply:
                            events = agent.receive(pongs[0], now)
                            self.assertIsInstance(events[0], PongReceived)

                self.assertEqual(probes, [20, 40, 60, 80] if reply else [20, 40])
                self.assertEqual(downstream, [chunk] * (6 if reply else 4))


@requires_deps
class RelayPacingTest(unittest.IsolatedAsyncioTestCase):
    async def test_writer_paces_multiple_connections_and_sends_late_controls_first(self):
        from tests.test_relay_protocol import FakeRelay as ProtocolRelay, T0, connect, make_connector, pair, pump

        connector = make_connector(require_confirmation=False)
        relay = ProtocolRelay(connector)
        peers, bulk_streams = {}, {}
        for _ in range(3):
            identity, public_key, _ = pair(relay)
            conn_id, session = connect(relay, identity, public_key)
            peers[conn_id] = session
            bulk_streams[conn_id] = session.open_request('GET', '/api/sessions')
            pump(relay, conn_id, session)
        first_conn = next(iter(peers))
        fast_stream = peers[first_conn].open_request('GET', '/api/events')
        pump(relay, first_conn, peers[first_conn])
        body = b'x' * STREAM_WINDOW
        for conn_id, stream_id in bulk_streams.items():
            connector.respond(conn_id, stream_id, 200)
            connector.send_body(conn_id, stream_id, body, end_stream=True)

        flush_depths = []
        outbox = asyncio.Queue()
        link = RelayLink(RelayEndpoint('ws://127.0.0.1', allow_insecure_loopback=True), lambda: connector,
                         lambda events: None, on_flushed=lambda: flush_depths.append(outbox.qsize()))
        link._outbox = outbox
        link.flush()
        self.assertEqual(outbox.qsize(), 3 + 8)  # initial response heads, plus the shared DATA budget
        initial = outbox.qsize()

        first_send = asyncio.Event()
        unblock = asyncio.Event()
        completed = asyncio.Event()
        data_order, controls = [], []
        received = {conn_id: bytearray() for conn_id in peers}
        sent = 0

        async def send(raw):
            nonlocal sent
            if not sent:
                first_send.set()
                await unblock.wait()
            sent += 1
            message = envelope.parse_envelope(raw)
            if message.type == EnvelopeType.PONG:
                controls.append(('relay pong', sent))
                return
            peer = peers[message.conn_id]
            for event in peer.receive(message.payload, T0):
                if isinstance(event, DataReceived):
                    data_order.append(message.conn_id)
                    received[message.conn_id] += event.data
                elif isinstance(event, PongReceived):
                    controls.append(('session pong', sent))
                elif isinstance(event, ResponseReceived) and event.status == 204:
                    self.assertEqual((message.conn_id, event.stream_id, event.end_stream),
                                     (first_conn, fast_stream, True))
                    controls.append(('fast response', sent))
            if peer.has_pending_frames():
                controls.append(('session ping', sent))
                pump(relay, message.conn_id, peer)
            if all(len(payload) == len(body) for payload in received.values()):
                completed.set()

        writer = asyncio.create_task(link._writer(mock.Mock(send=send), outbox))
        try:
            await asyncio.wait_for(first_send.wait(), 3)
            link.flush()
            self.assertEqual(outbox.qsize(), initial - 1)
            connector.receive(envelope.encode_ping(EnvelopeType.PING, b'12345678'), T0)
            peers[first_conn].ping()
            pump(relay, first_conn, peers[first_conn])
            connector._conns[first_conn].session.ping()
            connector.respond(first_conn, fast_stream, 204, end_stream=True)
            link.flush()
            self.assertEqual(outbox.qsize(), initial - 1 + 4)
            unblock.set()
            await asyncio.wait_for(completed.wait(), 3)
        finally:
            writer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await writer

        self.assertEqual(controls, [(kind, initial + index) for index, kind in enumerate(
            ('relay pong', 'session pong', 'session ping', 'fast response'), start=1,
        )])
        self.assertEqual(data_order[:12], [conn_id for conn_id in peers for _ in range(4)])
        self.assertEqual(received, {conn_id: body for conn_id in peers})
        self.assertGreater(len(flush_depths), 3)
        self.assertLessEqual(max(flush_depths[3:]), 8)
        self.assertFalse(connector.has_pending_data())
        self.assertTrue(outbox.empty())


@requires_deps
class ConnectorFlowTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self).start()
        self.addCleanup(self.h.close)
        self.addCleanup(shutil.rmtree, self.h.data_dir, True)

    def paired_session(self):
        identity, agent_public = self.h.pair()
        return self.h.session(identity, agent_public), identity, agent_public

    def test_pairing_with_confirmation_then_handshake_and_requests(self):
        service = self.h.service
        status = service.status()
        self.assertEqual((status['state'], status['devices'], status['sessions']), ('online', 0, 0))
        self.assertEqual(status['relay_limits']['max_devices'], 5)
        url = service.create_pairing_link()
        self.assertTrue(url.startswith(self.h.relay.url.replace('ws://', 'http://') + '/pair#v=1&a='))
        self.assertEqual(service.current_pairing()['expires_in'] > 590, True)
        identity, agent_public = self.h.pair()
        self.assertIsNone(service.current_pairing())                       # the QR code is used up
        kinds = [kind for kind, _ in self.h.events]
        self.assertIn('pairing_requested', kinds)
        self.assertIn('device_paired', kinds)
        devices = service.list_devices()
        self.assertEqual([(d['name'], d['online']) for d in devices], [('张三的 iPhone', False)])
        self.assertEqual(devices[0]['device_id'], b64url_encode(device_id_for(identity.public_raw)))

        device = self.h.session(identity, agent_public)
        wait_for(lambda: service.list_devices()[0]['online'])
        status, headers, body = device.request('GET', '/api/sessions', [('accept', 'application/json')])
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['seen'], '/api/sessions')
        # Response headers: only the protocol whitelist survives (no Set-Cookie, Location, X-Internal).
        self.assertEqual(set(headers), {'content-type', 'content-length', 'cache-control', 'retry-after'})
        payload = json.dumps({'prompt': SENTINEL}, ensure_ascii=False).encode('utf-8')
        status, _, body = device.request('POST', S + '/followup', [('content-type', 'application/json')], payload)
        self.assertEqual((status, json.loads(body)['sha256']), (200, hashlib.sha256(payload).hexdigest()))
        self.assertEqual(self.h.local.last()['bytes'], len(payload))

    def test_integrator_recovery_actions_forward_body_and_reject_query(self):
        device, _, _ = self.paired_session()
        payload = json.dumps({'prompt': '检查远端权限', 'batch_id': 'blocked-test'}).encode()
        for action in ('integrator-troubleshoot', 'integrator-dismiss-blocker', 'integrator-cancel-queue'):
            path = S + '/worktree/' + action
            status, _, body = device.request('POST', path, [('content-type', 'application/json')], payload)
            self.assertEqual((status, json.loads(body)['sha256']), (200, hashlib.sha256(payload).hexdigest()))
            self.assertEqual(self.h.local.last()['path'], path)
            previous = self.h.local.last()
            status, _, _ = device.request('POST', path + '?batch_id=bad', [('content-type', 'application/json')], b'{}')
            self.assertEqual(status, 400)
            self.assertEqual(self.h.local.last(), previous, 'rejected query must not reach local server')

    def test_identity_headers_and_transition_rules(self):
        device, identity, _ = self.paired_session()
        device.request('GET', '/api/sessions', [('accept', 'application/json'), ('last-event-id', '7')])
        get = headers_of(self.h.local.last())
        authority = '127.0.0.1:%d' % self.h.local.port
        self.assertEqual(get['host'], authority)
        self.assertEqual(get['x-tatai-principal'], 'remote-device')
        self.assertEqual(get['x-tatai-device-id'], b64url_encode(device_id_for(identity.public_raw)))
        self.assertEqual(get['x-tatai-connector-token'], TOKEN)
        self.assertEqual((get['accept'], get['last-event-id']), ('application/json', '7'))
        self.assertNotIn('user-agent', get)
        self.assertNotIn('origin', get)                          # reads carry no Origin
        self.assertNotIn('accept-encoding', get)
        device.request('POST', S + '/read', [('content-type', 'application/json')], b'{}')
        post = headers_of(self.h.local.last())
        self.assertEqual(post['origin'], 'http://' + authority)
        self.assertEqual((post['content-type'], post['content-length']), ('application/json', '2'))
        self.assertNotIn('user-agent', post)
        # The transition rules can be switched off: no Origin any more, still no User-Agent.
        self.h.service._forwarder.legacy_headers = False
        device.request('POST', S + '/read', [('content-type', 'application/json')], b'{}')
        post = headers_of(self.h.local.last())
        self.assertNotIn('origin', post)
        self.assertNotIn('user-agent', post)
        self.assertEqual(post['host'], authority)

    def test_v2_forwards_gzip_etag_and_304_but_v1_filters_them(self):
        self.h.local.summary = {'message': 'a' * 2048}
        device, identity, agent_key = self.paired_session()
        st, headers, zipped = device.request('GET', '/api/summary', [('accept-encoding', 'gzip, identity;q=0.5')])
        self.assertEqual((device.session.version >= 2, st, headers['content-encoding']), (True, 200, 'gzip'))
        self.assertEqual(json.loads(gzip.decompress(zipped)), self.h.local.summary)
        tag = headers['etag']
        st, headers, body = device.request('GET', '/api/summary', [('if-none-match', tag), ('accept-encoding', 'gzip')])
        self.assertEqual((st, headers, body), (304, {'etag': tag}, b''))

        st, headers, body = device.request('GET', '/api/summary', [('accept-encoding', 'x-gzip, gzip;q=99')])
        self.assertNotIn('content-encoding', headers)
        self.assertNotIn('accept-encoding', headers_of(self.h.local.last()))
        self.assertEqual(json.loads(body), self.h.local.summary)

        old = self.h.device()
        old.handshake(identity, agent_key, versions=(1,))
        st, headers, body = old.request('GET', '/api/summary')
        self.assertEqual((old.session.version, st, json.loads(body)), (1, 200, self.h.local.summary))
        self.assertNotIn('etag', headers)
        self.assertNotIn('accept-encoding', headers_of(self.h.local.last()))
        self.assertNotIn('if-none-match', headers_of(self.h.local.last()))

    def test_peer_summary_revalidation_and_bounded_gzip(self):
        self.h.local.summary = {'total_count': 5, 'pending_count': 2, 'unread_count': 1,
                                'active_running_count': 1, 'attention_count': 2, 'text': 'b' * 4096}
        identity, agent_key = self.h.pair()
        agent_id = b64url_encode(self.h.agent_id())
        peer_hub.PeerStore(self.h.data_dir).save([{
            'agent_id': agent_id, 'agent_public': b64url_encode(agent_key),
            'device_private_pkcs8': b64url_encode(identity.to_pkcs8_pem()),
            'relay_url': self.h.relay.url,
        }])
        hub = peer_hub.PeerHub(self.h.data_dir, allow_insecure_loopback=True)
        self.assertTrue(all(worker._sessions_mirror is None for worker in hub._workers.values()))
        self.addCleanup(hub.stop)
        self.assertEqual(hub.list_peers()[0]['state'], 'idle')
        self.assertIsNone(hub._workers[agent_id]._sessions_mirror)
        hub.set_viewer_active(True)
        wait_for(lambda: hub.list_peers()[0]['state'] == 'connected'
                 and hub._workers[agent_id]._sessions_mirror is not None)

        accept = (('accept', 'application/json'),)
        # Startup now prewarms the sessions mirror rather than the summary.
        # Seed its independent ETag cache before checking revalidation.
        st, _, body = hub.proxy_http(agent_id, 'GET', '/api/summary', accept)
        self.assertEqual((st, self.h.local.last()['status']), (200, 200))
        self.assertEqual(json.loads(body), self.h.local.summary)
        st, headers, body = hub.proxy_http(agent_id, 'GET', '/api/summary', accept)
        self.assertEqual((st, self.h.local.last()['status']), (200, 304))
        self.assertEqual(json.loads(body), self.h.local.summary)
        etag = dict(headers)['etag']
        self.assertEqual(headers_of(self.h.local.last())['if-none-match'], etag)
        self.assertTrue({'content-encoding', 'content-length'}.isdisjoint(dict(headers)))
        st, _, body = hub.proxy_http(agent_id, 'GET', '/api/summary', (*accept, ('If-None-Match', etag)))
        self.assertEqual((st, body), (304, b''))

        self.h.local.summary['pending_count'] = 1
        st, _, body = hub.proxy_http(agent_id, 'GET', '/api/summary', accept)
        self.assertEqual((st, self.h.local.last()['status'], json.loads(body)['pending_count']), (200, 200, 1))
        with mock.patch.object(peer_hub, 'MAX_RESPONSE_BODY', 1024):
            with self.assertRaises(peer_hub.PeerError) as caught:
                hub.proxy_http(agent_id, 'GET', '/api/summary')
        self.assertEqual(caught.exception.code, 'response_too_large')
        self.assertEqual(hub.proxy_http(agent_id, 'GET', '/api/summary', accept)[0], 200)

        worker = hub._workers[agent_id]
        self.h.local.summary_status = 500
        hub._call_coro(worker._probe_summary_quiet())
        self.assertEqual(self.h.local.last()['path'], '/api/summary')
        for status in (403, 404):
            self.h.local.summary_status = status
            hub._call_coro(worker._probe_summary_quiet())
            self.assertEqual(self.h.local.requests[-2]['path'], '/api/summary')
            self.assertTrue(self.h.local.requests[-1]['path'].startswith('/api/sessions?include_archived=0'))

        self.h.local.summary_status = 200
        hub.proxy_http(agent_id, 'GET', '/api/summary', accept)
        self.h.service._connector._versions = (1,)
        old_session = worker._session
        hub._call_coro(worker._close_ws_quiet(worker._ws))
        wait_for(lambda: worker._session is not None and worker._session is not old_session
                 and worker._session.is_open)
        st, headers, body = hub.proxy_http(agent_id, 'GET', '/api/summary', (*accept, ('if-none-match', etag)))
        self.assertEqual((worker._session.version, st, json.loads(body)), (1, 200, self.h.local.summary))
        self.assertFalse(worker._etag_cache)
        self.assertNotIn('etag', dict(headers))
        self.assertNotIn('if-none-match', headers_of(self.h.local.last()))
        self.assertNotIn('accept-encoding', headers_of(self.h.local.last()))

    def test_eight_mebibyte_upload_is_streamed_with_flow_control(self):
        device, _, _ = self.paired_session()
        body = os.urandom(8 * 1024 * 1024)
        status, _, reply = device.request('POST', '/api/drafts/%s/uploads' % SID, [('content-type', 'image/png')],
                                          body, timeout=60)
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(reply)['sha256'], hashlib.sha256(body).hexdigest())
        upload = self.h.local.last()
        self.assertEqual((upload['bytes'], headers_of(upload)['content-length']), (len(body), str(len(body))))
        # Streaming, not buffering: the connector never held more than one stream window of the body.
        self.assertLessEqual(self.h.service._forwarder.max_queued, 256 * 1024)
        self.assertGreater(upload['reads'], 1)
        # Downloads go through the response window too.
        status, headers, data = device.request('GET', S + '/images/1/2', timeout=60)
        self.assertEqual((status, headers['content-type'], int(headers['content-length'])),
                         (200, 'image/png', len(self.h.local.big)))
        self.assertEqual(hashlib.sha256(data).digest(), hashlib.sha256(self.h.local.big).digest())

    def test_event_stream_is_forwarded_chunk_by_chunk_and_cancellable(self):
        device, _, _ = self.paired_session()
        stream = device.open('GET', '/api/events', [('accept', 'text/event-stream')])
        status, headers, _ = device.response(stream, stop_after_head=True)
        self.assertEqual((status, headers['content-type']), (200, 'text/event-stream; charset=utf-8'))
        self.assertNotIn('content-length', headers)
        self.assertEqual(device.next_chunk(stream)[0], b'retry: 3000\n\n')
        for n in range(3):
            self.h.local.sse.put('event-%d' % n)
            self.assertEqual(device.next_chunk(stream), (('data: event-%d\n\n' % n).encode(), False))
        # Other requests still work while the stream is open.
        self.assertEqual(device.request('GET', '/api/sessions')[0], 200)
        device.session.cancel(stream)
        device.flush()
        self.assertTrue(self.h.local.sse_closed.wait(5), 'local event stream was not closed after CANCEL')
        wait_for(lambda: self.h.service._forwarder.active == 0)
        self.assertEqual(device.request('GET', '/api/models')[0], 200)

    def test_refused_requests_never_reach_the_local_service(self):
        device, _, _ = self.paired_session()
        before = len(self.h.local.requests)
        cases = [('GET', '/health', (), b'', 403), ('GET', '/api/hook', (), b'', 403),
                 ('HEAD', '/api/sessions', (), b'', 403), ('GET', '/api/sessions?x=1', (), b'', 400),
                 ('POST', '/api/threads', [('content-type', 'text/plain')], b'hi', 415),
                 ('POST', S + '/approval', [('content-type', 'application/json')], b'x' * 2000, 413),
                 ('POST', '/api/antigravity-transport', [('content-type', 'application/json')], b'{}', 403)]
        for method, path, headers, body, expected in cases:
            status, reply_headers, reply = device.request(method, path, headers, body)
            self.assertEqual(status, expected, path)
            self.assertIn('error', json.loads(reply))
        self.assertEqual(len(self.h.local.requests), before)
        self.assertEqual(device.request('GET', '/api/sessions')[0], 200)   # the session survives refusals

    def test_capability_switches(self):
        device, _, _ = self.paired_session()
        self.assertEqual(device.request('GET', '/api/folders?path=%2FUsers')[0], 200)
        self.h.service.set_capabilities(allow_folder_browse=False)
        self.assertEqual(device.request('GET', '/api/folders?path=%2FUsers')[0], 403)
        transport = ('POST', '/api/antigravity-transport', [('content-type', 'application/json')], b'{"mode":1}')
        gemini = ('POST', '/api/teams/aiden-gemini', [('content-type', 'application/json')], b'{"enabled":true}')
        self.assertEqual(device.request(*transport)[0], 403)
        self.assertEqual(device.request(*gemini)[0], 403)
        self.assertEqual(device.request('GET', gemini[1])[0], 403)
        self.assertEqual(self.h.service.set_capabilities(allow_global_settings=True),
                         {routes.FOLDER_BROWSE: False, routes.GLOBAL_SETTINGS: True})
        self.assertEqual(device.request(*transport)[0], 200)
        self.assertEqual(self.h.local.last()['path'], '/api/antigravity-transport')
        self.assertEqual(device.request(*gemini)[0], 403)

    def test_timeouts_and_local_errors(self):
        self.assertEqual(ForwardTimeouts().header_for('GET', '/api/models'), 30.0)
        self.assertEqual(ForwardTimeouts().header_for('POST', '/api/threads'), 60.0)
        self.assertEqual(ForwardTimeouts(header=0.3).header_for('POST', '/api/threads'), 0.3)
        device, _, _ = self.paired_session()
        self.h.service._forwarder.timeouts = ForwardTimeouts(header=0.3)
        self.h.local.slow = 1.5
        status, _, body = device.request('GET', '/api/models')
        self.assertEqual(status, 504)
        self.assertIn('超时', json.loads(body)['error'])
        self.h.local.slow = 0
        self.h.service._forwarder.local_port = free_port()                 # nothing listens there
        self.assertEqual(device.request('GET', '/api/sessions')[0], 502)

    def test_logs_carry_no_path_query_body_or_token(self):
        logger = logging.getLogger('tatai')
        with self.assertLogs(logger, level='DEBUG') as captured:
            device, _, _ = self.paired_session()
            payload = json.dumps({'prompt': SENTINEL}, ensure_ascii=False).encode('utf-8')
            device.request('POST', S + '/followup', [('content-type', 'application/json')], payload)
            device.request('GET', S + '/messages?since=3')
            device.request('GET', '/health')
        text = '\n'.join(captured.output)
        for secret in (SENTINEL, SID, 'since=3', '/health', '/api/', TOKEN, '张三'):
            self.assertNotIn(secret, text)
        self.assertIn('method=POST status=200', text)

    def test_revocation_disconnects_at_once_and_is_persisted(self):
        device, identity, agent_public = self.paired_session()
        device_id = b64url_encode(device_id_for(identity.public_raw))
        self.assertEqual(device.request('GET', '/api/sessions')[0], 200)
        self.assertTrue(self.h.service.revoke_device(device_id))
        self.assertEqual(device.closed_code(), ErrorCode.REVOKED)          # authenticated CLOSE(revoked)
        with self.assertRaises(DeviceError):
            device.recv(5)
        self.assertEqual(device.close_code, 4000 + ErrorCode.REVOKED)      # then the relay closes the link
        self.assertEqual(self.h.service.list_devices(), [])
        with open(os.path.join(self.h.data_dir, 'relay', 'devices.json'), encoding='utf-8') as handle:
            self.assertEqual(json.load(handle)['devices'], [])
        again = self.h.device()
        with self.assertRaises(DeviceError) as caught:
            again.handshake(identity, agent_public)
        self.assertEqual(caught.exception.code, ErrorCode.DEVICE_NOT_RECOGNIZED)
        self.assertFalse(self.h.service.revoke_device(device_id))
        with self.assertRaises(ValueError):
            self.h.service.revoke_device('not-an-id')

    def test_rename_rejection_and_cancel(self):
        identity, _ = self.h.pair()
        device_id = b64url_encode(device_id_for(identity.public_raw))
        self.assertTrue(self.h.service.rename_device(device_id, '工作手机'))
        self.assertEqual(self.h.service.list_devices()[0]['name'], '工作手机')
        with self.assertRaises(ValueError):
            self.h.service.rename_device(device_id, '')
        # A rejected request: the phone gets an authenticated pairing_rejected.
        url = self.h.service.create_pairing_link()
        phone = self.h.device()

        def reject(code):
            pending = wait_for(self.h.service.pending_pairings)
            self.assertTrue(self.h.service.reject_pairing(pending[0]['attempt_id']))
            self.assertFalse(self.h.service.reject_pairing(pending[0]['attempt_id']))
        _, result = phone.pair(url, '陌生人', reject)
        self.assertEqual(result.status, ErrorCode.PAIRING_REJECTED)
        self.assertIn(('pairing_ended', ErrorCode.PAIRING_REJECTED),
                      [(k, d.get('code') and getattr(ErrorCode, d['code'].upper())) for k, d in self.h.events
                       if k == 'pairing_ended'])
        # Cancelling the QR code ends a waiting request with pairing_invalid.
        url = self.h.service.create_pairing_link()
        phone = self.h.device()

        def cancel(code):
            wait_for(self.h.service.pending_pairings)
            self.h.service.cancel_pairing()
        _, result = phone.pair(url, '另一台', cancel)
        self.assertEqual(result.status, ErrorCode.PAIRING_INVALID)
        self.assertEqual(self.h.service.pending_pairings(), [])
        self.assertIsNone(self.h.service.current_pairing())


@requires_deps
class RestartTest(unittest.TestCase):
    def test_identity_and_devices_survive_a_restart(self):
        data_dir = tempfile.mkdtemp(prefix='tatai-restart-')
        self.addCleanup(shutil.rmtree, data_dir, True)
        first = Harness(self, data_dir=data_dir).start()
        identity, agent_public = first.pair()
        agent_id = first.service.status()['agent_id']
        first.close()
        second = Harness(self, data_dir=data_dir).start()
        self.addCleanup(second.close)
        self.assertEqual(second.service.status()['agent_id'], agent_id)
        self.assertEqual(second.service.status()['devices'], 1)
        device = second.session(identity, agent_public)
        self.assertEqual(device.request('GET', '/api/sessions')[0], 200)
        last_seen = second.service.list_devices()[0]['last_seen']
        self.assertIsNotNone(last_seen)

    def test_reset_identity_invalidates_every_device(self):
        data_dir = tempfile.mkdtemp(prefix='tatai-reset-')
        self.addCleanup(shutil.rmtree, data_dir, True)
        h = Harness(self, data_dir=data_dir).start()
        self.addCleanup(h.close)
        identity, agent_public = h.pair()
        old = h.service.status()['agent_id']
        new = h.service.reset_identity()
        self.assertNotEqual(new, old)
        self.assertEqual(h.service.list_devices(), [])
        wait_for(lambda: h.service.status()['state'] == 'online' and h.relay.auths >= 2)
        self.assertEqual(h.service.status()['agent_id'], new)
        with self.assertRaises(DeviceError) as caught:                     # the old agent id is gone
            Device(h.relay.client_url, agent_id_for(agent_public))
        self.assertEqual(caught.exception.code, ErrorCode.AGENT_OFFLINE)
        identity2, agent_public2 = h.pair('新手机')
        self.assertEqual(agent_id_for(agent_public2), h.agent_id())


@requires_deps
class ReconnectTest(unittest.TestCase):
    def test_dropped_link_is_redialed_with_backoff(self):
        h = Harness(self).start()
        self.addCleanup(h.close)
        identity, agent_public = h.pair()
        device = h.session(identity, agent_public)
        h.relay.kick_agents()
        with self.assertRaises(DeviceError):
            device.recv(5)
        wait_for(lambda: len(h.relay.agent_dials) >= 2 and h.service.status()['state'] == 'online')
        self.assertLess(h.relay.agent_dials[1] - h.relay.agent_dials[0], 2.0)
        self.assertEqual(h.service.status()['connects'], 2)
        device = h.session(identity, agent_public)                         # works again after the redial
        self.assertEqual(device.request('GET', '/api/sessions')[0], 200)
        # The relay going away entirely: the link keeps retrying with growing delays.
        h.relay.server.close()
        h.relay.kick_agents()
        wait_for(lambda: h.service.status()['failures'] >= 4, timeout=10)
        status = h.service.status()
        self.assertEqual(status['state'] in ('offline', 'connecting'), True)
        self.assertIsNotNone(status['last_error'])
        self.assertEqual(h.service._link._attempts.get(NETWORK, 0) >= 3, True)

    def test_replaced_waits_and_tells_the_user(self):
        h = Harness(self).start()
        self.addCleanup(h.close)
        dials = len(h.relay.agent_dials)
        replaced_at = time.monotonic()
        h.relay.error_to_agents(ErrorCode.REPLACED)
        wait_for(lambda: h.service.status()['reason'] == 'replaced')
        status = h.service.status()
        self.assertEqual(status['state'], 'offline')
        self.assertIn('同一身份', status['message'])
        self.assertEqual(status['last_error']['reason'], 'replaced')
        wait_for(lambda: len(h.relay.agent_dials) > dials, timeout=5)
        self.assertGreaterEqual(h.relay.agent_dials[dials] - replaced_at, 0.75)   # not grabbed back at once
        wait_for(lambda: h.service.status()['state'] == 'online')

    def test_two_computers_sharing_one_identity(self):
        data_dir = tempfile.mkdtemp(prefix='tatai-shared-')
        self.addCleanup(shutil.rmtree, data_dir, True)
        first = Harness(self, data_dir=data_dir).start()
        self.addCleanup(first.close)
        copy = tempfile.mkdtemp(prefix='tatai-copy-')
        self.addCleanup(shutil.rmtree, copy, True)
        shutil.copytree(os.path.join(data_dir, 'relay'), os.path.join(copy, 'relay'))
        second = RelayService(RelayConfig(data_dir=copy, enabled=True, relay_url=first.relay.url,
                                          local_port=first.local.port, connector_token=TOKEN,
                                          allow_insecure_loopback=True, reconnect=fast_policy()))
        self.addCleanup(second.stop)
        second.start()
        wait_for(lambda: first.service.status()['reason'] == 'replaced')
        self.assertEqual(first.service.status()['agent_id'], second.status()['agent_id'])
        self.assertIn('同一身份', first.service.status()['message'])

    def test_rate_limited_backs_off_at_least_the_cooldown(self):
        relay = FakeRelay()
        relay.refuse = [ErrorCode.RATE_LIMITED, ErrorCode.RATE_LIMITED]
        h = Harness(self, relay=relay)
        self.addCleanup(h.close)
        h.service.start()
        wait_for(lambda: h.service.status()['reason'] == 'rate_limited')
        self.assertIn('频率', h.service.status()['message'])
        wait_for(lambda: h.service.status()['state'] == 'online', timeout=10)
        first, second, third = relay.agent_dials[:3]
        self.assertGreaterEqual(second - first, 0.75)
        self.assertGreaterEqual(third - second, 1.55)                     # doubled
        self.assertEqual(h.service.status()['reason'], None)

    def test_fatal_codes_wait_long(self):
        relay = FakeRelay()
        relay.refuse = [ErrorCode.AGENT_AUTH_FAILED]
        h = Harness(self, relay=relay)
        self.addCleanup(h.close)
        h.service.start()
        wait_for(lambda: h.service.status()['reason'] == 'agent_auth_failed')
        self.assertIn('中继地址', h.service.status()['message'])
        wait_for(lambda: h.service.status()['state'] == 'online', timeout=10)
        self.assertGreaterEqual(relay.agent_dials[1] - relay.agent_dials[0], 0.75)

    def test_reconnect_now_skips_the_wait(self):
        relay = FakeRelay()
        relay.refuse = [ErrorCode.RATE_LIMITED]
        h = Harness(self, relay=relay, reconnect=fast_policy(rate_limited_initial=30, rate_limited_maximum=60))
        self.addCleanup(h.close)
        h.service.start()
        wait_for(lambda: h.service.status()['reason'] == 'rate_limited')
        self.assertGreater(h.service.status()['retry_in'], 20)
        h.service.reconnect_now()
        wait_for(lambda: h.service.status()['state'] == 'online', timeout=5)


def make_certificates(directory):
    """A throw-away CA and a server certificate for 127.0.0.1 signed by it."""
    import datetime
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    now = datetime.datetime.now(datetime.timezone.utc)

    def build(subject, issuer, public_key, signing_key, ca):
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(public_key)
                   .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
                   .not_valid_after(now + datetime.timedelta(days=1))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=None), True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), False))
        if ca:
            builder = builder.add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False,
                                                          False), True)
        else:
            builder = (builder.add_extension(x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()), False)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False))
        return builder.sign(signing_key, hashes.SHA256())
    ca_key, server_key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'tatai test ca')])
    ca = build(ca_name, ca_name, ca_key.public_key(), ca_key, True)
    server = build(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, '127.0.0.1')]), ca_name,
                   server_key.public_key(), ca_key, False)
    paths = [os.path.join(directory, name) for name in ('ca.pem', 'server.pem', 'server-key.pem')]
    for path, data in zip(paths, (ca.public_bytes(serialization.Encoding.PEM),
                                  server.public_bytes(serialization.Encoding.PEM),
                                  server_key.private_bytes(serialization.Encoding.PEM,
                                                           serialization.PrivateFormat.PKCS8,
                                                           serialization.NoEncryption()))):
        with open(path, 'wb') as handle:
            handle.write(data)
    return paths


@requires_deps
class TlsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='tatai-tls-')
        self.addCleanup(shutil.rmtree, self.dir, True)
        ca, cert, key = make_certificates(self.dir)
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(cert, key)
        self.cert = ca
        self.relay = FakeRelay(ssl_context=server)

    def test_unverified_certificate_is_refused(self):
        h = Harness(self, relay=self.relay, allow_insecure_loopback=False)
        self.addCleanup(h.close)
        h.service.start()
        wait_for(lambda: h.service.status()['reason'] == 'tls')
        self.assertIn('证书', h.service.status()['message'])
        self.assertEqual(self.relay.auths, 0)

    def test_verified_certificate_connects(self):
        context = ssl.create_default_context(cafile=self.cert)
        h = Harness(self, relay=self.relay, allow_insecure_loopback=False, ssl_context=context).start()
        self.addCleanup(h.close)
        identity, agent_public = h.pair()
        self.assertEqual(h.session(identity, agent_public).request('GET', '/api/sessions')[0], 200)


@requires_deps
class ThreadSafetyTest(unittest.TestCase):
    def test_concurrent_application_calls(self):
        h = Harness(self).start()
        self.addCleanup(h.close)
        identity, _ = h.pair()
        device_id = b64url_encode(device_id_for(identity.public_raw))
        errors, names = [], ['设备%d' % n for n in range(8)]

        def worker(n):
            try:
                for i in range(25):
                    h.service.rename_device(device_id, names[n])
                    self.assertEqual(len(h.service.list_devices()), 1)
                    h.service.pending_pairings()
                    if i % 5 == 0:
                        self.assertIn('/pair#v=1', h.service.create_pairing_link())
                    h.service.current_pairing()
                    h.service.status()
                    h.service.set_capabilities(allow_folder_browse=bool(i % 2))
            except Exception as exc:     # collected and reported below
                errors.append(exc)
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(errors, [])
        final = h.service.list_devices()[0]['name']
        self.assertIn(final, names)
        with open(os.path.join(h.data_dir, 'relay', 'devices.json'), encoding='utf-8') as handle:
            self.assertEqual(json.load(handle)['devices'][0]['name'], final)

    def test_listener_may_call_back_on_the_connector_thread(self):
        seen = []
        h = Harness(self)
        self.addCleanup(h.close)
        h.service._listener = lambda kind, data: seen.append(
            (kind, h.service.pending_pairings() if kind == 'pairing_requested' else None))
        h.start()
        h.pair()
        requested = [pending for kind, pending in seen if kind == 'pairing_requested']
        self.assertEqual(len(requested), 1)
        self.assertEqual(requested[0][0]['device_name'], '张三的 iPhone')


# ----- the private relay server, when available -------------------------------------------------------------------

RELAY_REPO = os.environ.get('TATAI_RELAY_REPO')


def _relay_skip():
    if not DEPS:
        return 'dependencies missing'
    if not RELAY_REPO:
        return ('TATAI_RELAY_REPO 未设置：跳过真实中继端到端测试（运行方法见 docs/design/relay-connector.md）')
    if not (Path(RELAY_REPO) / 'tatai_relay' / '__main__.py').is_file():
        return 'TATAI_RELAY_REPO=%s 不是中继仓库的检出' % RELAY_REPO
    return None


class RelayProcess:
    """``python -m tatai_relay`` from the private checkout, on loopback ports, logs to a temporary file."""

    def __init__(self, scratch):
        self.scratch = scratch
        self.port = free_port()
        self.host = '127.0.0.1:%d' % self.port
        self.config = os.path.join(scratch, 'relay.toml')
        with open(self.config, 'w', encoding='utf-8') as handle:
            handle.write('[server]\nrelay_hosts = ["%s"]\nlisten_host = "127.0.0.1"\nlisten_port = %d\n'
                         '[admin]\nadmin_port = 0\n[logging]\nlog_level = "debug"\n' % (self.host, self.port))
        self.ready = os.path.join(scratch, 'ready.json')
        self.log_path = os.path.join(scratch, 'relay.log')
        python = os.environ.get('TATAI_RELAY_PYTHON') or os.path.join(RELAY_REPO, '.venv', 'bin', 'python')
        self.python = python if os.path.exists(python) else sys.executable

    def start(self):
        # The relay reads TATAI_RELAY_<key> as configuration and rejects unknown ones: pass none of ours.
        env = {name: value for name, value in os.environ.items() if not name.startswith('TATAI_RELAY_')}
        # The isolated test entry only lets processes read this checkout and the temporary directories; the relay
        # process must also read its own checkout (explicitly opted in through TATAI_RELAY_REPO).
        if env.get('TATAI_TEST_ALLOW'):
            env['TATAI_TEST_ALLOW'] = env['TATAI_TEST_ALLOW'] + os.pathsep + RELAY_REPO
        self.log = open(self.log_path, 'wb')
        self.proc = subprocess.Popen([self.python, '-m', 'tatai_relay', '--config', self.config, '--ready-file',
                                      self.ready], cwd=RELAY_REPO, stdout=self.log, stderr=subprocess.STDOUT, env=env)
        wait_for(lambda: os.path.exists(self.ready) or self.proc.poll() is not None, timeout=20)
        if self.proc.poll() is not None:
            self.log.close()
            raise RuntimeError('relay did not start:\n' + self.text())
        return self

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.log.close()

    def text(self):
        with open(self.log_path, encoding='utf-8', errors='replace') as handle:
            return handle.read()


class _RealRelayFacade:
    """Just enough of FakeRelay for Harness: url, client_url, stop()."""

    def __init__(self, process):
        self.process = process
        self.url = 'ws://' + process.host
        self.client_url = self.url + '/v1/client'
        self.auths = 0

    def stop(self):
        pass


@unittest.skipIf(_relay_skip(), _relay_skip())
class RealRelayTest(unittest.TestCase):
    def test_full_flow_through_the_real_relay(self):
        scratch = tempfile.mkdtemp(prefix='tatai-real-relay-')
        self.addCleanup(shutil.rmtree, scratch, True)
        process = RelayProcess(scratch).start()
        self.addCleanup(process.stop)
        h = Harness(self, relay=_RealRelayFacade(process)).start()
        self.addCleanup(h.close)
        identity, agent_public = h.pair()
        device = h.session(identity, agent_public)
        payload = json.dumps({'prompt': SENTINEL}, ensure_ascii=False).encode('utf-8')
        status, _, body = device.request('POST', S + '/followup', [('content-type', 'application/json')], payload)
        self.assertEqual((status, json.loads(body)['bytes']), (200, len(payload)))
        upload = os.urandom(8 * 1024 * 1024)
        status, _, body = device.request('POST', S + '/uploads', [('content-type', 'image/jpeg')], upload,
                                         timeout=120)
        self.assertEqual(json.loads(body)['sha256'], hashlib.sha256(upload).hexdigest())
        stream = device.open('GET', '/api/events', [('accept', 'text/event-stream')])
        self.assertEqual(device.response(stream, stop_after_head=True)[0], 200)
        self.assertEqual(device.next_chunk(stream)[0], b'retry: 3000\n\n')
        h.local.sse.put(SENTINEL)
        self.assertEqual(device.next_chunk(stream)[0], ('data: %s\n\n' % SENTINEL).encode())
        device.session.cancel(stream)
        device.flush()
        self.assertTrue(h.local.sse_closed.wait(5))
        self.assertEqual(device.request('GET', '/health')[0], 403)
        self.assertTrue(h.service.revoke_device(b64url_encode(device_id_for(identity.public_raw))))
        self.assertEqual(device.closed_code(), ErrorCode.REVOKED)
        with self.assertRaises(DeviceError):
            device.recv(5)
        self.assertEqual(device.close_code, 4000 + ErrorCode.REVOKED)
        log = process.text()
        for secret in (SENTINEL, SID, '/api/', TOKEN):
            self.assertNotIn(secret, log)


if __name__ == '__main__':
    unittest.main()


class BusinessEvidenceHTTPTests(unittest.TestCase):
    def _handler(self, payload=None, kind='local_tool', authenticated=True):
        from types import SimpleNamespace
        from tatai.web.handlers.permissions import PermissionHandlers
        from tatai.core.approvals.store import ApprovalStore
        sid = '11111111-1111-1111-1111-111111111111'
        handler = PermissionHandlers()
        handler.server = SimpleNamespace(lock=threading.Lock(), sessions={sid: {}}, approvals=ApprovalStore(),
                                         excluded_sessions=set())
        handler.current_principal = mock.Mock(return_value=SimpleNamespace(
            kind=kind, authenticated=authenticated, is_local=kind in ('local_tool', 'browser'), device_id='[ph_DEVICE_CODE_8_ph]'))
        handler._principal_decided_by = mock.Mock(return_value={'via': 'local', 'device_id': '[ph_DEVICE_CODE_9_ph]'})
        handler.read_browser_json = mock.Mock(return_value=payload)
        handler.send_json = mock.Mock()
        handler.path = '/api/approvals'
        return handler, sid

    def _payload(self):
        return dict(session_id='11111111-1111-1111-1111-111111111111', title='发布确认', summary='摘要',
                    metadata=dict(draft_id='draft', action_code='publish', revision=1, payload_sha256='a' * 64))

    def test_create_read_decide_binding_and_identity(self):
        handler, sid = self._handler(self._payload())
        with mock.patch('tatai.web.handlers.permissions._bump_board_events') as bump:
            handler.handle_post_approvals()
            self.assertEqual(handler.send_json.call_args.args[0], 201)
            created = handler.send_json.call_args.args[1]
            ticket = created['ticket']
            self.assertEqual(ticket['metadata'], self._payload()['metadata'])
            self.assertEqual(ticket['actions'], ['approve', 'reject'])
            bump.assert_called_once_with(handler.server)
            handler.handle_get_approval_detail(ticket['id'])
            self.assertEqual(handler.send_json.call_args.args[1]['metadata'], ticket['metadata'])
            handler.current_principal.return_value.kind = 'browser'
            for payload, status in (({'session_id': 'wrong'}, 403), ({'metadata': {'revision': True}}, 409)):
                handler.read_browser_json.return_value = dict(payload, decision='approve')
                handler.handle_post_approval_decide(ticket['id'])
                self.assertEqual(handler.send_json.call_args.args[0], status)
            handler.read_browser_json.return_value = dict(decision='approve', session_id=sid, metadata=ticket['metadata'])
            handler.handle_post_approval_decide(ticket['id'])
            result = handler.send_json.call_args.args[1]['ticket']
            self.assertEqual((result['state'], result['decision']), ('approved', 'approve'))
            self.assertEqual(result['decided_by']['device_id'], handler._principal_decided_by()['device_id'])
            self.assertIsInstance(result['decided_by']['at'], float)
            self.assertEqual(bump.call_count, 2)

    def test_create_denies_unauthenticated_browser_guest_and_unknown_sessions(self):
        for kind, authenticated, status in (('local_tool', False, 401), ('browser', True, 403), ('share_guest', True, 403)):
            handler, _ = self._handler(self._payload(), kind=kind, authenticated=authenticated)
            handler.handle_post_approvals()
            self.assertEqual(handler.send_json.call_args.args[0], status)
        for task, excluded, status in ((None, False, 404), ({'is_team_worker': True}, False, 403), ({}, True, 403)):
            handler, sid = self._handler(self._payload())
            handler.server.sessions = {} if task is None else {sid: task}
            if excluded:
                handler.server.excluded_sessions.add(sid)
            handler.handle_post_approvals()
            self.assertEqual(handler.send_json.call_args.args[0], status)
        for fields in ({'metadata': dict(self._payload()['metadata'], extra='x' * 8192)},
                       {'session_id': 'bad'}, {'options': [{'id': 'allow_once', 'label': 'bad'}]}, {'expires_sec': True}):
            handler, _ = self._handler(dict(self._payload(), **fields))
            handler.handle_post_approvals()
            self.assertEqual(handler.send_json.call_args.args[0], 400)

    def test_human_query_validation_and_auth(self):
        for kind, authenticated, status in (('browser', False, 401), ('share_guest', True, 403), ('local_tool', True, 200)):
            handler, sid = self._handler(kind=kind, authenticated=authenticated)
            handler.path = '/api/sessions/' + sid + '/human-inputs'
            handler.handle_get_session_human_inputs(sid)
            self.assertEqual(handler.send_json.call_args.args[0], status)
        handler, sid = self._handler()
        for query in ('?limit=0', '?limit=1001', '?limit=1&limit=2', '?x=1', '?after_event_id=x'):
            handler.path = '/api/sessions/' + sid + '/human-inputs' + query
            handler.handle_get_session_human_inputs(sid)
            self.assertEqual(handler.send_json.call_args.args[0], 400)

    def test_cross_node_proxy_filters_and_forces_bridge(self):
        from types import SimpleNamespace
        from tatai.core import nodes
        hub = mock.Mock()
        hub.proxy_http.return_value = (201, [], b'{"ok":true}')
        with mock.patch.object(nodes, 'resolve_node_target', return_value=('peer', (hub, 'peer-id'))):
            status, data = nodes.proxy_node_approval_create(SimpleNamespace(), 'mac', dict(self._payload(), unwanted=True))
            self.assertEqual((status, data['node']), (201, 'mac'))
            forwarded = json.loads(hub.proxy_http.call_args.kwargs['body'])
            self.assertNotIn('unwanted', forwarded)
            nodes.proxy_node_followup(SimpleNamespace(), 'mac', self._payload()['session_id'],
                                     {'prompt': '确认', 'input_origin': 'human'})
            self.assertEqual(json.loads(hub.proxy_http.call_args.kwargs['body'])['input_origin'], 'bridge_api')
        with mock.patch.object(nodes, 'resolve_node_target', return_value=('local', None)):
            self.assertEqual(nodes.proxy_node_approvals_list(SimpleNamespace(), 'local'), (None, None))

    def test_remote_whitelist_without_optional_transport_dependencies(self):
        from tatai.remote import routes as remote_routes
        sid = self._payload()['session_id']
        self.assertTrue(remote_routes.check_request('POST', '/api/approvals', [('content-type', 'application/json')], 32768, {}).allowed)
        self.assertFalse(remote_routes.check_request('POST', '/api/approvals', [('content-type', 'application/json')], 32769, {}).allowed)
        self.assertFalse(remote_routes.check_request('POST', '/api/approvals', [('content-type', 'text/plain')], 20, {}).allowed)
        target = '/api/sessions/' + sid + '/human-inputs'
        self.assertTrue(remote_routes.check_request('GET', target + '?after_event_id=hin_1234&limit=2', [], 0, {}).allowed)
        self.assertFalse(remote_routes.check_request('GET', target + '?after_event_id=bad%20cursor', [], 0, {}).allowed)
        for mode in ('read', 'interact'):
            for method, path in (('GET', target), ('POST', '/api/approvals')):
                self.assertFalse(any(r.method == method and re.fullmatch(r.pattern, path)
                                     for r in remote_routes.share_routes_for(sid, mode)))

    def test_actual_http_strict_auth_even_when_auth_enforcement_disabled(self):
        from tests.test_local_auth import LocalAuthHTTPTests, SID as AUTH_SID
        fixture = LocalAuthHTTPTests(methodName='test_board_creates_0600_connector_token_file')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        payload = dict(self._payload(), session_id=AUTH_SID)
        fixture.board.auth.enforce = False
        for method, path, body in (('POST', '/api/approvals', payload),
                                   ('GET', '/api/sessions/' + AUTH_SID + '/human-inputs', None)):
            self.assertEqual(fixture.call(method, path, body)[0], 401)
            self.assertEqual(fixture.call(method, path, body, headers=fixture.remote_headers(token='forged'))[0], 403)
        cookie, _, _ = fixture.bootstrap_cookie()
        self.assertEqual(fixture.call('POST', '/api/approvals', payload,
                                     headers={'Cookie': cookie, 'Origin': f'http://127.0.0.1:{fixture.port}'})[0], 403)
        status, _, data = fixture.call('POST', '/api/approvals', payload, headers={'X-Board-Token': fixture.board.token})
        self.assertEqual(status, 201, data)
        self.assertEqual(fixture.call('POST', '/api/nodes/local/approvals', payload,
                                     headers={'X-Board-Token': fixture.board.token})[0], 201)
        self.assertEqual(fixture.call('POST', '/api/nodes/local/approvals', payload,
                                     headers={'Cookie': cookie, 'Origin': f'http://127.0.0.1:{fixture.port}'})[0], 403)
        from tatai.core.human_inputs import board_human_inputs
        ledger = board_human_inputs(fixture.board)
        self.addCleanup(ledger.close)
        event = ledger.record(session_id=AUTH_SID, source='board', principal='browser:local', text='确认动作')
        second = ledger.record(session_id=AUTH_SID, source='board', principal='browser:local', text='第二次确认')
        status, _, raw = fixture.call('GET', '/api/sessions/' + AUTH_SID + '/human-inputs?after_event_id=' + event['event_id'],
                                      headers={'X-Board-Token': fixture.board.token})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['events'], [second])
        status, _, raw = fixture.call('GET', '/api/nodes/local/sessions/' + AUTH_SID + '/human-inputs',
                                      headers={'X-Board-Token': fixture.board.token})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['events'], [event, second])
        remote = fixture.remote_headers(token=fixture.board.connector_token)
        self.assertEqual(fixture.call('POST', '/api/approvals', payload, headers=remote)[0], 201)
        self.assertEqual(fixture.call('GET', '/api/nodes/local/approvals', headers=remote)[0], 403)

    def test_whitelist_specification_is_verified_without_transport_dependencies(self):
        from tatai.remote import routes as remote_routes
        check = WhitelistTest()
        with mock.patch.dict(globals(), {'routes': remote_routes}):
            check.test_route_table_is_exactly_the_specification()
            check.test_row_approvals_routes()
            check.test_human_inputs_whitelist_and_share_isolation()

    def test_direct_evidence_proxy_and_invalid_query(self):
        from types import SimpleNamespace
        from tatai.core import nodes
        sid = self._payload()['session_id']
        with mock.patch.object(nodes, 'resolve_node_target', return_value=('direct', {'timeout': 5})), \
             mock.patch.object(nodes, '_direct_http_request', return_value=(200, b'{"events":[]}', 1)) as request:
            status, data = nodes.proxy_node_human_inputs(SimpleNamespace(), 'mac', sid,
                                                        query_params={'limit': ['2']})
            self.assertEqual(status, 200)
            self.assertEqual(data['namespaced_session_id'], 'mac:' + sid)
            self.assertEqual(request.call_args.args[1:3], ('GET', '/api/sessions/' + sid + '/human-inputs?limit=2'))
        for query in ({'bad': ['1']}, {'limit': ['0']}, {'limit': ['1', '2']}, {'after_event_id': ['bad cursor']}):
            with self.assertRaises(ValueError):
                nodes.proxy_node_human_inputs(SimpleNamespace(), 'mac', sid, query_params=query)
class ExternalBusinessWhitelistWithoutCryptoTest(unittest.TestCase):
    def test_external_routes_and_share_isolation(self):
        from tatai.remote import routes as route_table
        cases = [('POST', '/api/approvals', [('content-type', 'application/json')], 100),
                 ('GET', '/api/sessions/' + SID + '/human-inputs?after_event_id=hin_000000000001&limit=20', [], 0),
                 ('GET', '/api/approvals?state=decided', [], 0)]
        for method, target, headers, length in cases:
            self.assertTrue(route_table.check_request(method, target, headers, length, {}).allowed)
        for mode in ('view', 'chat'):
            for method, target, headers, length in cases:
                self.assertFalse(route_table.check_request(method, target, headers, length, {},
                    route_table.share_routes_for(SID, mode)).allowed)
