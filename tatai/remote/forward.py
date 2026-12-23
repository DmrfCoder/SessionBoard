"""Forwarding remote requests to the local service over HTTP (specification 11).

Threading: the ``on_*`` methods and everything they touch on the AgentConnector run on the connector thread (the
relay link's event loop). A request uses a dedicated thread for a blocking HTTP exchange with the local service using ``http.client``, or a shared pool worker for finite in-process requests. Workers
hand small closures to ``post()``, which runs them on the connector thread in order: RESPONSE before DATA,
DATA in order, END_STREAM last.

Flow control on the streaming transport:

- request body (upload): DATA chunks from the device go into the exchange's queue; the worker writes each to the
  local socket and only then posts ``ack()``, which returns window credit to the device. At most one stream window
  (256 KiB) is ever queued per request.
- response body: the worker reads at most one record-sized chunk (16378 bytes) at a time and then waits until the
  connector's queue for that stream is below ``LOW_WATER`` (64 KiB, 8.3) before reading more.

Event streams (``text/event-stream``) are forwarded chunk by chunk with no size limit; a device CANCEL closes the
local connection at once (the socket is shut down from the connector thread, which unblocks the worker).

Timeouts and error mapping (11.7): local service unreachable -> 502; no response head within
``header_timeout`` (30 s) after the request was sent -> 504; once the response head is out, a body that stalls for
``body_idle_timeout`` (60 s), an event stream silent for ``stream_idle_timeout`` (60 s), or a local error mid-body
-> CANCEL(timeout / internal_error). A non-event-stream body over 32 MiB -> CANCEL(message_too_large).

Logs omit paths, queries and content. Request summaries use method, status, byte counts, elapsed time,
response encoding, completion state and a device tag.
"""

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import logging
import queue
import re
import socket
import threading
import time

from . import routes as routes_module
from .constants import (
    ErrorCode, EVENT_STREAM_TYPE, MAX_DATA_CHUNK, MAX_HEADER_VALUE, MAX_RESPONSE_BODY, METHODS, METHOD_NAMES,
    request_headers_for, response_headers_for,
)
from .session import BufferFull, PRIORITY_HIGH, PRIORITY_LOW, PRIORITY_NORMAL
from .wire import b64url_encode

LOG = logging.getLogger('tatai.remote.forward')

LOW_WATER = 64 * 1024
_MAX_INPROCESS_REQUEST = 2 * 1024 * 1024
_PENDING_PER_WORKER = 8
_SLOW_REQUEST_MS = 1000
_LARGE_RESPONSE_BYTES = 256 * 1024
_ENCODING_TOKEN = r'(?:gzip|identity)(?: *; *q=(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?))?'
_ACCEPT_ENCODING = re.compile(rf'{_ENCODING_TOKEN}(?: *, *{_ENCODING_TOKEN})*', re.IGNORECASE | re.ASCII)
WRITE_METHODS = ('POST', 'PUT')

_ERROR_TEXT = {
    400: '请求参数不允许远程使用', 403: '该操作不允许远程使用', 413: '请求体过大', 415: '请求体类型不支持',
    502: '本机服务不可用', 503: '远程请求繁忙', 504: '本机服务响应超时',
}


class ForwardTimeouts:
    __slots__ = ('connect', 'header', 'slow_header', 'body_idle', 'stream_idle', 'upload_idle')

    def __init__(self, connect=5.0, header=30.0, body_idle=60.0, stream_idle=60.0, upload_idle=60.0, slow_header=None):
        self.connect = connect            # opening the TCP connection to the local service
        self.header = header              # 11.7: waiting for the response head
        if slow_header is None:
            self.slow_header = max(float(header), 60.0) if float(header) >= 30.0 else float(header)
        else:
            self.slow_header = float(slow_header)
        self.body_idle = body_idle        # a response body that stops arriving
        self.stream_idle = stream_idle    # 11.7: an event stream with no data
        self.upload_idle = upload_idle    # the device stops sending a declared request body

    def header_for(self, method, target):
        path = str(target or '').split('?', 1)[0]
        if method == 'POST' and routes_module.PANEL_RPC_RE.fullmatch(path):
            return max(self.header, self.slow_header, 120.0) if self.header >= 30.0 else self.slow_header
        if method == 'POST' and path == '/api/threads':
            return self.slow_header
        return self.header

    def __repr__(self):
        return 'ForwardTimeouts(%s)' % ', '.join('%s=%r' % (n, getattr(self, n)) for n in self.__slots__)


_ROUTE_KINDS = {
    '/api/sessions': 'sessions', '/api/sessions/search': 'session_search', '/api/events': 'events',
    '/api/summary': 'summary', '/api/folders': 'folders', '/api/projects': 'projects',
    '/api/share/session': 'share_session', '/api/threads': 'threads', '/api/ui-preferences': 'ui_preferences',
}
_SESSION_ROUTE_KINDS = {
    'messages': 'session_messages', 'followup': 'session_followup', 'questions': 'session_questions',
    'team': 'session_team', 'confirmation': 'session_confirmation', 'images': 'session_image',
    'uploads': 'session_upload', 'file-raw': 'session_file_raw', 'file': 'session_file',
}
_HIGH_PRIORITY_PATHS = frozenset({
    '/api/events', '/api/summary', '/api/sessions', '/api/sessions/search', '/api/share/session',
})
_HIGH_PRIORITY_SESSION_LEAVES = frozenset({'messages', 'followup', 'questions', 'confirmation', 'team'})
_LOW_PRIORITY_SESSION_LEAVES = frozenset({'images', 'uploads', 'file-raw', 'file'})


def _route_kind(target):
    path = target.partition('?')[0]
    if path in _ROUTE_KINDS:
        return _ROUTE_KINDS[path]
    parts = path.split('/')
    if parts[:3] == ['', 'api', 'sessions'] and len(parts) >= 4 and parts[3]:
        if len(parts) == 4:
            return 'session_detail'
        if len(parts) >= 5:
            return _SESSION_ROUTE_KINDS.get(parts[4], 'other')
    return 'other'


def _stream_priority(method, target):
    """Prioritize interactive/control/list traffic over bulk image and raw-file transfers."""
    if method in WRITE_METHODS:
        return PRIORITY_HIGH
    path = str(target or '').partition('?')[0]
    if path in _HIGH_PRIORITY_PATHS or path == '/api/approvals' or path.startswith('/api/approvals/'):
        return PRIORITY_HIGH
    parts = path.split('/')
    if parts[:3] == ['', 'api', 'sessions'] and len(parts) >= 5 and parts[3]:
        leaf = parts[4]
        if leaf in _LOW_PRIORITY_SESSION_LEAVES:
            return PRIORITY_LOW
        if leaf in _HIGH_PRIORITY_SESSION_LEAVES:
            return PRIORITY_HIGH
        if leaf == 'worktree' and len(parts) >= 6 and parts[5] == 'status':
            return PRIORITY_HIGH
    return PRIORITY_NORMAL


def device_tag(device_id, share_scope=None):
    if share_scope is not None:
        return 'share:' + share_scope.share_id_str[:8]
    if device_id is None:
        return '-'
    return b64url_encode(device_id)[:8]


def error_body(status):
    return json.dumps({'error': _ERROR_TEXT.get(status, '请求失败')}, ensure_ascii=False).encode('utf-8')


def response_headers(message, event_stream, version=1):
    """Only the protocol's response headers, with values the record layer accepts (printable ASCII, <= 512)."""
    out = []
    for name in response_headers_for(version):
        value = message.get(name)
        if value is None or (event_stream and name in ('content-length', 'content-encoding')):
            continue
        value = ' '.join(str(value).split())
        if name == 'content-encoding':
            if value.lower() != 'gzip':
                continue
            value = 'gzip'
        if value and len(value) <= MAX_HEADER_VALUE and all(0x20 <= ord(ch) <= 0x7E for ch in value):
            out.append((name, value))
    return out


class _Exchange:
    __slots__ = ('key', 'conn_id', 'stream_id', 'device_id', 'share_scope', 'method', 'target', 'headers', 'body_length',
                 'body', 'queued', 'max_queued', 'writable', 'aborted', 'sock', 'lock', 'status', 'bytes_in',
                 'bytes_out', 'event_stream', 'started', 'version', 'content_encoding', 'response_ended', 'abort_reason',
                 'header_deadline', 'body_posted')

    def __init__(self, event):
        self.key = (event.conn_id, event.stream_id)
        self.conn_id = event.conn_id
        self.stream_id = event.stream_id
        self.device_id = event.device_id
        self.share_scope = getattr(event, 'share_scope', None)
        self.method = method_name(event.method)
        self.target = event.path
        self.headers = list(event.headers)
        self.body_length = event.body_length
        self.version = getattr(event, 'version', 1)
        self.body = queue.Queue()
        self.queued = 0            # body bytes received from the device, not yet acknowledged (connector thread)
        self.max_queued = 0
        self.writable = threading.Event()
        self.writable.set()
        self.aborted = threading.Event()
        self.abort_reason = 'none'
        self.sock = None
        self.lock = threading.Lock()
        self.status = None
        self.bytes_in = 0
        self.bytes_out = 0
        # A cancellation may arrive before the local service sends a Content-Type.
        self.event_stream = self.method == 'GET' and self.target.partition('?')[0] == '/api/events'
        self.content_encoding = 'identity'
        self.response_ended = False  # END_STREAM accepted by the connector, on the connector thread
        self.started = time.monotonic()
        self.header_deadline = None
        self.body_posted = False

    def mark_abort(self, reason):
        with self.lock:
            if self.abort_reason == 'none':
                self.abort_reason = reason

    def abort(self, reason):
        """Connector thread: stop the worker and record the first known cause."""
        self.mark_abort(reason)
        self.aborted.set()
        self.writable.set()
        self.body.put(None)
        with self.lock:
            sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def __repr__(self):
        return 'Exchange(conn=%d, stream=%d)' % (self.conn_id, self.stream_id)


def method_name(method):
    return METHOD_NAMES.get(method, '') if isinstance(method, int) else str(method)


class LocalForwarder:
    """Turns RemoteRequest / RemoteRequestData / RemoteStreamCancelled events into HTTP exchanges.

    ``connector`` is a callable returning the current AgentConnector (it changes when the identity is reset).
    ``post(fn)`` runs ``fn`` on the connector thread and flushes the connector afterwards; it is thread-safe.
    ``capabilities()`` returns the current {switch name: bool} (read on the connector thread).
    """

    def __init__(self, connector, post, capabilities, local_host, local_port, token, legacy_headers=True,
                 timeouts=None, routes=routes_module.ROUTES, on_activity=None, on_share_activity=None,
                 local_server=None, worker_pool_size=12):
        if not token:
            raise ValueError('connector token required')
        self._connector = connector
        self._post = post
        self._capabilities = capabilities
        self.local_host = local_host
        self.local_port = int(local_port)
        self._token = token
        self.legacy_headers = legacy_headers
        self.timeouts = timeouts or ForwardTimeouts()
        self._routes = routes
        self._on_activity = on_activity
        self._on_share_activity = on_share_activity
        self._exchanges = {}
        self._local_server = local_server
        self._pool_workers = worker_pool_size if local_server is not None else 0
        self._executor = None
        self._pool_slots = None
        if local_server is not None:
            self._executor = ThreadPoolExecutor(max_workers=worker_pool_size, thread_name_prefix='tatai-relay-pool')
            self._pool_slots = threading.BoundedSemaphore(worker_pool_size * _PENDING_PER_WORKER)
        self._closed = False
        self._metrics_lock = threading.Lock()
        self._metrics = {'in_process': 0, 'loopback': 0, 'routes': {}}
        self.completed = 0
        self.refused = 0
        self.max_queued = 0        # largest request-body backlog seen on any exchange (tests: proves streaming)

    def __repr__(self):
        return 'LocalForwarder(%s:%d)' % (self.local_host, self.local_port)

    @property
    def active(self):
        return len(self._exchanges)

    def route_metrics(self):
        with self._metrics_lock:
            return {
                'in_process': self._metrics['in_process'],
                'loopback': self._metrics['loopback'],
                'pool_workers': self._pool_workers,
                'routes': {route: dict(counters) for route, counters in self._metrics['routes'].items()},
            }

    def _can_dispatch_inprocess(self, exchange):
        path = exchange.target.partition('?')[0]
        return (self._local_server is not None
                and not path.endswith(('/api/events', '/uploads', '/file-raw'))
                and _route_kind(path) not in {'session_upload', 'session_file_raw'}
                and exchange.body_length <= _MAX_INPROCESS_REQUEST)

    # ----- connector thread -----------------------------------------------------------------------------------

    def on_request(self, event):
        if self._closed:
            return
        method = method_name(event.method)
        share_scope = getattr(event, 'share_scope', None)
        if share_scope is not None:
            if self._on_share_activity is not None:
                self._on_share_activity(share_scope.share_id)
            decision = routes_module.check_share_request(
                method, event.path, event.headers, event.body_length, share_scope
            )
        else:
            if self._on_activity is not None and event.device_id is not None:
                self._on_activity(event.device_id)
            decision = routes_module.check_request(method, event.path, event.headers, event.body_length,
                                                   self._capabilities(), self._routes)
        if not decision.allowed:
            self.refused += 1
            LOG.info('remote request refused: method=%s status=%d reason=%s device=%s route=%s conn=%d stream=%d',
                     method if method in METHODS else '-', decision.status, decision.reason,
                     device_tag(event.device_id, share_scope), _route_kind(event.path), event.conn_id, event.stream_id)
            self._reply_error(event.conn_id, event.stream_id, decision.status)
            return
        exchange = _Exchange(event)
        self._exchanges[exchange.key] = exchange
        set_priority = getattr(self._connector(), 'set_stream_priority', None)
        if callable(set_priority):
            set_priority(event.conn_id, event.stream_id, _stream_priority(method, event.path))
        if self._can_dispatch_inprocess(exchange):
            if not self._pool_slots.acquire(blocking=False):
                exchange.status = 503
                exchange.mark_abort('pool_full')
                exchange.response_ended = self._reply_error(exchange.conn_id, exchange.stream_id, 503)
                self._posted_finish(exchange)
                return
            if not exchange.body_length:
                exchange.header_deadline = exchange.started + self.timeouts.header_for(method, exchange.target)
            with self._metrics_lock:
                self._metrics['in_process'] += 1
            self._executor.submit(self._work_inprocess, exchange)
        else:
            with self._metrics_lock:
                self._metrics['loopback'] += 1
            thread = threading.Thread(target=self._work, args=(exchange,), name='tatai-relay-forward', daemon=True)
            thread.start()

    def on_data(self, event):
        exchange = self._exchanges.get((event.conn_id, event.stream_id))
        size = len(event.data)
        if exchange is None or exchange.aborted.is_set():
            # The exchange already ended (early local response): consume and return the credit at once.
            if size:
                self._ack(event.conn_id, event.stream_id, size)
            return
        exchange.queued += size
        exchange.max_queued = max(exchange.max_queued, exchange.queued)
        self.max_queued = max(self.max_queued, exchange.queued)
        exchange.body.put(bytes(event.data))

    def on_cancel(self, conn_id, stream_id):
        exchange = self._exchanges.pop((conn_id, stream_id), None)
        if exchange is not None:
            exchange.abort('client_cancel')

    def on_connection_ended(self, conn_id):
        for key in [key for key in self._exchanges if key[0] == conn_id]:
            self._exchanges.pop(key).abort('conn_ended')

    def abort_all(self):
        for exchange in list(self._exchanges.values()):
            exchange.abort('shutdown')
        self._exchanges = {}

    def shutdown(self):
        """Stop admission and abort exchanges. Identity resets only use abort_all()."""
        if self._closed:
            return
        self._closed = True
        self.abort_all()
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def update_backpressure(self):
        connector = self._connector()
        now = time.monotonic()
        for exchange in self._exchanges.values():
            if (exchange.header_deadline is not None and now >= exchange.header_deadline
                    and not exchange.aborted.is_set()):
                exchange.header_deadline = None
                exchange.status = 504
                exchange.response_ended = self._reply_error(exchange.conn_id, exchange.stream_id, 504)
                exchange.abort('header_timeout')
            if (not exchange.body_posted and not exchange.writable.is_set()
                    and connector.pending_bytes(exchange.conn_id, exchange.stream_id) < LOW_WATER):
                exchange.writable.set()

    def _ack(self, conn_id, stream_id, size):
        try:
            self._connector().ack(conn_id, stream_id, size)
        except ValueError:
            pass

    def _reply_error(self, conn_id, stream_id, status):
        connector = self._connector()
        try:
            if connector.respond(conn_id, stream_id, status, [('content-type', 'application/json; charset=utf-8')]):
                return connector.send_body(conn_id, stream_id, error_body(status), end_stream=True) is not False
        except (ValueError, BufferFull):
            pass
        return False

    def _live(self, exchange):
        return not exchange.aborted.is_set() and self._exchanges.get(exchange.key) is exchange

    # ----- worker -> connector thread (via post) --------------------------------------------------------------

    def _posted_ack(self, exchange, size):
        def run():
            if self._live(exchange):
                exchange.queued -= size
                self._ack(exchange.conn_id, exchange.stream_id, size)
        self._post(run)

    def _posted_respond(self, exchange, status, headers, end_stream):
        def run():
            if not self._live(exchange):
                return
            exchange.header_deadline = None
            exchange.status = status
            try:
                sent = self._connector().respond(exchange.conn_id, exchange.stream_id, status, headers, end_stream)
                if sent is False:
                    exchange.abort('conn_ended')
                elif end_stream:
                    exchange.response_ended = True
            except ValueError:
                exchange.abort('local_error')
        self._post(run)

    def _posted_error(self, exchange, status):
        def run():
            if self._live(exchange):
                exchange.header_deadline = None
                exchange.status = status
                exchange.response_ended = self._reply_error(exchange.conn_id, exchange.stream_id, status)
        self._post(run)

    def _posted_body(self, exchange, data, end_stream):
        exchange.body_posted = True
        exchange.writable.clear()

        def run():
            exchange.body_posted = False
            if not self._live(exchange):
                return
            connector = self._connector()
            try:
                sent = connector.send_body(exchange.conn_id, exchange.stream_id, data, end_stream)
                if sent is False:
                    exchange.abort('conn_ended')
                    return
                if end_stream:
                    exchange.response_ended = True
            except (ValueError, BufferFull):
                connector.cancel_stream(exchange.conn_id, exchange.stream_id, ErrorCode.INTERNAL_ERROR)
                exchange.abort('local_error')
                return
            if connector.pending_bytes(exchange.conn_id, exchange.stream_id) < LOW_WATER:
                exchange.writable.set()
        self._post(run)

    def _posted_cancel(self, exchange, code, reason):
        exchange.mark_abort(reason)
        def run():
            if self._live(exchange):
                exchange.header_deadline = None
                self._connector().cancel_stream(exchange.conn_id, exchange.stream_id, code)
        self._post(run)

    def _posted_finish(self, exchange):
        def run():
            if self._exchanges.get(exchange.key) is exchange:
                del self._exchanges[exchange.key]
                if exchange.queued and not exchange.aborted.is_set():
                    # Body bytes the local service never read (it answered early): give the credit back.
                    self._ack(exchange.conn_id, exchange.stream_id, exchange.queued)
                exchange.queued = 0
            exchange.aborted.set()
            self.completed += 1
            elapsed_ms = int((time.monotonic() - exchange.started) * 1000)
            status = exchange.status if exchange.status is not None else '-'
            device = device_tag(exchange.device_id, exchange.share_scope)
            aborted = not exchange.response_ended
            route = _route_kind(exchange.target)
            with self._metrics_lock:
                counters = self._metrics['routes'].setdefault(
                    route, {'count': 0, 'total_ms': 0, 'max_ms': 0, 'errors': 0},
                )
                counters['count'] += 1
                counters['total_ms'] += elapsed_ms
                counters['max_ms'] = max(counters['max_ms'], elapsed_ms)
                counters['errors'] += int(aborted or (exchange.status or 0) >= 400)
            context = (route, exchange.conn_id, exchange.stream_id, exchange.abort_reason)
            LOG.info('remote request: method=%s status=%s in=%d out=%d ms=%d device=%s '
                     'route=%s conn=%d stream=%d abort_reason=%s',
                     exchange.method, status, exchange.bytes_in, exchange.bytes_out, elapsed_ms, device, *context)
            if not exchange.event_stream and (elapsed_ms >= _SLOW_REQUEST_MS
                    or exchange.bytes_out >= _LARGE_RESPONSE_BYTES or (exchange.status or 0) >= 500 or aborted):
                LOG.warning('remote request slow/large/aborted: method=%s status=%s in=%d out=%d ms=%d '
                            'encoding=%s aborted=%s device=%s route=%s conn=%d stream=%d abort_reason=%s',
                            exchange.method, status, exchange.bytes_in, exchange.bytes_out, elapsed_ms,
                            exchange.content_encoding, str(aborted).lower(), device, *context)
        self._post(run)

    # ----- worker thread --------------------------------------------------------------------------------------

    def _request_headers(self, exchange):
        authority = '%s:%d' % (self.local_host, self.local_port)
        headers = [('Host', authority)]
        seen = set()
        allowed = request_headers_for(exchange.version)
        for name, value in exchange.headers:
            lname = name.lower() if isinstance(name, str) else ''
            if lname in allowed:
                if lname in seen:
                    raise ValueError('duplicate request header')
                if not isinstance(value, str) or len(value) > MAX_HEADER_VALUE or any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in value):
                    raise ValueError('invalid request header')
                seen.add(lname)
                if lname == 'accept-encoding' and not _ACCEPT_ENCODING.fullmatch(value.strip()):
                    continue
                headers.append((lname, value))
        if exchange.body_length:
            headers.append(('Content-Length', str(exchange.body_length)))
        if self.legacy_headers and exchange.method in WRITE_METHODS:
            # 11.1 transition (until D8): the current service checks Origin on writes. No User-Agent is ever
            # sent: the current service treats a request without one as remote, which is the safe direction.
            headers.append(('Origin', 'http://' + authority))
        if exchange.share_scope is not None:
            guest_b64 = b64url_encode(exchange.share_scope.guest_name.encode('utf-8'))
            headers += [('X-Tatai-Principal', 'share-guest'),
                        ('X-Tatai-Share-Id', exchange.share_scope.share_id_str),
                        ('X-Tatai-Guest-Name', guest_b64),
                        ('X-Tatai-Connector-Token', self._token)]
        else:
            headers += [('X-Tatai-Principal', 'remote-device'),
                        ('X-Tatai-Device-Id', b64url_encode(exchange.device_id)),
                        ('X-Tatai-Connector-Token', self._token)]
        return headers

    def _work_inprocess(self, exchange):
        from tatai.web.inprocess import DispatchCancelled, ResponseTooLarge, dispatch_inprocess

        responded = False
        try:
            body = self._read_inprocess_body(exchange)
            if exchange.aborted.is_set():
                return
            headers = self._request_headers(exchange)
            deadline = exchange.header_deadline
            if exchange.body_length:
                deadline = time.monotonic() + self.timeouts.header_for(exchange.method, exchange.target)
                exchange.header_deadline = deadline
            if deadline is None or time.monotonic() >= deadline:
                if not exchange.aborted.is_set():
                    exchange.mark_abort('header_timeout')
                    self._posted_error(exchange, 504)
                return
            response = dispatch_inprocess(
                self._local_server, exchange.method, exchange.target, headers, body,
                max_response_bytes=MAX_RESPONSE_BODY, cancelled=exchange.aborted.is_set,
            )
            if exchange.aborted.is_set():
                return
            if time.monotonic() >= deadline:
                exchange.mark_abort('header_timeout')
                self._posted_error(exchange, 504)
                return
            headers = response_headers(response.headers, False, exchange.version)
            exchange.content_encoding = next((value for name, value in headers if name == 'content-encoding'), 'identity')
            self._posted_respond(exchange, response.status, headers, not response.body)
            responded = True
            length = len(response.body)
            for offset in range(0, length, MAX_DATA_CHUNK):
                exchange.writable.wait()
                if exchange.aborted.is_set():
                    return
                stop = min(offset + MAX_DATA_CHUNK, length)
                exchange.bytes_out = stop
                self._posted_body(exchange, response.body[offset:stop], stop == length)
        except DispatchCancelled:
            pass
        except ResponseTooLarge:
            if not exchange.aborted.is_set():
                self._posted_cancel(exchange, ErrorCode.MESSAGE_TOO_LARGE, 'too_large')
        except Exception:
            if not exchange.aborted.is_set():
                LOG.error('remote request failed: method=%s route=%s conn=%d stream=%d abort_reason=local_error',
                          exchange.method, _route_kind(exchange.target), exchange.conn_id, exchange.stream_id)
                if responded:
                    self._posted_cancel(exchange, ErrorCode.INTERNAL_ERROR, 'local_error')
                else:
                    exchange.mark_abort('local_error')
                    self._posted_error(exchange, 502)
        finally:
            self._pool_slots.release()
            self._posted_finish(exchange)

    def _read_inprocess_body(self, exchange):
        from tatai.web.inprocess import DispatchCancelled

        body = bytearray()
        while len(body) < exchange.body_length and not exchange.aborted.is_set():
            try:
                chunk = exchange.body.get(timeout=self.timeouts.upload_idle)
            except queue.Empty:
                if not exchange.aborted.is_set():
                    self._posted_cancel(exchange, ErrorCode.TIMEOUT, 'upload_timeout')
                raise DispatchCancelled() from None
            if chunk is None or exchange.aborted.is_set():
                raise DispatchCancelled()
            if len(body) + len(chunk) > exchange.body_length:
                self._posted_cancel(exchange, ErrorCode.PROTOCOL_ERROR, 'invalid_body_length')
                raise DispatchCancelled()
            body.extend(chunk)
            exchange.bytes_in += len(chunk)
            self._posted_ack(exchange, len(chunk))
        return bytes(body)

    def _work(self, exchange):
        connection = http.client.HTTPConnection(self.local_host, self.local_port, timeout=self.timeouts.connect)
        responded = False
        try:
            try:
                connection.connect()
            except OSError:
                if not exchange.aborted.is_set():
                    exchange.mark_abort('local_connect_error')
                    exchange.status = 502
                    self._posted_error(exchange, 502)
                return
            with exchange.lock:
                exchange.sock = connection.sock
            if exchange.aborted.is_set():
                return
            connection.putrequest(exchange.method, exchange.target, skip_host=True, skip_accept_encoding=True)
            for name, value in self._request_headers(exchange):
                connection.putheader(name, value)
            connection.endheaders()
            if not self._send_body(connection, exchange):
                return
            connection.sock.settimeout(self.timeouts.header_for(exchange.method, exchange.target))
            try:
                response = connection.getresponse()
            except socket.timeout:
                if not exchange.aborted.is_set():
                    exchange.mark_abort('header_timeout')
                    exchange.status = 504
                    self._posted_error(exchange, 504)
                return
            except (OSError, http.client.HTTPException):
                if not exchange.aborted.is_set():
                    exchange.mark_abort('local_error')
                    exchange.status = 502
                    self._posted_error(exchange, 502)
                return
            if exchange.aborted.is_set():
                return
            content_type = routes_module.media_type(response.getheader('content-type'))
            exchange.event_stream = content_type == EVENT_STREAM_TYPE
            status = response.status if 100 <= response.status <= 599 else 502
            exchange.status = status
            empty = response.length == 0 or status in (204, 304) or (100 <= status < 200)
            headers = response_headers(response.msg, exchange.event_stream, exchange.version)
            exchange.content_encoding = next((value for name, value in headers if name == 'content-encoding'), 'identity')
            self._posted_respond(exchange, status, headers, empty)
            responded = True
            if not empty:
                self._relay_body(connection, response, exchange)
        except socket.timeout:
            if not exchange.aborted.is_set():
                if responded:
                    self._posted_cancel(exchange, ErrorCode.TIMEOUT, 'body_timeout')
                else:
                    exchange.mark_abort('header_timeout')
                    exchange.status = 504
                    self._posted_error(exchange, 504)
        except Exception as exc:
            if not isinstance(exc, (OSError, http.client.HTTPException, ValueError)):
                LOG.error('remote request failed: method=%s route=%s conn=%d stream=%d abort_reason=local_error',
                          exchange.method, _route_kind(exchange.target), exchange.conn_id, exchange.stream_id)
            if not exchange.aborted.is_set():
                if responded:
                    self._posted_cancel(exchange, ErrorCode.INTERNAL_ERROR, 'local_error')
                else:
                    exchange.mark_abort('local_error')
                    exchange.status = 502
                    self._posted_error(exchange, 502)
        finally:
            try:
                connection.close()
            except OSError:
                pass
            self._posted_finish(exchange)

    def _send_body(self, connection, exchange):
        """Stream the declared body to the local service. False when the exchange ended meanwhile."""
        sent = 0
        while sent < exchange.body_length:
            try:
                chunk = exchange.body.get(timeout=self.timeouts.upload_idle)
            except queue.Empty:
                if not exchange.aborted.is_set():
                    self._posted_cancel(exchange, ErrorCode.TIMEOUT, 'upload_timeout')
                return False
            if chunk is None or exchange.aborted.is_set():
                return False
            try:
                connection.send(chunk)
            except OSError:
                # The local service closed early (it may have answered already); its response still counts.
                self._posted_ack(exchange, len(chunk))
                exchange.bytes_in += len(chunk)
                return True
            sent += len(chunk)
            exchange.bytes_in += len(chunk)
            self._posted_ack(exchange, len(chunk))
        return True

    def _relay_body(self, connection, response, exchange):
        idle = self.timeouts.stream_idle if exchange.event_stream else self.timeouts.body_idle
        # http.client drops connection.sock once the response is marked "close"; the socket itself lives on.
        exchange.sock.settimeout(idle)
        total = 0
        while True:
            while not exchange.writable.wait(1.0):
                if exchange.aborted.is_set():
                    return
            if exchange.aborted.is_set():
                return
            data = response.read1(MAX_DATA_CHUNK)
            if exchange.aborted.is_set():
                return
            if not data:
                if response.length:
                    self._posted_cancel(exchange, ErrorCode.INTERNAL_ERROR, 'local_error')
                else:
                    self._posted_body(exchange, b'', True)
                return
            total += len(data)
            exchange.bytes_out = total
            if not exchange.event_stream and total > MAX_RESPONSE_BODY:
                self._posted_cancel(exchange, ErrorCode.MESSAGE_TOO_LARGE, 'too_large')
                return
            self._posted_body(exchange, data, False)
