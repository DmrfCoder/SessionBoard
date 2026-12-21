"""Multi-computer E2EE peer client hub for the local Tower daemon.

Allows a local Tower dashboard (served on 127.0.0.1 with DirectTransport only) to bind
other Tower computers via their custom slug + 6-digit access PIN (SPAKE2) and maintain
warm end-to-end encrypted sessions (DeviceHandshake + SecureSession) in the background,
proxying HTTP and SSE streams transparently under ``/api/peers/<agent_id>/api/...``.
"""

import asyncio
from collections import OrderedDict
import concurrent.futures
import errno
import json
import logging
import os
from pathlib import Path
import random
import socket
import stat
import threading
import time
from urllib.parse import urlsplit
import zlib

from . import envelope
from .backend import available as crypto_available
from .constants import (
    EnvelopeType,
    ErrorCode,
    ID_SIZE,
    MAX_ENVELOPE_SIZE,
    MAX_RESPONSE_BODY,
    PING_SIZE,
    PUBLIC_KEY_SIZE,
    SUPPORTED_VERSIONS,
    request_headers_for,
)
from .errors import RelayProtocolError
from .handshake import DeviceHandshake
from .ids import agent_id_for, device_id_for
from .keys import Identity, SystemRandomness
from .link import RelayEndpoint, _websockets, verified_context, websockets_available
from .session import (
    Accepted,
    DataReceived,
    PongReceived,
    ResponseReceived,
    SecureSession,
    SessionClosed,
    StreamCancelled,
)
from .settings import DEFAULT_RELAY_URL
from .spake2 import DevicePinUnlock, validate_pin
from .storage import StorageError, relay_directory
from .wire import b64url_decode, b64url_encode, encode_name

LOG = logging.getLogger('tatai.remote.peer_hub')

PEERS_FILENAME = 'peers.json'
PEERS_FILE_VERSION = 1
MAX_BOUND_PEERS = 16
HANDSHAKE_TIMEOUT = 15.0
OPEN_TIMEOUT = 12.0
MIRROR_FALLBACK_INTERVAL = 60.0
MIRROR_DEBOUNCE = 0.35
MIRROR_MAX_AGE = 120.0
ETAG_CACHE_ENTRIES = 32
ETAG_CACHE_BYTES = 2 * 1024 * 1024
IDLE_PING_SECONDS = 25.0
IDLE_TIMEOUT_SECONDS = 75.0


class PeerError(RuntimeError):
    """User-facing error raised when binding or reaching a bound remote computer."""

    def __init__(self, message, *, status=400, code='peer_error'):
        super().__init__(message)
        self.status = status
        self.code = code


def _default_local_device_name():
    try:
        host = socket.gethostname().split('.')[0].strip()
    except OSError:
        host = ''
    name = f'{host} · Tower' if host else '本地 Tower'
    while len(name.encode('utf-8')) > 96:
        name = name[:-1]
    return name or '本地 Tower'


def parse_target_input(raw_target, default_relay_url=DEFAULT_RELAY_URL):
    """Parse either a bare slug (``home-mac``) or a full access URL (``https://jofun.net/tower/home-mac``).

    Returns ``(relay_url, slug)``.
    """
    text = str(raw_target or '').strip()
    if not text:
        raise PeerError('请填写另一台电脑的专属链接或后缀', status=400, code='invalid_slug')
    fallback = str(default_relay_url or DEFAULT_RELAY_URL).strip() or DEFAULT_RELAY_URL

    if '://' in text:
        parts = urlsplit(text)
        if not parts.hostname:
            raise PeerError('专属链接格式无效，请检查后重试', status=400, code='invalid_url')
        segs = [s for s in (parts.path or '').split('/') if s]
        if not segs:
            raise PeerError('链接中缺少电脑专属路径后缀（例如 https://jofun.net/tower/你的后缀）', status=400, code='invalid_slug')
        slug_raw = segs[-1]
        base_segs = segs[:-1]
        authority = parts.hostname.lower() if parts.port is None else f'{parts.hostname.lower()}:{parts.port}'
        base_path = '/' + '/'.join(base_segs) if base_segs else ''
        relay_url = f'{parts.scheme.lower()}://{authority}{base_path}'
    else:
        trimmed = text.strip('/')
        if '/' in trimmed:
            slug_raw = trimmed.split('/')[-1]
        else:
            slug_raw = trimmed
        relay_url = fallback

    try:
        slug = envelope.normalize_slug(slug_raw)
    except ValueError as exc:
        raise PeerError(str(exc), status=400, code='invalid_slug') from None
    return relay_url, slug


def _pin_error_message(code):
    mapping = {
        ErrorCode.SLUG_NOT_FOUND: '未找到该专属后缀对应的电脑，请检查拼写并确认对方已开启远程访问',
        ErrorCode.AGENT_OFFLINE: '目标电脑当前不在线，请确认那台电脑上的 Tower 正在运行且已连接中继',
        ErrorCode.PIN_INVALID: '6 位访问密码不正确，请核对后重试',
        ErrorCode.PIN_LOCKED: '密码连续错误次数过多，目标电脑已暂时锁定，请稍后再试',
        ErrorCode.DEVICE_LIMIT: '目标电脑已达到最大授权设备数上限，请先在对方电脑移除不用的旧设备',
        ErrorCode.RATE_LIMITED: '请求过于频繁，请稍后再试',
        ErrorCode.TOO_MANY_CLIENTS: '目标电脑当前并发连接数已满，请稍后再试',
        ErrorCode.UNSUPPORTED_VERSION: '对方电脑的 Tower 版本不兼容，请双方升级到最新版',
        ErrorCode.TIMEOUT: '连接目标电脑超时，请检查网络状态后重试',
    }
    return mapping.get(code, '连接或验证失败，请稍后重试')


def _close_code_to_error(ws_code):
    if isinstance(ws_code, int) and 4000 <= ws_code <= 4999:
        return ws_code - 4000
    return ErrorCode.SHUTDOWN


class PeerStore:
    """Owner-only 0600 JSON persistence for bound remote computers (``<DATA_DIR>/relay/peers.json``)."""

    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self._lock = threading.RLock()

    def _path(self):
        return Path(relay_directory(self.data_dir)) / PEERS_FILENAME

    def load(self):
        with self._lock:
            path = self._path()
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
            fd = -1
            try:
                fd = os.open(str(path), flags)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise StorageError('peers.json 权限或类型不安全')
                if info.st_size > 2 * 1024 * 1024:
                    raise StorageError('peers.json 文件过大')
                with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                    fd = -1
                    doc = json.load(handle)
            except FileNotFoundError:
                return []
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise StorageError('拒绝读取符号链接 peers.json') from None
                return []
            except (ValueError, TypeError):
                return []
            finally:
                if fd >= 0:
                    os.close(fd)
            raw_peers = doc.get('peers') if isinstance(doc, dict) else None
            if not isinstance(raw_peers, list):
                return []
            out = []
            for item in raw_peers:
                if not isinstance(item, dict):
                    continue
                if not item.get('agent_id') or not item.get('agent_public') or not item.get('device_private_pkcs8'):
                    continue
                out.append(dict(item))
            return out

    def save(self, records):
        with self._lock:
            path = self._path()
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                existing = os.lstat(str(path))
                if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid():
                    raise StorageError('peers.json 目标路径不安全')
            except FileNotFoundError:
                pass
            payload = {
                'version': PEERS_FILE_VERSION,
                'peers': records,
            }
            tmp = path.with_name(f'.{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp')
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, 'O_NOFOLLOW', 0)
                | getattr(os, 'O_CLOEXEC', 0)
            )
            fd = os.open(str(tmp), flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    fd = -1
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                    handle.write('\n')
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                if fd >= 0:
                    os.close(fd)
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            os.replace(str(tmp), str(path))


class _StreamState:
    __slots__ = ('stream_id', 'sse_queue', 'response_future', 'status', 'headers', 'body', 'inflater', 'done', 'mirror_events')

    def __init__(self, stream_id, *, sse_queue=None, response_future=None):
        self.stream_id = stream_id
        self.sse_queue = sse_queue
        self.response_future = response_future
        self.status = None
        self.headers = ()
        self.body = bytearray()
        self.inflater = None
        self.done = False
        self.mirror_events = False


class _PeerWorker:
    """Maintains one persistent E2EE SecureSession to a remote Tower computer."""

    def __init__(self, record, *, allow_insecure_loopback=False, ssl_context=None, on_change=None):
        self.record = dict(record)
        self.agent_id_str = str(record['agent_id'])
        self.agent_id = b64url_decode(self.agent_id_str, ID_SIZE)
        self.agent_public = b64url_decode(record['agent_public'], PUBLIC_KEY_SIZE)
        self.identity = Identity.from_pkcs8_pem(b64url_decode(record['device_private_pkcs8']))
        self.device_id_str = str(record.get('device_id') or b64url_encode(device_id_for(self.identity.public_raw)))
        self.allow_insecure_loopback = allow_insecure_loopback
        self.ssl_context = ssl_context
        self._on_change = on_change

        self._lock = threading.RLock()
        self.state = 'idle'
        self.reason = None
        self.agent_name = str(record.get('agent_name') or '远程电脑')
        self.alias = str(record.get('alias') or '')
        self.slug = str(record.get('slug') or '')
        self.relay_url = str(record.get('relay_url') or DEFAULT_RELAY_URL)
        self.paired_at = float(record.get('paired_at') or 0.0)
        self.connected_at = None
        self.last_sync_at = None
        self.metrics = {'total': 0, 'running': 0, 'unread': 0, 'pending': 0, 'attention': 0}

        self._loop = None
        self._task = None
        self._stop = False
        self._nudge_event = None
        self._ws = None
        self._session = None
        self._streams = {}
        self._etag_cache = OrderedDict()
        self._etag_cache_bytes = 0
        self._sessions_mirror = None
        self._mirror_sse_live = False
        self._mirror_rev = 0
        self._mirror_token = None
        self._mirror_event_buffer = b''
        self._mirror_generation = 0
        self._mirror_fetch = None
        self._mirror_wake = asyncio.Event()
        self._mirror_writes = 0
        self._connected_event = None
        self._window_event = None

    def snapshot(self):
        with self._lock:
            display = self.alias.strip() or self.agent_name or self.slug or '远程电脑'
            return {
                'id': self.agent_id_str,
                'kind': 'remote',
                'name': display,
                'agentName': self.agent_name,
                'alias': self.alias,
                'slug': self.slug,
                'relayUrl': self.relay_url,
                'state': self.state,
                'reason': self.reason,
                'pairedAt': self.paired_at,
                'connectedAt': self.connected_at,
                'lastSyncAt': self.last_sync_at,
                'mirrorRev': self._mirror_rev,
                'mirrorSyncedAt': self._sessions_mirror['synced_at'] if self._sessions_mirror else None,
                'mirrorLive': self._mirror_sse_live,
                'eventToken': self._mirror_token.decode('utf-8', 'replace') if self._mirror_token else None,
                'totalCount': self.metrics['total'],
                'runningCount': self.metrics['running'],
                'unreadCount': self.metrics['unread'],
                'pendingCount': self.metrics['pending'],
                'attentionCount': self.metrics.get('attention', self.metrics['unread'] + self.metrics['pending']),
            }

    def update_record(self, **fields):
        with self._lock:
            if 'alias' in fields:
                self.alias = str(fields['alias'] or '').strip()
                self.record['alias'] = self.alias
            if 'agent_name' in fields and fields['agent_name']:
                self.agent_name = str(fields['agent_name'])
                self.record['agent_name'] = self.agent_name
            if 'slug' in fields and fields['slug']:
                self.slug = str(fields['slug'])
                self.record['slug'] = self.slug
            if 'relay_url' in fields and fields['relay_url']:
                self.relay_url = str(fields['relay_url'])
                self.record['relay_url'] = self.relay_url

    def _set_state(self, state, reason=None):
        with self._lock:
            changed = (self.state != state or self.reason != reason)
            self.state = state
            self.reason = reason
            if state == 'connected':
                self.connected_at = time.time()
        if changed:
            self._notify_change()

    def _notify_change(self):
        if self._on_change:
            try:
                self._on_change(self)
            except Exception:
                pass

    def start(self, loop):
        self._loop = loop
        self._stop = False
        self._nudge_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self._window_event = asyncio.Event()
        self._task = loop.create_task(self._run_loop())

    def stop(self):
        self._stop = True
        if self._nudge_event is not None:
            self._nudge_event.set()
        if self._ws is not None:
            asyncio.create_task(self._close_ws_quiet(self._ws))
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._fail_all_streams(PeerError('已断开远程电脑连接', status=503, code='peer_closed'))

    def nudge(self):
        if self._nudge_event is not None:
            self._nudge_event.set()

    async def _close_ws_quiet(self, ws, code=1000):
        try:
            await ws.close(code)
        except Exception:
            pass

    def _fail_all_streams(self, err):
        streams = list(self._streams.values())
        self._streams.clear()
        for st in streams:
            if st.done:
                continue
            st.done = True
            if st.response_future is not None and not st.response_future.done():
                st.response_future.set_exception(err)
            if st.sse_queue is not None:
                try:
                    st.sse_queue.put_nowait(('error', err))
                except asyncio.QueueFull:
                    pass

    async def _flush_session(self):
        session = self._session
        ws = self._ws
        if session is None or ws is None:
            return
        for rec in session.data_to_send():
            await ws.send(envelope.encode_client_data(rec))

    async def _run_loop(self):
        attempt = 0
        while not self._stop:
            self._nudge_event.clear()
            attempt += 1
            self._set_state('connecting', None)
            reason = 'interrupted'
            connected_ok = False
            try:
                reason, connected_ok = await self._run_once()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                LOG.debug('peer %s connection error: %s', self.agent_id_str[:8], exc)
                reason = 'unreachable'
            finally:
                self._session = None
                self._ws = None
                self._etag_cache.clear()
                self._etag_cache_bytes = 0
                if self._connected_event is not None:
                    self._connected_event.clear()
                if self._window_event is not None:
                    self._window_event.set()
                self._fail_all_streams(PeerError('与远程电脑的连接已中断', status=503, code='peer_disconnected'))

            if self._stop:
                return
            if connected_ok:
                attempt = 0
            if reason == 'revoked':
                self._set_state('revoked', 'revoked')
                await self._nudge_event.wait()
                continue
            if reason == 'offline':
                self._set_state('offline', 'offline')
                delay = min(30.0, 5.0 * (2 ** max(0, min(attempt - 1, 3))))
            else:
                self._set_state('waiting', reason)
                delay = min(30.0, 1.5 * (2 ** max(0, min(attempt - 1, 4))))
            delay = delay * (0.85 + 0.3 * random.random())
            try:
                await asyncio.wait_for(self._nudge_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _run_once(self):
        connect, ConnectionClosed, InvalidHandshake, InvalidURI = _websockets()
        endpoint = RelayEndpoint(self.relay_url, allow_insecure_loopback=self.allow_insecure_loopback)
        kwargs = {
            'max_size': MAX_ENVELOPE_SIZE,
            'compression': None,
            'ping_interval': None,
            'open_timeout': OPEN_TIMEOUT,
            'proxy': None,
            'logger': LOG,
        }
        if endpoint.secure:
            kwargs['ssl'] = verified_context(self.ssl_context)

        try:
            ws = await connect(endpoint.client_url, **kwargs)
        except (OSError, TimeoutError, InvalidHandshake, InvalidURI, asyncio.TimeoutError):
            return 'unreachable', False

        self._ws = ws
        connected_ok = False
        authenticated = False
        try:
            await ws.send(envelope.encode_client_open(self.agent_id))
            raw = await asyncio.wait_for(ws.recv(), timeout=HANDSHAKE_TIMEOUT)
            if isinstance(raw, str):
                return 'interrupted', False
            env = envelope.parse_envelope(raw)
            if env.type == EnvelopeType.ERROR:
                if env.code == ErrorCode.AGENT_OFFLINE:
                    return 'offline', False
                return 'interrupted', False
            if env.type != EnvelopeType.CLIENT_OPENED:
                return 'interrupted', False

            hs = DeviceHandshake(self.agent_id, self.agent_public, self.identity, SystemRandomness(),
                                 versions=SUPPORTED_VERSIONS)
            await ws.send(envelope.encode_client_data(hs.start()))

            reply_payload = await self._recv_client_data(ws, timeout=HANDSHAKE_TIMEOUT)
            auth_payload = hs.receive_reply(reply_payload)
            await ws.send(envelope.encode_client_data(auth_payload))

            now = time.monotonic()
            session = SecureSession('device', hs.result.keys, hs.result.version, now)
            self._session = session

            accept_payload = await self._recv_client_data(ws, timeout=HANDSHAKE_TIMEOUT)
            events = session.receive(accept_payload, time.monotonic())
            accepted = next((ev for ev in events if isinstance(ev, Accepted)), None)
            if accepted is None:
                closed = next((ev for ev in events if isinstance(ev, SessionClosed)), None)
                if closed is not None and closed.code in (ErrorCode.REVOKED, ErrorCode.DEVICE_NOT_RECOGNIZED):
                    return 'revoked', False
                return 'interrupted', False

            authenticated = True
            connected_ok = True
            if accepted.agent_name:
                self.update_record(agent_name=accepted.agent_name)
            self._set_state('connected', None)
            self._connected_event.set()
            await self._flush_session()

            mirror_task = asyncio.create_task(self._mirror_loop(session))

            tick_task = asyncio.create_task(self._tick_loop(ws, session))
            try:
                while not self._stop:
                    raw = await ws.recv()
                    if isinstance(raw, str):
                        break
                    env = envelope.parse_envelope(raw)
                    if env.type == EnvelopeType.PING:
                        await ws.send(envelope.encode_ping(EnvelopeType.PONG, env.payload))
                    elif env.type == EnvelopeType.PONG:
                        continue
                    elif env.type == EnvelopeType.ERROR:
                        if env.code == ErrorCode.AGENT_OFFLINE:
                            return 'offline', connected_ok
                        if authenticated and env.code in (ErrorCode.REVOKED, ErrorCode.DEVICE_NOT_RECOGNIZED):
                            return 'revoked', connected_ok
                        return 'interrupted', connected_ok
                    elif env.type == EnvelopeType.CLIENT_DATA:
                        evs = session.receive(env.payload, time.monotonic())
                        should_stop, close_reason = self._handle_session_events(evs, session)
                        await self._flush_session()
                        if self._window_event is not None:
                            self._window_event.set()
                        if should_stop:
                            return close_reason, connected_ok
            finally:
                tick_task.cancel()
                mirror_task.cancel()
                self._set_mirror_live(False)
                fetch = self._mirror_fetch
                if fetch is not None:
                    fetch.cancel()
                await asyncio.gather(tick_task, mirror_task, *([fetch] if fetch else []),
                                     return_exceptions=True)
        except ConnectionClosed as exc:
            code = _close_code_to_error(exc.code)
            if code == ErrorCode.AGENT_OFFLINE:
                return 'offline', connected_ok
            if authenticated and code in (ErrorCode.REVOKED, ErrorCode.DEVICE_NOT_RECOGNIZED):
                return 'revoked', connected_ok
            return 'interrupted', connected_ok
        except RelayProtocolError as exc:
            if exc.code == ErrorCode.AGENT_OFFLINE:
                return 'offline', connected_ok
            if authenticated and exc.code in (ErrorCode.REVOKED, ErrorCode.DEVICE_NOT_RECOGNIZED):
                return 'revoked', connected_ok
            return 'interrupted', connected_ok
        except (OSError, TimeoutError, asyncio.TimeoutError):
            return 'interrupted', connected_ok
        finally:
            await self._close_ws_quiet(ws)
        return 'interrupted', connected_ok

    async def _recv_client_data(self, ws, timeout):
        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.05, deadline - time.monotonic())
            raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            if isinstance(raw, str):
                raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'text frame')
            env = envelope.parse_envelope(raw)
            if env.type == EnvelopeType.PING:
                await ws.send(envelope.encode_ping(EnvelopeType.PONG, env.payload))
                continue
            if env.type == EnvelopeType.PONG:
                continue
            if env.type == EnvelopeType.ERROR:
                raise RelayProtocolError(env.code, 'relay error')
            if env.type == EnvelopeType.CLIENT_DATA:
                return env.payload
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected envelope during handshake')

    async def _tick_loop(self, ws, session):
        try:
            while not self._stop and session.is_open:
                await asyncio.sleep(2.0)
                now = time.monotonic()
                evs = session.tick(now)
                await self._flush_session()
                for ev in evs:
                    if isinstance(ev, SessionClosed):
                        await self._close_ws_quiet(ws)
                        return
        except asyncio.CancelledError:
            return
        except Exception:
            return

    def _handle_session_events(self, events, session):
        for ev in events:
            if isinstance(ev, PongReceived):
                continue
            if isinstance(ev, SessionClosed):
                if ev.code in (ErrorCode.REVOKED, ErrorCode.DEVICE_NOT_RECOGNIZED):
                    return True, 'revoked'
                return True, 'interrupted'
            if isinstance(ev, ResponseReceived):
                st = self._streams.get(ev.stream_id)
                if st is None:
                    continue
                st.status = ev.status
                st.headers = ev.headers
                if st.sse_queue is not None:
                    try:
                        st.sse_queue.put_nowait(('head', (ev.status, ev.headers)))
                    except asyncio.QueueFull:
                        pass
                elif session.version >= 2 and not ev.end_stream and dict(ev.headers).get('content-encoding') == 'gzip':
                    st.inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    st.headers = tuple((k, v) for k, v in ev.headers if k not in ('content-encoding', 'content-length'))
                if ev.end_stream:
                    self._finish_stream(st)
            elif isinstance(ev, DataReceived):
                st = self._streams.get(ev.stream_id)
                if ev.data:
                    try:
                        session.ack(ev.stream_id, len(ev.data))
                    except Exception:
                        pass
                if st is None:
                    continue
                if st.sse_queue is not None:
                    if ev.data:
                        if st.mirror_events and st.status == 200:
                            self._consume_mirror_events(ev.data)
                        try:
                            st.sse_queue.put_nowait(('data', ev.data))
                        except asyncio.QueueFull:
                            pass
                    if ev.end_stream:
                        self._finish_stream(st)
                else:
                    try:
                        self._append_response_data(st, ev.data, ev.end_stream)
                    except PeerError as err:
                        session.cancel(ev.stream_id)
                        self._streams.pop(ev.stream_id, None)
                        if not st.response_future.done():
                            st.response_future.set_exception(err)
                        continue
                    if ev.end_stream:
                        self._finish_stream(st)
            elif isinstance(ev, StreamCancelled):
                st = self._streams.pop(ev.stream_id, None)
                if st is not None and not st.done:
                    if st.mirror_events:
                        self._set_mirror_live(False)
                    st.done = True
                    err = PeerError('远程请求被中断', status=502, code='stream_cancelled')
                    if st.response_future is not None and not st.response_future.done():
                        st.response_future.set_exception(err)
                    if st.sse_queue is not None:
                        try:
                            st.sse_queue.put_nowait(('error', err))
                        except asyncio.QueueFull:
                            pass
        return False, None

    @staticmethod
    def _append_response_data(st, data, end_stream):
        remaining = MAX_RESPONSE_BODY - len(st.body)
        if st.inflater is not None:
            try:
                data = st.inflater.decompress(data, remaining + 1)
            except zlib.error:
                raise PeerError('远程 gzip 响应无效', status=502, code='invalid_gzip') from None
        if len(data) > remaining:
            raise PeerError('远程响应超过大小上限', status=502, code='response_too_large')
        if st.inflater is not None and (st.inflater.unused_data or (end_stream and not st.inflater.eof)):
            raise PeerError('远程 gzip 响应无效', status=502, code='invalid_gzip')
        st.body.extend(data)

    def _finish_stream(self, st):
        self._streams.pop(st.stream_id, None)
        if st.done:
            return
        st.done = True
        if st.mirror_events:
            self._set_mirror_live(False)
        if st.response_future is not None and not st.response_future.done():
            st.response_future.set_result((st.status or 502, st.headers, bytes(st.body)))
        if st.sse_queue is not None:
            try:
                st.sse_queue.put_nowait(('end', None))
            except asyncio.QueueFull:
                pass

    async def _ensure_connected(self, timeout=8.0):
        if self._session is not None and self._session.is_open:
            return self._session
        if self.state == 'revoked':
            raise PeerError('该电脑的免密授权已被移除，请重新输入 6 位密码绑定', status=401, code='peer_revoked')
        self.nudge()
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            if self.state == 'offline':
                raise PeerError(f'「{self.alias or self.agent_name}」当前离线', status=503, code='peer_offline') from None
            raise PeerError(f'连接「{self.alias or self.agent_name}」超时', status=504, code='peer_timeout') from None
        if self._session is None or not self._session.is_open:
            raise PeerError('远程电脑未连接', status=503, code='peer_offline')
        return self._session

    def _invalidate_mirror(self):
        self._mirror_generation += 1
        if self._sessions_mirror is not None:
            self._sessions_mirror['dirty'] = True

    def _set_mirror_live(self, live):
        with self._lock:
            if live == self._mirror_sse_live:
                return
            self._mirror_sse_live = live
        self._notify_change()

    async def _mirror_loop(self, session):
        self._invalidate_mirror()
        self._mirror_wake.set()
        refresh = asyncio.create_task(self._refresh_mirror_loop(session))
        try:
            await self._subscribe_mirror_events(session)
        finally:
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)
            self._mirror_wake.clear()

    async def _subscribe_mirror_events(self, session):
        retry = 1.0
        while session.is_open:
            stream_id = None
            opened_at = time.monotonic()
            with self._lock:
                self._mirror_token = None
            self._mirror_event_buffer = b''
            try:
                stream_id, queue = await self.open_sse('/api/events', mirror_events=True)
                kind, payload = await asyncio.wait_for(queue.get(), timeout=12.0)
                if kind == 'head' and payload[0] == 200:
                    while True:
                        kind, _ = await asyncio.wait_for(queue.get(), timeout=45.0)
                        if kind != 'data':
                            break
            except Exception as exc:
                LOG.debug('peer %s mirror event stream interrupted: %s', self.agent_id_str[:8], exc)
            finally:
                self._set_mirror_live(False)
                if stream_id is not None:
                    await self.cancel_stream(stream_id)
            with self._lock:
                received_token = self._mirror_token is not None
            if received_token and time.monotonic() - opened_at >= 15.0:
                retry = 1.0
            await asyncio.sleep(retry)
            retry = min(60.0, retry * 2)

    def _consume_mirror_events(self, chunk):
        pending = (self._mirror_event_buffer + chunk).replace(b'\r\n', b'\n')
        while b'\n\n' in pending:
            frame, pending = pending.split(b'\n\n', 1)
            lines = frame.split(b'\n')
            if any(line.startswith(b'event:') and line[6:].strip() != b'message' for line in lines):
                continue
            token = next((line[5:].strip() for line in lines if line.startswith(b'data:')), None)
            with self._lock:
                if not token or token == self._mirror_token:
                    continue
                self._mirror_token = token
                self._mirror_sse_live = True
                self._invalidate_mirror()
            self._mirror_wake.set()
            self._notify_change()
        if len(pending) > 64 * 1024:
            # A malformed frame can hide missed changes. Wait for a fresh token.
            with self._lock:
                self._mirror_token = None
                self._invalidate_mirror()
            self._set_mirror_live(False)
            pending = b''
        self._mirror_event_buffer = pending

    async def _refresh_mirror_loop(self, session):
        first = True
        while session.is_open:
            try:
                await asyncio.wait_for(self._mirror_wake.wait(), timeout=MIRROR_FALLBACK_INTERVAL)
            except asyncio.TimeoutError:
                if self._mirror_sse_live and self._sessions_mirror and not self._sessions_mirror['dirty']:
                    continue
            if not first:
                await asyncio.sleep(MIRROR_DEBOUNCE)
            first = False
            self._mirror_wake.clear()
            if self._mirror_writes:
                continue
            if (self._mirror_sse_live and self._sessions_mirror and not self._sessions_mirror['dirty']):
                continue
            try:
                await self._get_mirror(session, 12.0)
            except Exception as exc:
                LOG.debug('peer %s mirror refresh failed: %s', self.agent_id_str[:8], exc)

    async def _get_mirror(self, session, timeout):
        # One fetch at a time. Readers arriving after invalidation cannot join
        # an older fetch as their final result.
        generation = self._mirror_generation
        while True:
            task = self._mirror_fetch
            if task is None or task.done():
                task = asyncio.create_task(self._fetch_mirror(session, timeout, self._mirror_generation))
                self._mirror_fetch = task
            fetched_generation, response = await asyncio.shield(task)
            if fetched_generation >= generation:
                return response

    async def _fetch_mirror(self, session, timeout, generation):
        mirror = self._sessions_mirror
        with self._lock:
            token = self._mirror_token
        headers = [('accept', 'application/json')]
        if mirror and mirror['etag']:
            headers.append(('if-none-match', mirror['etag']))
        status, headers, body = await self._request_http(session, 'GET', '/api/sessions', headers, b'', timeout)
        if status == 304:
            if not mirror or not mirror['etag'] or dict(headers).get('etag', mirror['etag']) != mirror['etag']:
                raise PeerError('远程缓存校验响应无效', status=502, code='invalid_etag_response')
            status, headers, body = mirror['status'], mirror['headers'], mirror['body']
        if (status == 200 and self._session is session and generation == self._mirror_generation
                and not self._mirror_writes):
            changed = mirror is None or mirror['body'] != body
            with self._lock:
                self._sessions_mirror = {
                    'status': status, 'headers': headers, 'body': body,
                    'etag': dict(headers).get('etag'), 'synced_at': time.time(),
                    'event_token': token,
                    'dirty': False,
                    'synced_monotonic': time.monotonic(),
                }
                if changed:
                    self._ingest_sessions_metrics(body)
                    self._mirror_rev += 1
            if changed:
                self._notify_change()
        return generation, (status, headers, body)

    async def request_http(self, method, path_with_query, headers=(), body=b'', timeout=25.0):
        writes = method not in ('GET', 'HEAD')
        if writes:
            self._mirror_writes += 1
            self._invalidate_mirror()
        try:
            session = await self._ensure_connected(timeout=min(8.0, timeout))
            if method != 'GET' or path_with_query not in ('/api/sessions', '/api/sessions?') or body:
                return await self._request_http(session, method, path_with_query, headers, body, timeout)
            mirror = self._sessions_mirror
            if (self.state == 'connected' and self._mirror_sse_live and mirror and not mirror['dirty']
                    and time.monotonic() - mirror['synced_monotonic'] < MIRROR_MAX_AGE):
                status, response_headers, response_body = mirror['status'], mirror['headers'], mirror['body']
                response_headers = (*response_headers, ('x-tower-mirror', 'hit'))
            else:
                status, response_headers, response_body = await asyncio.wait_for(
                    self._get_mirror(session, timeout), timeout=timeout,
                )
            if status == 200:
                from tatai.web.handler import _etag_matches

                request_tag = next((v for k, v in headers if k.lower() == 'if-none-match'), None)
                if _etag_matches(request_tag, dict(response_headers).get('etag')):
                    return 304, response_headers, b''
            return status, response_headers, response_body
        except asyncio.TimeoutError:
            raise PeerError('远程电脑响应超时', status=504, code='peer_timeout') from None
        finally:
            if writes:
                self._mirror_writes -= 1
                self._invalidate_mirror()
                self._mirror_wake.set()

    async def _request_http(self, session, method, path_with_query, headers, body, timeout):
        allowed = request_headers_for(session.version)
        clean_headers = [(k.lower(), str(v)) for k, v in headers if k.lower() in allowed]
        body_bytes = bytes(body or b'')
        cache_key = cached = None
        if session.version >= 2:
            names = {k for k, _ in clean_headers}
            if 'accept-encoding' not in names:
                clean_headers.append(('accept-encoding', 'gzip'))
            if method == 'GET' and not body_bytes and 'if-none-match' not in names:
                cache_key = (path_with_query, tuple(sorted(clean_headers)))
                cached = self._etag_cache.get(cache_key)
                if cached is not None:
                    self._etag_cache.move_to_end(cache_key)
                    clean_headers.append(('if-none-match', cached[0]))
        try:
            stream_id = session.open_request(method, path_with_query, clean_headers, len(body_bytes))
        except ValueError as exc:
            raise PeerError(f'远程请求参数不受支持：{exc}', status=400, code='invalid_request') from None
        fut = self._loop.create_future()
        st = _StreamState(stream_id, response_future=fut)
        self._streams[stream_id] = st
        try:
            if body_bytes:
                deadline = time.monotonic() + float(timeout)
                offset = 0
                slice_size = 64 * 1024
                high_water = 512 * 1024
                global_high_water = 8 * 1024 * 1024
                while offset < len(body_bytes):
                    while (
                        session.is_open
                        and stream_id in self._streams
                        and (session.pending_bytes(stream_id) >= high_water or session.pending_bytes() >= global_high_water)
                    ):
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise asyncio.TimeoutError()
                        if self._window_event is None:
                            self._window_event = asyncio.Event()
                        self._window_event.clear()
                        await asyncio.wait_for(self._window_event.wait(), timeout=min(rem, 1.0))
                    if not session.is_open or stream_id not in self._streams:
                        break
                    piece = body_bytes[offset:offset + slice_size]
                    offset += len(piece)
                    session.send_data(stream_id, piece, end_stream=(offset >= len(body_bytes)))
                    await self._flush_session()
                remaining = max(0.05, deadline - time.monotonic())
            else:
                await self._flush_session()
                remaining = timeout
            status, resp_headers, resp_body = await asyncio.wait_for(fut, timeout=remaining)
            if cache_key is not None:
                tag = dict(resp_headers).get('etag')
                if status == 304:
                    if cached is None or tag != cached[0]:
                        raise PeerError('远程缓存校验响应无效', status=502, code='invalid_etag_response')
                    status, resp_headers, resp_body = 200, cached[1], cached[2]
                elif self._session is session:
                    self._remember_response(cache_key, tag if status == 200 else None, resp_headers, resp_body)
            if path_with_query == '/api/summary' and status == 200 and self._sessions_mirror is None:
                self._ingest_summary_metrics(resp_body)
            return status, resp_headers, resp_body
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            self._streams.pop(stream_id, None)
            try:
                session.cancel(stream_id)
                await self._flush_session()
            except Exception:
                pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise PeerError('远程电脑响应超时', status=504, code='peer_timeout') from None

    def _remember_response(self, key, tag, headers, body):
        old = self._etag_cache.pop(key, None)
        if old is not None:
            self._etag_cache_bytes -= len(old[2])
        if not tag or len(body) > ETAG_CACHE_BYTES:
            return
        self._etag_cache[key] = (tag, headers, body)
        self._etag_cache_bytes += len(body)
        while len(self._etag_cache) > ETAG_CACHE_ENTRIES or self._etag_cache_bytes > ETAG_CACHE_BYTES:
            _, (_, _, evicted) = self._etag_cache.popitem(last=False)
            self._etag_cache_bytes -= len(evicted)

    async def open_sse(self, path_with_query, *, mirror_events=False):
        session = await self._ensure_connected(timeout=8.0)
        stream_id = session.open_request('GET', path_with_query, (('accept', 'text/event-stream'),), 0)
        q = asyncio.Queue(maxsize=128)
        st = _StreamState(stream_id, sse_queue=q)
        st.mirror_events = mirror_events
        self._streams[stream_id] = st
        await self._flush_session()
        return stream_id, q

    async def cancel_stream(self, stream_id):
        self._streams.pop(stream_id, None)
        session = self._session
        if session is not None and session.is_open:
            try:
                session.cancel(stream_id)
                await self._flush_session()
            except Exception:
                pass

    def _ingest_sessions_metrics(self, body_bytes):
        from tatai.web.handlers import worktree

        try:
            doc = json.loads(body_bytes.decode('utf-8'))
            sessions = doc.get('sessions') if isinstance(doc, dict) else None
            if not isinstance(sessions, list):
                return
            active = [s for s in sessions if isinstance(s, dict) and not s.get('board_archived')]
            pending = running = unread = attention = 0
            for s in active:
                team = s.get('team') or {}
                needs_ruling = (team.get('enabled') and team.get('status') != 'running'
                                and (team.get('final_gate_state') or {}).get('status') == 'fuse_warning')
                needs_input = s.get('needs_input') or team.get('checkpoint')
                is_pending = bool(
                    needs_ruling or
                    s.get('needs_approval') or int(s.get('pending_approvals') or 0) > 0
                    or s.get('awaiting') == 'question' or (s.get('status') == 'running' and needs_input)
                )
                if is_pending:
                    pending += 1
                elif (s.get('status') in ('running', 'launching') or s.get('is_draft_creating')
                      or worktree.session_background_executing(s)):
                    running += 1
                is_unread = bool(s.get('unread'))
                unread += is_unread
                attention += bool(is_unread or is_pending or s.get('awaiting') or needs_input)
            with self._lock:
                self.metrics = {
                    'total': len(active),
                    'running': running,
                    'unread': unread,
                    'pending': pending,
                    'attention': attention,
                }
                self.last_sync_at = time.time()
        except Exception:
            pass

    async def _probe_summary_quiet(self):
        try:
            headers = (('accept', 'application/json'),)
            status, _, _ = await self.request_http('GET', '/api/summary', headers, timeout=12.0)
            if status in (403, 404):
                await self.request_http('GET', '/api/sessions', headers, timeout=12.0)
        except Exception:
            pass

    def _ingest_summary_metrics(self, body):
        try:
            doc = json.loads(body)
            total = doc['total_count']
            unread = doc['unread_count']
            pending = doc.get('pending_count', doc.get('needs_action_count'))
            running = doc.get('active_running_count', doc.get('running_count'))
            attention = doc.get('attention_count', unread + pending)
            metrics = {'total': total, 'running': running, 'unread': unread, 'pending': pending, 'attention': attention}
            if all(type(value) is int and value >= 0 for value in metrics.values()):
                with self._lock:
                    self.metrics = metrics
                    self.last_sync_at = time.time()
        except (ValueError, TypeError, KeyError):
            return


class PeerHub:
    """Thread-safe manager owning all bound remote peer workers on one asyncio daemon thread."""

    def __init__(self, data_dir, *, allow_insecure_loopback=False, ssl_context=None, on_peer_change=None):
        self.data_dir = Path(data_dir)
        self.store = PeerStore(self.data_dir)
        self.allow_insecure_loopback = allow_insecure_loopback
        self.ssl_context = ssl_context
        self._lock = threading.RLock()
        self._workers = {}
        self._order = []
        self._loop = None
        self._thread = None
        self._started = False
        self._stopped = False
        self._on_peer_change = on_peer_change
        self._load_initial()

    def _load_initial(self):
        records = self.store.load()
        with self._lock:
            for rec in records:
                aid = str(rec.get('agent_id') or '')
                if not aid or aid in self._workers:
                    continue
                try:
                    worker = _PeerWorker(
                        rec,
                        allow_insecure_loopback=self.allow_insecure_loopback,
                        ssl_context=self.ssl_context,
                        on_change=self._worker_changed,
                    )
                except Exception:
                    continue
                self._workers[aid] = worker
                self._order.append(aid)
                self._worker_changed(worker)
        if self._workers and crypto_available() and websockets_available():
            self._ensure_loop()

    def _worker_changed(self, worker):
        with self._lock:
            if not self._stopped and self._workers.get(worker.agent_id_str) is worker:
                self._publish_change(worker.snapshot())

    def _publish_change(self, snapshot):
        if self._on_peer_change is not None:
            try:
                self._on_peer_change(snapshot)
            except Exception:
                LOG.exception('peer change callback failed')

    def _ensure_loop(self):
        with self._lock:
            if self._stopped:
                return None
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            ready = threading.Event()
            loop_holder = {}

            def runner():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop_holder['loop'] = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        try:
                            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                        except Exception:
                            pass
                    loop.close()

            self._thread = threading.Thread(target=runner, name='tower-peer-hub', daemon=True)
            self._thread.start()
            ready.wait(timeout=5.0)
            self._loop = loop_holder.get('loop')
            self._started = True
            if self._loop is not None:
                for aid in list(self._order):
                    worker = self._workers.get(aid)
                    if worker is not None and worker._task is None:
                        self._loop.call_soon_threadsafe(worker.start, self._loop)
            return self._loop

    def _call_coro(self, coro, timeout=30.0):
        loop = self._ensure_loop()
        if loop is None:
            raise PeerError('多设备连接服务未就绪', status=503, code='hub_unavailable')
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise PeerError('远程电脑响应超时', status=504, code='peer_timeout') from None

    def _persist_locked(self):
        records = [dict(self._workers[aid].record) for aid in self._order if aid in self._workers]
        self.store.save(records)

    def list_peers(self):
        with self._lock:
            return [self._workers[aid].snapshot() for aid in self._order if aid in self._workers]

    def has_peer(self, agent_id):
        with self._lock:
            return agent_id in self._workers

    def bind_with_pin(self, target_input, pin, *, relay_url=None, alias='', local_agent_id=None, device_name=None):
        if not crypto_available() or not websockets_available():
            raise PeerError('当前环境缺少加密或 WebSocket 依赖，无法连接远程电脑', status=503, code='deps_missing')
        default_relay = str(relay_url or DEFAULT_RELAY_URL).strip() or DEFAULT_RELAY_URL
        resolved_relay, slug = parse_target_input(target_input, default_relay_url=default_relay)
        try:
            clean_pin = validate_pin(str(pin or ''))
        except ValueError as exc:
            raise PeerError(str(exc), status=400, code='invalid_pin') from None
        clean_alias = ' '.join(str(alias or '').split())[:48]
        dev_name = str(device_name or _default_local_device_name()).strip() or '本地 Tower'
        try:
            encode_name(dev_name)
        except ValueError:
            dev_name = '本地 Tower'

        try:
            endpoint = RelayEndpoint(resolved_relay, allow_insecure_loopback=self.allow_insecure_loopback)
        except ValueError as exc:
            raise PeerError(str(exc), status=400, code='invalid_relay_url') from None

        with self._lock:
            if len(self._workers) >= MAX_BOUND_PEERS:
                raise PeerError(f'最多支持绑定 {MAX_BOUND_PEERS} 台远程电脑，请先解绑不用的设备', status=400, code='peer_limit')

        record = self._call_coro(
            self._unlock_over_relay(endpoint, slug, clean_pin, dev_name, local_agent_id=local_agent_id),
            timeout=25.0,
        )
        record['relay_url'] = endpoint.pair_origin
        record['slug'] = slug
        record['alias'] = clean_alias
        record['paired_at'] = time.time()

        aid = record['agent_id']
        loop = self._ensure_loop()
        with self._lock:
            old = self._workers.get(aid)
            if old is not None and loop is not None:
                loop.call_soon_threadsafe(old.stop)
            worker = _PeerWorker(
                record,
                allow_insecure_loopback=self.allow_insecure_loopback,
                ssl_context=self.ssl_context,
                on_change=self._worker_changed,
            )
            self._workers[aid] = worker
            if aid not in self._order:
                self._order.append(aid)
            self._persist_locked()
            self._worker_changed(worker)
            if loop is not None:
                loop.call_soon_threadsafe(worker.start, loop)
        return worker.snapshot()

    async def _unlock_over_relay(self, endpoint, slug, pin, device_name, *, local_agent_id=None):
        connect, ConnectionClosed, InvalidHandshake, InvalidURI = _websockets()
        kwargs = {
            'max_size': MAX_ENVELOPE_SIZE,
            'compression': None,
            'ping_interval': None,
            'open_timeout': OPEN_TIMEOUT,
            'proxy': None,
            'logger': LOG,
        }
        if endpoint.secure:
            kwargs['ssl'] = verified_context(self.ssl_context)
        try:
            ws = await connect(endpoint.client_url, **kwargs)
        except (OSError, TimeoutError, InvalidHandshake, InvalidURI, asyncio.TimeoutError) as exc:
            raise PeerError(f'无法连接到中继服务（{endpoint.pair_origin}），请检查网络或地址', status=502, code='relay_unreachable') from exc

        try:
            await ws.send(envelope.encode_client_open_slug(slug))
            raw = await asyncio.wait_for(ws.recv(), timeout=HANDSHAKE_TIMEOUT)
            if isinstance(raw, str):
                raise PeerError('中继返回了异常帧', status=502, code='protocol_error')
            env = envelope.parse_envelope(raw)
            if env.type == EnvelopeType.ERROR:
                raise PeerError(_pin_error_message(env.code), status=400 if env.code == ErrorCode.SLUG_NOT_FOUND else 503, code='relay_error')
            if env.type != EnvelopeType.CLIENT_SLUG_OPENED:
                raise PeerError('中继响应异常，请稍后重试', status=502, code='protocol_error')

            target_agent_id_b64 = b64url_encode(env.agent_id)
            if local_agent_id and target_agent_id_b64 == local_agent_id:
                raise PeerError('这个专属后缀就是当前这台本机电脑，无需重复绑定自己', status=400, code='self_bind')

            identity = Identity.generate()
            spake = DevicePinUnlock(slug, pin, identity, device_name, SystemRandomness())
            await ws.send(envelope.encode_client_data(spake.start()))

            reply_payload = await self._recv_unlock_data(ws, timeout=HANDSHAKE_TIMEOUT)
            auth_payload = spake.receive_reply(reply_payload)
            await ws.send(envelope.encode_client_data(auth_payload))

            done_payload = await self._recv_unlock_data(ws, timeout=HANDSHAKE_TIMEOUT)
            result = spake.receive_done(done_payload)
            if result.status != ErrorCode.OK:
                raise PeerError(_pin_error_message(result.status), status=400, code='pin_failed')
            if result.agent_id != env.agent_id:
                raise PeerError('目标电脑身份密钥校验不匹配，已中止绑定', status=400, code='identity_mismatch')

            return {
                'agent_id': b64url_encode(result.agent_id),
                'agent_public': b64url_encode(result.agent_public),
                'device_id': b64url_encode(device_id_for(identity.public_raw)),
                'device_public': b64url_encode(identity.public_raw),
                'device_private_pkcs8': b64url_encode(identity.to_pkcs8_pem()),
                'agent_name': result.agent_name or slug,
            }
        except PeerError:
            raise
        except RelayProtocolError as exc:
            status = 403 if exc.code in (ErrorCode.PIN_INVALID, ErrorCode.PIN_LOCKED) else 400
            raise PeerError(_pin_error_message(exc.code), status=status, code='pin_protocol_error') from None
        except ConnectionClosed as exc:
            code = _close_code_to_error(exc.code)
            raise PeerError(_pin_error_message(code), status=503, code='connection_closed') from None
        except (asyncio.TimeoutError, TimeoutError, OSError):
            raise PeerError('连接目标电脑超时，请确认双方网络畅通后重试', status=504, code='timeout') from None
        finally:
            try:
                await ws.close(1000)
            except Exception:
                pass

    async def _recv_unlock_data(self, ws, timeout):
        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.05, deadline - time.monotonic())
            raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            if isinstance(raw, str):
                raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'text frame')
            env = envelope.parse_envelope(raw)
            if env.type == EnvelopeType.PING:
                await ws.send(envelope.encode_ping(EnvelopeType.PONG, env.payload))
                continue
            if env.type == EnvelopeType.PONG:
                continue
            if env.type == EnvelopeType.ERROR:
                raise RelayProtocolError(env.code, 'relay error')
            if env.type == EnvelopeType.CLIENT_DATA:
                return env.payload
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected envelope')

    def rename_peer(self, agent_id, alias):
        clean = ' '.join(str(alias or '').split())[:48]
        with self._lock:
            worker = self._workers.get(agent_id)
            if worker is None:
                raise PeerError('未找到该远程电脑', status=404, code='not_found')
            worker.update_record(alias=clean)
            self._persist_locked()
            self._worker_changed(worker)
            return worker.snapshot()

    def remove_peer(self, agent_id):
        with self._lock:
            worker = self._workers.pop(agent_id, None)
            if worker is None:
                raise PeerError('未找到该远程电脑', status=404, code='not_found')
            self._order = [x for x in self._order if x != agent_id]
            self._persist_locked()
            self._publish_change({**worker.snapshot(), 'state': 'removed', 'reason': None, 'mirrorLive': False})
            loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(worker.stop)
        return True

    def reconnect_peer(self, agent_id):
        with self._lock:
            worker = self._workers.get(agent_id)
            if worker is None:
                raise PeerError('未找到该远程电脑', status=404, code='not_found')
            loop = self._ensure_loop()
        if loop is not None:
            loop.call_soon_threadsafe(worker.nudge)
        return worker.snapshot()

    def proxy_http(self, agent_id, method, path_with_query, headers=(), body=b'', timeout=25.0):
        with self._lock:
            worker = self._workers.get(agent_id)
        if worker is None:
            raise PeerError('未找到该远程电脑', status=404, code='not_found')
        return self._call_coro(
            worker.request_http(method, path_with_query, headers=headers, body=body, timeout=timeout),
            timeout=timeout + 2.0,
        )

    def stream_sse(self, agent_id, path_with_query, write_chunk, *, max_seconds=1800.0):
        """Bridge a peer's encrypted ``/api/events`` SSE stream to a blocking HTTP handler callback."""
        with self._lock:
            worker = self._workers.get(agent_id)
        if worker is None:
            raise PeerError('未找到该远程电脑', status=404, code='not_found')
        loop = self._ensure_loop()
        if loop is None:
            raise PeerError('多设备连接服务未就绪', status=503, code='hub_unavailable')

        stream_id, queue = self._call_coro(worker.open_sse(path_with_query), timeout=12.0)
        deadline = time.monotonic() + max_seconds
        sent_head = False
        try:
            while time.monotonic() < deadline:
                wait = min(15.0, max(0.2, deadline - time.monotonic()))
                fut = asyncio.run_coroutine_threadsafe(asyncio.wait_for(queue.get(), timeout=wait), loop)
                try:
                    kind, payload = fut.result(timeout=wait + 1.0)
                except concurrent.futures.TimeoutError:
                    fut.cancel()
                    if sent_head:
                        write_chunk(b': ping\n\nevent: ping\ndata: {}\n\n')
                    continue
                except asyncio.TimeoutError:
                    if sent_head:
                        write_chunk(b': ping\n\nevent: ping\ndata: {}\n\n')
                    continue

                if kind == 'head':
                    status, _hdrs = payload
                    if status != 200:
                        return
                    sent_head = True
                elif kind == 'data':
                    if not sent_head:
                        sent_head = True
                    write_chunk(payload)
                elif kind in ('end', 'error'):
                    return
        finally:
            try:
                asyncio.run_coroutine_threadsafe(worker.cancel_stream(stream_id), loop)
            except Exception:
                pass

    def stop(self):
        with self._lock:
            self._stopped = True
            workers = list(self._workers.values())
            loop = self._loop
            thread = self._thread
        if loop is not None:
            for w in workers:
                try:
                    loop.call_soon_threadsafe(w.stop)
                except Exception:
                    pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
