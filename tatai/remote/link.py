"""The agent link: one outbound WebSocket to the relay's ``/v1/agent``, driving an AgentConnector.

Threading: :class:`RelayLink` owns one daemon thread running an asyncio event loop (the *connector thread*).
The AgentConnector, the forwarder's bookkeeping and every connector call happen on that thread only, so the
sans-I/O core needs no locks. Other threads reach it through :meth:`RelayLink.call` (blocking, returns the result)
or :meth:`RelayLink.post` (fire and forget); both run the function on the loop and then flush the connector's
outgoing envelopes to the socket. The status object is the only state read directly from other threads; it has
its own lock.

Per connection: dial (TLS verified with the system trust store; ``ws://`` only when the caller allowed loopback),
answer the CHALLENGE (the core signs it, bound to the relay host as dialed), wait for AGENT_READY, then loop:
every received binary message goes to ``connector.receive()``, everything ``data_to_send()`` returns goes to an
ordered writer task, ``tick()`` runs every ``tick_interval`` seconds (confirmation deadlines, heartbeats, the
30-second agent-link PING). No message from the relay for ``idle_timeout`` seconds (the relay answers our PINGs,
so a live link is never that quiet) or no AGENT_READY within ``ready_timeout`` means the link is dead.

Reconnecting (:class:`ReconnectPolicy`): exponential backoff with jitter, reset after a link stayed up for
``stable_after`` seconds. Relay error codes change the policy (specification 9.4 and 12):

- ``replaced``: another process holding the same identity connected (two computers sharing a copied data
  directory). Grabbing the link back at once would make both fight and trip the relay's replacement cooldown,
  so the link waits ``replaced_initial`` (60 s) and doubles up to ``replaced_maximum`` (15 min), and the status
  tells the user what is going on.
- ``rate_limited``: the relay's per-IP or replacement cooldown; wait at least ``rate_limited_initial`` (60 s,
  the relay's cooldown), doubling up to ``rate_limited_maximum``.
- ``agent_auth_failed``, ``unsupported_version``, ``protocol_error``, ``unexpected_message``: retrying soon will
  not help (configuration or version mismatch); wait ``fatal_delay`` (5 min) and report it.
- TLS verification failure: never connects insecurely; backoff as for network errors, reported separately.
- everything else (network errors, ``shutdown``, ``timeout``): the normal backoff.
"""

import asyncio
import concurrent.futures
import ipaddress
import logging
import random
import re
import ssl
import threading
import time
from urllib.parse import urlsplit

from .agent import LinkFailed, RelayReady
from .constants import ERROR_NAMES, ErrorCode, MAX_ENVELOPE_SIZE
from .envelope import normalize_relay_host

LOG = logging.getLogger('tatai.remote.link')
# websockets logs frames and headers at DEBUG; keep its own logger quiet whatever the root configuration is.
_WS_LOGGER = logging.getLogger('tatai.remote.link.websockets')
_WS_LOGGER.setLevel(logging.WARNING)

WEBSOCKETS_MISSING = '中继功能需要 Python 依赖 websockets，当前未安装；其他功能不受影响'
_OUTBOX_DATA_HIGH_WATER = 8
_OUTBOX_DATA_LOW_WATER = 4
_DATA_FRAMES_PER_CONN = 4


class WebsocketsUnavailable(RuntimeError):
    def __init__(self):
        super().__init__(WEBSOCKETS_MISSING)


def websockets_available():
    try:
        import websockets.asyncio.client  # noqa: F401
    except ImportError:
        return False
    return True


def _websockets():
    try:
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI
    except ImportError:
        raise WebsocketsUnavailable() from None
    return connect, ConnectionClosed, InvalidHandshake, InvalidURI


# ----- endpoint ---------------------------------------------------------------------------------------------------

def _is_loopback(host):
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_BASE_PATH_RE = re.compile(r'^(?:/[A-Za-z0-9._-]+)*$')


class RelayEndpoint:
    """The relay as configured: ``https://jofun.net/tower`` or ``wss://relay.example.cn`` (with optional subpath).

    - ``agent_url``: where the link dials (``wss://<host><base_path>/v1/agent``);
    - ``relay_host``: the authority bound into the challenge signature (lower-case host plus ``:port`` when the URL
      names one; it must match the relay's ``relay_hosts``);
    - ``pair_origin``: the web shell's base URL for QR links (``https://<host><base_path>``).
    """

    def __init__(self, url, allow_insecure_loopback=False):
        if not isinstance(url, str) or not url:
            raise ValueError('未配置中继地址')
        parts = urlsplit(url.strip())
        scheme = parts.scheme.lower()
        host = (parts.hostname or '').lower()
        if parts.username or parts.password or parts.query or parts.fragment or not host:
            raise ValueError('中继地址格式无效')
        raw_path = parts.path or ''
        if '//' in raw_path or '\\' in raw_path:
            raise ValueError('中继地址格式无效')
        trimmed_path = raw_path.rstrip('/')
        if trimmed_path.endswith('/v1/agent'):
            trimmed_path = trimmed_path[:-len('/v1/agent')]
        if trimmed_path:
            segments = trimmed_path.split('/')[1:]
            if any(seg in ('', '.', '..') for seg in segments) or not _BASE_PATH_RE.fullmatch(trimmed_path):
                raise ValueError('中继地址格式无效')
        if scheme in ('wss', 'https'):
            secure = True
            ws_scheme = 'wss'
        elif scheme in ('ws', 'http') and allow_insecure_loopback and _is_loopback(host):
            secure = False
            ws_scheme = 'ws'
        else:
            raise ValueError('中继地址必须以 https:// 或 wss:// 开头')
        try:
            port = parts.port
        except ValueError:
            raise ValueError('中继地址格式无效') from None
        authority = host if port is None else '%s:%d' % (host, port)
        self.relay_host = normalize_relay_host(authority)
        self.secure = secure
        self.base_path = trimmed_path
        self.agent_url = '%s://%s%s/v1/agent' % (ws_scheme, authority, trimmed_path)
        self.client_url = '%s://%s%s/v1/client' % (ws_scheme, authority, trimmed_path)
        self.feishu_agent_url = '%s://%s%s/v1/feishu-agent' % (ws_scheme, authority, trimmed_path)
        self.pair_origin = '%s://%s%s' % ('https' if secure else 'http', authority, trimmed_path)

    def access_url(self, slug):
        if not slug:
            return None
        return '%s/%s' % (self.pair_origin, slug)

    def __repr__(self):
        return 'RelayEndpoint(%r)' % self.agent_url


def verified_context(context=None):
    """The TLS context for the relay: the system trust store, hostname checked. A caller-supplied context (tests
    with their own CA) must verify too; one that would not is refused."""
    if context is None:
        context = ssl.create_default_context()
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise ValueError('中继连接必须校验 TLS 证书')
    return context


# ----- reconnect policy -------------------------------------------------------------------------------------------

NETWORK, REPLACED, RATE_LIMITED, FATAL, TLS = 'network', 'replaced', 'rate_limited', 'fatal', 'tls'
_FATAL_CODES = frozenset({ErrorCode.AGENT_AUTH_FAILED, ErrorCode.UNSUPPORTED_VERSION, ErrorCode.PROTOCOL_ERROR,
                          ErrorCode.UNEXPECTED_MESSAGE})

MESSAGES = {
    REPLACED: '另一台电脑正在使用同一身份连接中继（可能复制了数据目录）。本机已暂停抢占连接，稍后再试；'
              '请只在一台电脑上启用远程访问，或在本机重置身份后重新配对设备。',
    RATE_LIMITED: '中继限制了本机的连接频率，稍后自动重试。',
    TLS: '中继证书校验失败，已拒绝连接（可能处于需要登录的公共网络，或网络被劫持）。',
    'agent_auth_failed': '中继拒绝了本机身份认证，请确认中继地址填写正确。',
    'unsupported_version': '中继协议版本不兼容，请升级 Tower。',
    FATAL: '中继返回了无法处理的响应，稍后自动重试。',
    'shutdown': '中继正在维护，稍后自动重试。',
    NETWORK: '无法连接中继，稍后自动重试。',
}


class ReconnectPolicy:
    """Backoff parameters (seconds). ``delay()`` is pure apart from the injected random number."""

    def __init__(self, initial=1.0, maximum=60.0, stable_after=60.0, replaced_initial=60.0, replaced_maximum=900.0,
                 rate_limited_initial=60.0, rate_limited_maximum=600.0, fatal_delay=300.0, jitter=0.5,
                 ready_timeout=15.0, idle_timeout=75.0, open_timeout=15.0, tick_interval=0.5):
        self.initial = initial
        self.maximum = maximum
        self.stable_after = stable_after
        self.replaced_initial = replaced_initial
        self.replaced_maximum = replaced_maximum
        self.rate_limited_initial = rate_limited_initial
        self.rate_limited_maximum = rate_limited_maximum
        self.fatal_delay = fatal_delay
        self.jitter = jitter
        self.ready_timeout = ready_timeout
        self.idle_timeout = idle_timeout
        self.open_timeout = open_timeout
        self.tick_interval = tick_interval

    def delay(self, kind, attempt, rand):
        """Seconds before the next dial. ``attempt`` counts consecutive failures of this kind (1 = first)."""
        exponent = max(0, attempt - 1)
        if kind == REPLACED:
            base = min(self.replaced_maximum, self.replaced_initial * (2 ** exponent))
            return base * (1 + self.jitter * rand)        # never sooner than replaced_initial
        if kind == RATE_LIMITED:
            base = min(self.rate_limited_maximum, self.rate_limited_initial * (2 ** exponent))
            return base * (1 + self.jitter * rand)        # never sooner than the relay's cooldown
        if kind == FATAL:
            return self.fatal_delay * (1 + self.jitter * rand)
        base = min(self.maximum, self.initial * (2 ** exponent))
        return base * (1 - self.jitter * rand)

    def __repr__(self):
        return 'ReconnectPolicy(initial=%r, maximum=%r)' % (self.initial, self.maximum)


def classify(code):
    """Map a relay error code (or None for a plain network failure) to a backoff kind."""
    if code == ErrorCode.REPLACED:
        return REPLACED
    if code == ErrorCode.RATE_LIMITED:
        return RATE_LIMITED
    if code in _FATAL_CODES:
        return FATAL
    return NETWORK


class Failure:
    __slots__ = ('kind', 'code', 'detail', 'online_for')

    def __init__(self, kind, code=None, detail='', online_for=0.0):
        self.kind = kind
        self.code = code
        self.detail = detail
        self.online_for = online_for

    @property
    def reason(self):
        if self.code is not None:
            return ERROR_NAMES.get(self.code, 'error_%d' % self.code)
        return self.kind

    def message(self):
        if self.kind == FATAL and self.reason in MESSAGES:
            return MESSAGES[self.reason]
        if self.code == ErrorCode.SHUTDOWN:
            return MESSAGES['shutdown']
        return MESSAGES.get(self.kind, MESSAGES[NETWORK])

    def __repr__(self):
        return 'Failure(%s, %s)' % (self.kind, self.reason)


# ----- status -----------------------------------------------------------------------------------------------------

class LinkStatus:
    """Thread-safe snapshot for the health panel. States: ``disabled``, ``unavailable`` (dependency missing),
    ``error`` (cannot start: bad configuration, unsafe key file), ``connecting``, ``online``, ``offline``
    (with ``reason`` and ``message``), ``stopped``."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._state = {'state': 'stopped', 'reason': None, 'message': None, 'since': clock(), 'retry_at': None,
                       'online_since': None, 'last_error': None, 'relay_limits': None, 'connects': 0,
                       'failures': 0, 'quota_exceeded_at': None}

    def update(self, **fields):
        with self._lock:
            if 'state' in fields and fields['state'] != self._state['state']:
                self._state['since'] = self._clock()
            self._state.update(fields)

    def error(self, reason, message):
        with self._lock:
            self._state['last_error'] = {'reason': reason, 'message': message, 'at': self._clock()}

    def snapshot(self):
        with self._lock:
            snap = dict(self._state)
        if snap['last_error'] is not None:
            snap['last_error'] = dict(snap['last_error'])
        if snap['relay_limits'] is not None:
            snap['relay_limits'] = dict(snap['relay_limits'])
        if snap['retry_at'] is not None:
            snap['retry_in'] = max(0.0, snap['retry_at'] - self._clock())
        return snap

    @property
    def state(self):
        with self._lock:
            return self._state['state']


# ----- the link ---------------------------------------------------------------------------------------------------

class RelayLink:
    """Runs the connector thread. ``get_connector()`` returns the AgentConnector to drive (read at each dial);
    ``on_events(events)`` gets every core event on the connector thread; ``on_flushed()`` runs after each flush."""

    def __init__(self, endpoint, get_connector, on_events, policy=None, status=None, ssl_context=None,
                 use_system_proxy=False, rand=random.random, monotonic=time.monotonic, clock=time.time,
                 on_flushed=None):
        self.endpoint = endpoint
        self._get_connector = get_connector
        self._on_events = on_events
        self._on_flushed = on_flushed
        self.policy = policy or ReconnectPolicy()
        self.status = status or LinkStatus(clock)
        self._ssl = verified_context(ssl_context) if endpoint.secure else None
        self._proxy = True if use_system_proxy else None
        self._rand = rand
        self._monotonic = monotonic
        self._clock = clock
        self._thread = None
        self._loop = None
        self._ready = threading.Event()
        self._stopping = False
        self._wake = None
        self._ws = None
        self._outbox = None
        self._attempts = {}
        self._online_at = None
        self._skip_wait = False
        self.dials = 0

    def __repr__(self):
        return 'RelayLink(%r, state=%s)' % (self.endpoint, self.status.state)

    # ----- lifecycle (any thread) -----------------------------------------------------------------------------

    def start(self):
        _websockets()
        if self._thread is not None:
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._thread_main, name='tatai-relay-link', daemon=True)
        self._thread.start()
        self._ready.wait(10)

    def stop(self, timeout=10.0):
        thread, loop = self._thread, self._loop
        if thread is None:
            return
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(self._request_stop)
            except RuntimeError:
                pass
        thread.join(timeout)
        self._thread = None
        self.status.update(state='stopped', reason=None, message=None, retry_at=None, online_since=None)

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def on_loop_thread(self):
        return self._thread is not None and threading.current_thread() is self._thread

    def call(self, fn, timeout=10.0):
        """Run ``fn()`` on the connector thread, flush, and return its result (exceptions propagate)."""
        if self.on_loop_thread():
            try:
                return fn()
            finally:
                self.flush()
        loop = self._loop
        if loop is None or not self.running:
            raise RuntimeError('relay link is not running')
        future = concurrent.futures.Future()

        def runner():
            if not future.set_running_or_notify_cancel():
                return
            try:
                result = fn()
            except BaseException as exc:    # handed to the caller's thread
                future.set_exception(exc)
            else:
                future.set_result(result)
            finally:
                self.flush()
        loop.call_soon_threadsafe(runner)
        return future.result(timeout)

    def post(self, fn):
        """Run ``fn()`` on the connector thread soon, then flush. Silently dropped once the link stopped."""
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._run_posted, fn)
        except RuntimeError:     # loop closed
            pass

    def reconnect_now(self):
        """Skip the current backoff wait (e.g. the user pressed retry) or redial after a connector change."""
        def run():
            self._skip_wait = True
            if self._wake is not None:
                self._wake.set()
            if self._ws is not None:
                asyncio.ensure_future(self._ws.close())
        self.post(run)

    # ----- connector thread -----------------------------------------------------------------------------------

    def _run_posted(self, fn):
        try:
            fn()
        except Exception:     # a worker's late callback must never kill the loop
            LOG.exception('relay link callback failed')
        finally:
            self.flush()

    def flush(self):
        connector = self._get_connector()
        outbox = self._outbox
        if connector is not None:
            if outbox is None:
                connector.data_to_send()
            else:
                # Leave bulk DATA unsealed so a later control frame can still take the next sequence number.
                room = max(0, _OUTBOX_DATA_HIGH_WATER - outbox.qsize())
                for raw in connector.data_to_send(max_data_per_conn=_DATA_FRAMES_PER_CONN if room else 0,
                                                  max_data_frames=room):
                    outbox.put_nowait(raw)
        if self._on_flushed is not None:
            self._on_flushed()

    def _dispatch(self, events):
        failure = None
        for event in events:
            if isinstance(event, RelayReady):
                self.status.update(state='online', reason=None, message=None, retry_at=None,
                                   online_since=self._clock(),
                                   relay_limits={'max_clients': event.max_clients, 'max_devices': event.max_devices,
                                                 'max_envelope': event.max_envelope,
                                                 'daily_quota_mib': event.daily_quota_mib})
                self._online_at = self._monotonic()
            elif isinstance(event, LinkFailed):
                failure = Failure(classify(event.code), event.code)
        if events:
            try:
                self._on_events(events)
            except Exception:
                LOG.exception('relay event handler failed')
        return failure

    def _request_stop(self):
        self._stopping = True
        if self._wake is not None:
            self._wake.set()
        if self._ws is not None:
            asyncio.ensure_future(self._ws.close())

    def _thread_main(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._main())
        finally:
            try:
                pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                self._loop = None
                loop.close()

    async def _main(self):
        self._wake = asyncio.Event()
        self._ready.set()
        ticker = asyncio.ensure_future(self._ticker())
        try:
            await self._run()
        finally:
            ticker.cancel()

    async def _ticker(self):
        while True:
            await asyncio.sleep(self.policy.tick_interval)
            connector = self._get_connector()
            if connector is None:
                continue
            try:
                self._dispatch(connector.tick(self._monotonic()))
            except Exception:
                LOG.exception('relay tick failed')
            self.flush()

    async def _run(self):
        while not self._stopping:
            self.status.update(state='connecting', retry_at=None)
            failure = await self._connect_once()
            if self._stopping:
                break
            if self._skip_wait:
                self._skip_wait = False
                continue
            delay = self._next_delay(failure)
            message = failure.message()
            self.status.update(state='offline', reason=failure.reason, message=message, online_since=None,
                               retry_at=self._clock() + delay)
            self.status.error(failure.reason, message)
            with self.status._lock:
                self.status._state['failures'] += 1
            LOG.info('relay link offline: reason=%s retry_in=%.1fs', failure.reason, delay)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except asyncio.TimeoutError:
                pass
            self._skip_wait = False

    def _next_delay(self, failure):
        if failure.online_for >= self.policy.stable_after:
            # A link that stayed up resets the normal backoff; replacement and rate limits keep escalating
            # unless the link stayed up for much longer (two machines taking turns must not reset each other).
            self._attempts.pop(NETWORK, None)
            self._attempts.pop(TLS, None)
            if failure.online_for >= 10 * self.policy.stable_after:
                self._attempts.clear()
        attempt = self._attempts.get(failure.kind, 0) + 1
        self._attempts[failure.kind] = attempt
        kind = NETWORK if failure.kind == TLS else failure.kind
        return self.policy.delay(kind, attempt, self._rand())

    async def _connect_once(self):
        connect, ConnectionClosed, InvalidHandshake, InvalidURI = _websockets()
        connector = self._get_connector()
        self.dials += 1
        kwargs = dict(compression=None, max_size=MAX_ENVELOPE_SIZE, ping_interval=None, open_timeout=None,
                      close_timeout=3, max_queue=64, user_agent_header='tatai-agent', proxy=self._proxy,
                      logger=_WS_LOGGER, additional_headers={'X-Tower-Broker': '1'})
        if self._ssl is not None:
            kwargs['ssl'] = self._ssl
        try:
            ws = await asyncio.wait_for(connect(self.endpoint.agent_url, **kwargs), self.policy.open_timeout)
        except ssl.SSLCertVerificationError:
            return Failure(TLS)
        except ssl.SSLError:
            return Failure(TLS)
        except InvalidURI:
            return Failure(FATAL)
        except (OSError, asyncio.TimeoutError, InvalidHandshake, EOFError):
            return Failure(NETWORK)
        with self.status._lock:
            self.status._state['connects'] += 1
        self._ws = ws
        self._outbox = asyncio.Queue()
        self._online_at = None
        writer = asyncio.ensure_future(self._writer(ws, self._outbox))
        opened = self._monotonic()
        failure = None
        try:
            connector.link_opened()
            while failure is None:
                if self._online_at is None:
                    timeout = max(0.01, self.policy.ready_timeout - (self._monotonic() - opened))
                else:
                    timeout = self.policy.idle_timeout
                try:
                    message = await asyncio.wait_for(ws.recv(), timeout)
                except asyncio.TimeoutError:
                    failure = Failure(NETWORK, ErrorCode.TIMEOUT)
                    break
                except ConnectionClosed as exc:
                    failure = self._closed(exc)
                    break
                if isinstance(message, str):
                    failure = Failure(FATAL, ErrorCode.PROTOCOL_ERROR)
                    break
                failure = self._dispatch(connector.receive(message, self._monotonic()))
                self.flush()
        except Exception:
            LOG.exception('relay link failed')
            failure = Failure(NETWORK, ErrorCode.INTERNAL_ERROR)
        finally:
            writer.cancel()
            self._outbox = None
            self._ws = None
            online_for = 0.0 if self._online_at is None else self._monotonic() - self._online_at
            self._online_at = None
            try:
                self._dispatch(connector.link_closed())
            finally:
                self.flush()
            try:
                await ws.close()
            except Exception:
                pass
        failure.online_for = online_for
        return failure

    def _closed(self, exc):
        frame = getattr(exc, 'rcvd', None)
        code = getattr(frame, 'code', None)
        if code is not None and 4000 <= code <= 4999:
            relay_code = code - 4000
            return Failure(classify(relay_code), relay_code)
        return Failure(NETWORK)

    async def _writer(self, ws, outbox):
        try:
            while True:
                raw = await outbox.get()
                await ws.send(raw)
                if self._outbox is outbox and outbox.qsize() <= _OUTBOX_DATA_LOW_WATER:
                    connector = self._get_connector()
                    if connector is not None and connector.has_pending_data():
                        # A writable socket can complete send() without yielding. Let the reader and
                        # posted callbacks queue any controls before sealing the next DATA batch.
                        await asyncio.sleep(0)
                        if self._outbox is outbox and outbox.qsize() <= _OUTBOX_DATA_LOW_WATER:
                            self.flush()
        except asyncio.CancelledError:
            raise
        except Exception:
            try:
                await ws.close()
            except Exception:
                pass
