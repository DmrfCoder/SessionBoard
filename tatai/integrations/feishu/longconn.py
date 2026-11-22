"""Long connection (WebSocket) client for events and card callbacks.

Protocol, as implemented by the official SDKs (oapi-sdk-python ``lark_oapi/ws/client.py``,
oapi-sdk-go ``ws/client_*.go``) and described in "使用长连接接收回调":

1. ``POST {open}/callback/ws/endpoint`` with ``{"AppID", "AppSecret"}`` returns ``data.URL`` (a
   ``wss://`` address whose query carries ``device_id`` and ``service_id``) and ``ClientConfig``
   (``PingInterval``, ``ReconnectCount``, ``ReconnectInterval``, ``ReconnectNonce``, seconds).
2. Every message is a binary protobuf :class:`~.frame.Frame`. ``method`` 0 is control (``type``
   header ``ping`` / ``pong``; a pong may carry a new ClientConfig as JSON), 1 is data.
3. The client pings right away and then every ``PingInterval``. Silence for two intervals plus a
   grace period means the connection is dead (Go SDK read deadline).
4. A data frame with ``sum`` > 1 is one fragment (``seq``) of ``message_id``; fragments are joined
   in order and dropped after five seconds if incomplete.
5. Data ``type`` ``event`` carries an event or callback as JSON (schema 2.0; card clicks have
   ``header.event_type == "card.action.trigger"``). The answer goes back on the same connection as
   the received frame with a ``biz_rt`` header added and the payload replaced by
   ``{"code": 200, "data": base64(JSON of the callback response)}`` (500 when the handler failed).
   It must arrive within three seconds; events not answered in time are pushed again.
6. Reconnect: the first attempt waits a random time up to ``ReconnectNonce``, later attempts wait
   ``ReconnectInterval`` (here: exponential from a few seconds, never longer than that), at most
   ``ReconnectCount`` times (-1: forever). Handshake rejections 403 and "too many connections"
   (514 / 1000040350) are fatal, as are endpoint errors other than "busy".

Only enterprise self-built apps can use the long connection; at most 50 connections per app, and
each event goes to one random connection of the app.
"""

import base64
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import inspect
import json
import logging
import random
import threading
import time
from urllib.parse import parse_qs, urlsplit

from .errors import FeishuConnectionError, FeishuError, FeishuTransportError, FeishuUnavailable, FrameError, scrub
from .frame import (FRAME_CONTROL, FRAME_DATA, Frame, H_BIZ_RT, H_MESSAGE_ID, H_SEQ, H_SUM, H_TYPE, MAX_FRAME,
                    decode_frame, ping_frame)
from .transport import UrllibTransport

log = logging.getLogger('tatai.integrations.feishu')

ENDPOINT_PATH = '/callback/ws/endpoint'
CARD_ACTION_EVENT = 'card.action.trigger'

# Endpoint and handshake codes (official SDK ws/const).
OK, SYSTEM_BUSY, FORBIDDEN, AUTH_FAILED = 0, 1, 403, 514
INTERNAL_ERROR, EXCEED_CONN_LIMIT = 1000040343, 1000040350

DEFAULT_CLIENT_CONFIG = {'PingInterval': 120, 'ReconnectCount': -1, 'ReconnectInterval': 120,
                         'ReconnectNonce': 30}
FRAGMENT_TTL = 5.0
MAX_FRAGMENTS = 256
MAX_MESSAGE = 8 * 1024 * 1024
SEEN_EVENTS = 2048
CALLBACK_DEADLINE = 3.0     # platform limit for answering
HANDLER_DEADLINE = 2.5      # what we give the handler, leaving room for the round trip
LATE_REPLY = {'toast': {'type': 'info', 'content': '已收到，正在处理'}}

STATES = ('idle', 'connecting', 'connected', 'reconnecting', 'stopped', 'failed')


class ConnectionLost(Exception):
    """The socket closed or went silent."""


class HandshakeRejected(Exception):
    """The WebSocket upgrade was refused; ``headers`` are the response headers (lower-case)."""

    def __init__(self, status, headers):
        super().__init__('handshake rejected: HTTP %s' % status)
        self.status = status
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}


def websockets_available():
    try:
        import websockets.sync.client  # noqa: F401
    except ImportError:
        return False
    return True


class _WebsocketsConnection:
    def __init__(self, socket, closed_error):
        self._socket = socket
        self._closed = closed_error

    def send(self, data):
        try:
            self._socket.send(data)
        except self._closed as error:
            raise ConnectionLost(type(error).__name__) from None

    def recv(self, timeout):
        try:
            return self._socket.recv(timeout=timeout)
        except TimeoutError:
            return None
        except self._closed as error:
            raise ConnectionLost(type(error).__name__) from None

    def close(self):
        try:
            self._socket.close()
        except Exception:
            pass


class WebsocketsConnector:
    """Default connector on the optional ``websockets`` package (sync client), imported lazily."""

    def __init__(self):
        try:
            from websockets.sync.client import connect
            from websockets import exceptions
        except ImportError:
            raise FeishuUnavailable() from None
        self._connect = connect
        self._exceptions = exceptions

    def connect(self, url, timeout):
        kwargs = {'open_timeout': timeout, 'ping_interval': None, 'close_timeout': 2, 'max_size': MAX_FRAME}
        if 'proxy' in inspect.signature(self._connect).parameters:
            kwargs['proxy'] = None  # as the official SDK: connect directly, no proxy discovery
        try:
            socket = self._connect(url, **kwargs)
        except self._exceptions.InvalidStatus as error:
            response = error.response
            raise HandshakeRejected(response.status_code, dict(response.headers.raw_items())) from None
        except (self._exceptions.InvalidHandshake, OSError, TimeoutError) as error:
            raise FeishuTransportError('长连接建立失败：%s' % type(error).__name__) from None
        return _WebsocketsConnection(socket, self._exceptions.ConnectionClosed)


class LongConnectionClient:
    """Receives events and card callbacks; answers callbacks with the handler's result in time.

    ``on_card_action(event)`` gets the decoded callback JSON and returns the callback response
    (``{"toast": ..., "card": {"type": "raw", "data": ...}}``) or None. ``on_event(event_type,
    event)`` gets every other event. Both run on worker threads. ``start()`` runs the connection
    on a daemon thread; ``run()`` blocks. Credentials are only sent to the endpoint request.
    """

    def __init__(self, config, on_card_action=None, on_event=None, connector=None, transport=None,
                 clock=time.monotonic, rng=random.random, on_state=None, handler_deadline=HANDLER_DEADLINE,
                 reconnect_base=5.0, pong_grace=5.0, poll=0.5, timeout=10.0, late_reply=None):
        config.validate(need_recipient=False)
        self.config = config
        self.on_card_action = on_card_action
        self.on_event = on_event
        self._connector = connector
        self._transport = transport or UrllibTransport()
        self._clock = clock
        self._rng = rng
        self._on_state = on_state
        self.handler_deadline = min(handler_deadline, CALLBACK_DEADLINE)
        self.reconnect_base = reconnect_base
        self.pong_grace = pong_grace
        self.poll = poll
        self.timeout = timeout
        self.late_reply = LATE_REPLY if late_reply is None else late_reply
        self.client_config = dict(DEFAULT_CLIENT_CONFIG)
        self.state = 'idle'
        self.last_error = ''
        self.conn_id = ''
        self.connected_at = None
        self.connections = 0
        self._service_id = 0
        self._stop = threading.Event()
        self._thread = None
        self._conn = None
        self._send_lock = threading.Lock()
        self._fragments = {}
        self._seen = OrderedDict()
        self._seen_lock = threading.Lock()
        self._workers = None
        self._handlers = None

    def __repr__(self):
        return 'LongConnectionClient(app_id=%r, state=%r)' % (self.config.app_id, self.state)

    # -- lifecycle -----------------------------------------------------------------------------

    def start(self):
        """Connect in the background. Raises FeishuUnavailable when websockets is missing."""
        if self._connector is None:
            self._connector = WebsocketsConnector()
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name='feishu-longconn', daemon=True)
        self._thread.start()

    def stop(self, timeout=5.0):
        self._stop.set()
        conn = self._conn
        if conn is not None:
            conn.close()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def status(self):
        return {'state': self.state, 'last_error': self.last_error, 'conn_id': self.conn_id,
                'connected_at': self.connected_at, 'connections': self.connections,
                'ping_interval': self.client_config['PingInterval']}

    def _set_state(self, state, error=None):
        self.state = state
        if error is not None:
            self.last_error = scrub(error, 200)
        if self._on_state:
            try:
                self._on_state(state, self.last_error)
            except Exception:
                log.exception('feishu on_state callback failed')

    def run(self):
        if self._connector is None:
            self._connector = WebsocketsConnector()
        self._workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix='feishu-dispatch')
        self._handlers = ThreadPoolExecutor(max_workers=4, thread_name_prefix='feishu-handler')
        failures = 0
        try:
            while not self._stop.is_set():
                self._set_state('connecting' if failures == 0 and not self.connections else 'reconnecting')
                try:
                    conn = self._open()
                except FeishuConnectionError as error:
                    if error.fatal:
                        self._set_state('failed', error)
                        return
                    self.last_error = scrub(error, 200)
                except (FeishuError, ConnectionLost, OSError) as error:
                    self.last_error = scrub(error, 200)
                else:
                    failures = 0
                    try:
                        self._session(conn)
                    except (ConnectionLost, FeishuError, OSError) as error:
                        if not self._stop.is_set():
                            self.last_error = scrub(error, 200)
                            log.info('feishu long connection lost: %s', self.last_error)
                    finally:
                        self._conn = None
                        conn.close()
                if self._stop.is_set():
                    break
                failures += 1
                limit = self.client_config.get('ReconnectCount', -1)
                if isinstance(limit, int) and limit >= 0 and failures > limit:
                    self._set_state('failed', '重连 %d 次仍失败，已停止' % limit)
                    return
                self._set_state('reconnecting')
                self._stop.wait(self._reconnect_delay(failures))
        finally:
            if self.state != 'failed':
                self._set_state('stopped')
            self._workers.shutdown(wait=False)
            self._handlers.shutdown(wait=False)

    def _reconnect_delay(self, failures):
        cfg = self.client_config
        if failures == 1:
            return self._rng() * max(_number(cfg.get('ReconnectNonce'), 30), 0)
        ceiling = max(_number(cfg.get('ReconnectInterval'), 120), 0)
        delay = min(ceiling, self.reconnect_base * (2 ** (failures - 2)))
        return delay * (0.75 + self._rng() / 4)

    # -- connecting ----------------------------------------------------------------------------

    def fetch_endpoint(self):
        """Ask the platform for a connection URL. Returns (url, device_id, service_id)."""
        body = json.dumps({'AppID': self.config.app_id, 'AppSecret': self.config.app_secret.reveal()})
        try:
            response = self._transport.request('POST', self.config.open_url + ENDPOINT_PATH,
                                               {'Content-Type': 'application/json; charset=utf-8', 'locale': 'zh'},
                                               body.encode('utf-8'), self.timeout)
        except FeishuTransportError as error:
            raise FeishuConnectionError('获取长连接地址失败：%s' % error) from None
        try:
            data = json.loads(response.body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            data = None
        if response.status != 200 or not isinstance(data, dict):
            message = data.get('msg') if isinstance(data, dict) else ''
            raise FeishuConnectionError('获取长连接地址失败（HTTP %s）%s' % (response.status, scrub(message or '', 120)))
        code = data.get('code')
        if code != OK:
            fatal = code not in (SYSTEM_BUSY, INTERNAL_ERROR)
            hint = '；请检查 App ID / App Secret，并确认应用是企业自建应用且已发布' if fatal else ''
            raise FeishuConnectionError('获取长连接地址失败：%s%s' % (scrub(data.get('msg') or '', 120), hint),
                                        code=code if isinstance(code, int) else 0, fatal=fatal)
        endpoint = data.get('data') or {}
        url = endpoint.get('URL') if isinstance(endpoint, dict) else None
        parts = urlsplit(url or '')
        query = parse_qs(parts.query)
        if parts.scheme not in ('wss', 'ws') or not parts.hostname or 'device_id' not in query or 'service_id' not in query:
            raise FeishuConnectionError('长连接地址格式不对')
        try:
            service_id = int(query['service_id'][0])
        except ValueError:
            raise FeishuConnectionError('长连接地址里的 service_id 不是数字') from None
        self._configure(endpoint.get('ClientConfig'))
        return url, query['device_id'][0], service_id

    def _open(self):
        url, device_id, service_id = self.fetch_endpoint()
        try:
            conn = self._connector.connect(url, self.timeout)
        except HandshakeRejected as error:
            raise _handshake_error(error) from None
        self._conn = conn
        self._service_id = service_id
        self.conn_id = device_id
        self.connections += 1
        self.connected_at = time.time()
        self._fragments.clear()
        self._set_state('connected', '')
        log.info('feishu long connection established (conn_id=%s)', device_id)
        return conn

    def _configure(self, conf):
        if not isinstance(conf, dict):
            return
        for key in DEFAULT_CLIENT_CONFIG:
            value = conf.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                if key == 'PingInterval' and value <= 0:
                    continue
                self.client_config[key] = value

    # -- session -------------------------------------------------------------------------------

    def _deadline(self, now):
        return now + 2 * self.client_config['PingInterval'] + self.pong_grace

    def _session(self, conn):
        now = self._clock()
        self._send(conn, ping_frame(self._service_id).encode())
        next_ping = now + self.client_config['PingInterval']
        deadline = self._deadline(now)
        while not self._stop.is_set():
            wait = max(min(self.poll, next_ping - now, deadline - now), 0.01)
            message = conn.recv(wait)
            now = self._clock()
            if message is not None:
                deadline = self._deadline(now)
                self._receive(conn, message)
            if now >= deadline:
                raise ConnectionLost('no frames for %.0fs' % (2 * self.client_config['PingInterval'] + self.pong_grace))
            if now >= next_ping:
                self._send(conn, ping_frame(self._service_id).encode())
                next_ping = now + self.client_config['PingInterval']

    def _send(self, conn, data):
        with self._send_lock:
            conn.send(data)

    def _receive(self, conn, message):
        if not isinstance(message, (bytes, bytearray)):
            log.warning('feishu long connection: ignored a text message')
            return
        try:
            frame = decode_frame(message)
        except FrameError as error:
            log.warning('feishu long connection: bad frame: %s', error)
            return
        if frame.method == FRAME_CONTROL:
            if frame.header(H_TYPE) == 'pong' and frame.payload:
                try:
                    self._configure(json.loads(frame.payload.decode('utf-8')))
                except (UnicodeDecodeError, ValueError):
                    log.warning('feishu long connection: bad pong config')
            return
        if frame.method != FRAME_DATA:
            return
        payload = frame.payload or b''
        total = frame.int_header(H_SUM, 1)
        if total > 1:
            payload = self._combine(frame.header(H_MESSAGE_ID, ''), total, frame.int_header(H_SEQ, -1), payload)
            if payload is None:
                return
        if frame.header(H_TYPE) != 'event':
            return  # "card" (legacy callbacks) and unknown types: the official SDKs ignore them too
        self._workers.submit(self._dispatch, conn, frame, payload)

    def _combine(self, message_id, total, seq, part):
        now = self._clock()
        for key in [k for k, v in self._fragments.items() if now - v[0] > FRAGMENT_TTL]:
            del self._fragments[key]
        if not message_id or total > MAX_FRAGMENTS or not 0 <= seq < total:
            log.warning('feishu long connection: bad fragment header')
            return None
        entry = self._fragments.get(message_id)
        if entry is None or len(entry[1]) != total:
            entry = [now, [None] * total]
            self._fragments[message_id] = entry
        entry[1][seq] = part
        if sum(len(p) for p in entry[1] if p) > MAX_MESSAGE:
            del self._fragments[message_id]
            log.warning('feishu long connection: fragmented message too large')
            return None
        if any(p is None for p in entry[1]):
            return None
        del self._fragments[message_id]
        return b''.join(entry[1])

    # -- dispatch ------------------------------------------------------------------------------

    def _dispatch(self, conn, frame, payload):
        started = self._clock()
        try:
            event = json.loads(payload.decode('utf-8'))
            if not isinstance(event, dict):
                raise ValueError('not an object')
        except (UnicodeDecodeError, ValueError):
            log.warning('feishu long connection: undecodable event payload')
            self._respond(conn, frame, started, 200, None)
            return
        header = event.get('header') if isinstance(event.get('header'), dict) else {}
        event_id = header.get('event_id') if isinstance(header.get('event_id'), str) else ''
        event_type = header.get('event_type') or event.get('type') or ''
        app_id = header.get('app_id')
        if app_id and app_id != self.config.app_id:
            log.warning('feishu long connection: event for another app ignored')
            self._respond(conn, frame, started, 200, None)
            return
        if event_id:
            with self._seen_lock:
                previous = self._seen.get(event_id)
                if previous is None:
                    self._seen[event_id] = 'pending'
                    while len(self._seen) > SEEN_EVENTS:
                        self._seen.popitem(last=False)
            if previous is not None:
                # A redelivery: answer like the first time, never run the handler twice.
                code, result = previous if previous != 'pending' else (200, None)
                self._respond(conn, frame, started, code, result)
                return
        code, result = self._run_handler(event_type, event, started)
        if event_id:
            with self._seen_lock:
                if code == 200:
                    self._seen[event_id] = (code, result)
                else:  # a failed handler may run again when the platform pushes the event again
                    self._seen.pop(event_id, None)
        self._respond(conn, frame, started, code, result)

    def _run_handler(self, event_type, event, started):
        if event_type == CARD_ACTION_EVENT:
            handler, args = self.on_card_action, (event,)
        else:
            handler, args = self.on_event, (event_type, event)
        if handler is None:
            return 200, None
        future = self._handlers.submit(handler, *args)
        remaining = self.handler_deadline - (self._clock() - started)
        try:
            result = future.result(timeout=max(remaining, 0.05))
        except FutureTimeout:
            log.warning('feishu %s handler exceeded %.1fs; answered with the late reply', event_type,
                        self.handler_deadline)
            return 200, (self.late_reply if event_type == CARD_ACTION_EVENT else None)
        except Exception as error:
            log.warning('feishu %s handler failed: %s', event_type, scrub(error, 200))
            return 500, None
        if result is not None and not isinstance(result, dict):
            log.warning('feishu %s handler returned %s, ignored', event_type, type(result).__name__)
            result = None
        return 200, result

    def _respond(self, conn, frame, started, code, result):
        body = {'code': code}
        if result is not None:
            data = json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            body['data'] = base64.b64encode(data).decode('ascii')
        elapsed = int((self._clock() - started) * 1000)
        reply = Frame(seq_id=frame.seq_id, log_id=frame.log_id, service=frame.service, method=frame.method,
                      headers=list(frame.headers) + [(H_BIZ_RT, str(max(elapsed, 0)))],
                      payload_encoding=frame.payload_encoding, payload_type=frame.payload_type,
                      payload=json.dumps(body).encode('utf-8'), log_id_new=frame.log_id_new)
        try:
            self._send(conn, reply.encode())
        except (ConnectionLost, OSError, FrameError) as error:
            log.warning('feishu long connection: could not answer: %s', scrub(error, 120))


def _handshake_error(error):
    headers = error.headers
    try:
        code = int(headers.get('handshake-status') or error.status or 0)
    except ValueError:
        code = error.status or 0
    message = scrub(headers.get('handshake-msg') or '', 120)
    try:
        auth_code = int(headers.get('handshake-autherrcode') or 0)
    except ValueError:
        auth_code = 0
    if code == AUTH_FAILED and auth_code == EXCEED_CONN_LIMIT:
        return FeishuConnectionError('长连接数已达上限（每个应用最多 50 个）：%s' % message, code, fatal=True)
    if code == FORBIDDEN:
        return FeishuConnectionError('长连接被拒绝：%s' % message, code, fatal=True)
    return FeishuConnectionError('长连接握手失败（%s）：%s' % (code, message), code)


def _number(value, default):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else default
