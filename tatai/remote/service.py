"""RelayService: the desktop connector assembled (identity, device registry, relay link, local forwarding) and
the application-layer calls the local service's HTTP handlers will use.

Usage (the integration task does this at service start-up)::

    service = RelayService(RelayConfig(data_dir=DATA_DIR, enabled=True, relay_url='wss://relay.example.cn',
                                       local_port=PORT, connector_token=TOKEN))
    service.start()            # never raises for runtime problems; see status()
    ...
    service.status()           # dict for the health panel
    url = service.create_pairing_link()
    service.pending_pairings() / confirm_pairing(attempt_id) / reject_pairing(attempt_id) / cancel_pairing()
    service.list_devices() / rename_device(device_id, name) / revoke_device(device_id)
    service.stop()             # at shutdown; flushes last-seen times

Threading model
---------------
- One *connector thread* (owned by RelayLink, an asyncio loop) is the only thread that touches the AgentConnector,
  the forwarder's exchange table and the live-session table. It runs from ``start()`` to ``stop()``, whether or not
  the relay is reachable, so pairing timers keep running while offline.
- Every public method here is thread-safe: it runs its work on the connector thread via ``RelayLink.call()`` and
  waits for the result (``call_timeout``, 10 s). The local service's request threads can call them directly.
  Calling them from the connector thread itself (e.g. from the ``listener``) also works.
- Forwarded requests each get a short-lived worker thread for the blocking HTTP exchange (forward.py); workers hand
  results back with ``RelayLink.post()``.
- The device registry has its own lock; ``status()`` reads a lock-protected snapshot and never blocks on the loop.
- ``listener(kind, data)``, when given, is called on the connector thread for pairing and session events
  (``pairing_requested``, ``pairing_ended``, ``device_paired``, ``device_online``, ``device_offline``); it must not
  block. ``data`` never contains keys or the pairing secret.
"""

import logging
import threading
import time

from . import envelope, routes
from .constants import CONFIRMATION_TIMEOUT_SECONDS, ErrorCode, ERROR_NAMES, MAX_CONFIRMATION_TIMEOUT_SECONDS
from .errors import CryptoUnavailable
from .forward import ForwardTimeouts, LocalForwarder, device_tag
from .link import LinkStatus, ReconnectPolicy, RelayEndpoint, RelayLink, WEBSOCKETS_MISSING, websockets_available
from .storage import StorageError
from .wire import b64url_decode, b64url_encode, encode_name

LOG = logging.getLogger('tatai.remote.service')

_UNSET = object()


class RelayUnavailable(RuntimeError):
    """The relay feature is not running (disabled, dependency missing or failed to start); see status()."""

    def __init__(self, message='远程访问未启用'):
        super().__init__(message)


class RelayConfig:
    """Everything the connector needs, passed in by the caller (nothing is read from the environment).

    ``connector_token`` is the internal token the local service checks on X-Tatai-Connector-Token (11.1); it is
    never shown by ``repr``. ``legacy_forwarding_headers`` switches the 11.1 transition rules (Origin on writes);
    turn it off once D8 principals are in place. ``allow_insecure_loopback`` permits ``ws://`` to a loopback relay
    and exists for tests only. ``ssl_context`` may replace the system trust store (tests) but must still verify.
    """

    FIELDS = ('data_dir', 'enabled', 'relay_url', 'local_host', 'local_port', 'connector_token',
              'allow_folder_browse', 'allow_global_settings', 'confirmation_timeout', 'agent_name',
              'custom_slug', 'access_pin',
              'legacy_forwarding_headers', 'allow_insecure_loopback', 'use_system_proxy', 'forward_timeouts',
              'reconnect', 'ssl_context', 'last_seen_interval')

    def __init__(self, data_dir, enabled=False, relay_url='', local_host='127.0.0.1', local_port=0,
                 connector_token='', allow_folder_browse=True, allow_global_settings=False,
                 confirmation_timeout=CONFIRMATION_TIMEOUT_SECONDS, agent_name='我的电脑',
                 custom_slug='', access_pin='',
                 legacy_forwarding_headers=True, allow_insecure_loopback=False, use_system_proxy=False,
                 forward_timeouts=None, reconnect=None, ssl_context=None, last_seen_interval=300.0):
        self.data_dir = data_dir
        self.enabled = enabled
        self.relay_url = relay_url
        self.local_host = local_host
        self.local_port = local_port
        self.connector_token = connector_token
        self.allow_folder_browse = allow_folder_browse
        self.allow_global_settings = allow_global_settings
        self.confirmation_timeout = confirmation_timeout
        self.agent_name = agent_name
        self.custom_slug = custom_slug or ''
        self.access_pin = access_pin or ''
        self.legacy_forwarding_headers = legacy_forwarding_headers
        self.allow_insecure_loopback = allow_insecure_loopback
        self.use_system_proxy = use_system_proxy
        self.forward_timeouts = forward_timeouts or ForwardTimeouts()
        self.reconnect = reconnect or ReconnectPolicy()
        self.ssl_context = ssl_context
        self.last_seen_interval = last_seen_interval

    def validate(self):
        """Raise ValueError (Chinese message) for an unusable configuration; returns the RelayEndpoint."""
        if not self.data_dir:
            raise ValueError('未指定数据目录')
        endpoint = RelayEndpoint(self.relay_url, self.allow_insecure_loopback)
        if not isinstance(self.local_port, int) or not 0 < self.local_port < 65536:
            raise ValueError('本机服务端口无效')
        if not isinstance(self.local_host, str) or not self.local_host:
            raise ValueError('本机服务地址无效')
        if not isinstance(self.connector_token, str) or len(self.connector_token) < 16:
            raise ValueError('连接器内部令牌缺失或过短')
        if not isinstance(self.confirmation_timeout, int) or \
                not 1 <= self.confirmation_timeout <= MAX_CONFIRMATION_TIMEOUT_SECONDS:
            raise ValueError('配对确认时限必须在 1–3600 秒之间')
        encode_name(self.agent_name)
        if self.custom_slug:
            envelope.normalize_slug(self.custom_slug)
        if self.access_pin and (len(self.access_pin) != 6 or not self.access_pin.isascii() or not self.access_pin.isdigit()):
            raise ValueError('访问密码必须是 6 位纯数字')
        return endpoint

    def __repr__(self):
        shown = ', '.join('%s=%r' % (name, getattr(self, name)) for name in self.FIELDS
                          if name not in ('connector_token', 'access_pin', 'ssl_context'))
        return 'RelayConfig(%s, connector_token=%s, access_pin=%s)' % (
            shown,
            '<set>' if self.connector_token else '<unset>',
            '<set>' if self.access_pin else '<unset>',
        )


def _device_id(value):
    if isinstance(value, (bytes, bytearray)):
        if len(value) != 32:
            raise ValueError('invalid device id')
        return bytes(value)
    return b64url_decode(value, 32)


class RelayService:
    def __init__(self, config, listener=None, clock=time.time, monotonic=time.monotonic, rand=None,
                 call_timeout=10.0, share_store=None, *, local_server=None):
        self.config = config
        self._listener = listener
        self._clock = clock
        self._monotonic = monotonic
        self._rand = rand
        self._call_timeout = call_timeout
        self._lock = threading.RLock()        # start/stop/reset
        self.status_object = LinkStatus(clock)
        self.status_object.update(state='disabled')
        self._link = None
        self._connector = None
        self._registry = None
        self._share_store = share_store
        self._local_server = local_server
        self._identity_store = None
        self._forwarder = None
        self._broker_publisher = None
        self._endpoint = None
        self._sessions = {}                   # conn_id -> device_id (connector thread)
        self._share_sessions = {}             # conn_id -> share_id_str (connector thread)
        self._pending_pairings = 0
        self._offer = None
        self._slug_status = None
        self._slug_error = None
        self._capabilities = {routes.FOLDER_BROWSE: bool(config.allow_folder_browse),
                              routes.GLOBAL_SETTINGS: bool(config.allow_global_settings)}

    def __repr__(self):
        return 'RelayService(state=%s)' % self.status_object.state

    # ----- lifecycle ------------------------------------------------------------------------------------------

    def start(self):
        """Start the connector thread and dial the relay. Problems end up in ``status()``; returns True if running."""
        from .agent import AgentConnector
        from .backend import available as crypto_available
        from .device_store import PersistentDeviceRegistry
        from .identity_store import IdentityStore
        from .share_store import ShareStore
        with self._lock:
            if self._link is not None:
                return True
            config = self.config
            if not config.enabled:
                self.status_object.update(state='disabled', reason=None, message=None)
                return False
            if not crypto_available():
                return self._unavailable(str(CryptoUnavailable()))
            if not websockets_available():
                return self._unavailable(WEBSOCKETS_MISSING)
            try:
                endpoint = config.validate()
            except ValueError as exc:
                return self._failed('config', str(exc))
            try:
                identity_store = IdentityStore(config.data_dir)
                identity = identity_store.load_or_create()
                registry = PersistentDeviceRegistry(config.data_dir, clock=self._clock,
                                                    last_seen_interval=config.last_seen_interval).load()
                shares = self._share_store if self._share_store is not None else ShareStore(config.data_dir, clock=self._clock).load()
            except StorageError as exc:
                return self._failed('storage', str(exc))
            self._endpoint = endpoint
            self._identity_store = identity_store
            self._registry = registry
            self._share_store = shares
            self._slug_status = 'pending' if config.custom_slug else None
            self._slug_error = None
            self._connector = AgentConnector(identity, registry, endpoint.relay_host, config.agent_name,
                                             confirmation_timeout=config.confirmation_timeout,
                                             custom_slug=config.custom_slug,
                                             access_pin=config.access_pin,
                                             share_store=shares,
                                             wall_clock=self._clock)
            self._forwarder = LocalForwarder(lambda: self._connector, self._post, lambda: dict(self._capabilities),
                                             config.local_host, config.local_port, config.connector_token,
                                             config.legacy_forwarding_headers, config.forward_timeouts,
                                             on_activity=self._registry.touch,
                                             on_share_activity=shares.touch, local_server=self._local_server)
            extra = {} if self._rand is None else {'rand': self._rand}
            self._link = RelayLink(endpoint, lambda: self._connector, self._on_events, policy=config.reconnect,
                                   status=self.status_object, ssl_context=config.ssl_context,
                                   use_system_proxy=config.use_system_proxy, monotonic=self._monotonic,
                                   clock=self._clock, on_flushed=self._forwarder.update_backpressure, **extra)
            if self._local_server is not None:
                from .broker_publisher import BrokerPublisher
                try:
                    self._broker_publisher = BrokerPublisher(self._connector, self._local_server,
                        config.data_dir, config.connector_token, call=self._call)
                    self._broker_publisher.start()
                except (StorageError, ValueError, AttributeError) as exc:
                    LOG.warning('broker publisher unavailable: %s', type(exc).__name__)
                    self._broker_publisher = None
            self.status_object.update(reason=None, message=None)
            self._link.start()
            LOG.info('relay connector started')
            return True

    def _unavailable(self, message):
        self.status_object.update(state='unavailable', reason='dependency', message=message)
        return False

    def _failed(self, reason, message):
        self.status_object.update(state='error', reason=reason, message=message)
        self.status_object.error(reason, message)
        return False

    def stop(self):
        with self._lock:
            publisher, self._broker_publisher = self._broker_publisher, None
            if publisher is not None:
                publisher.stop()
            link, self._link = self._link, None
            if link is None:
                return
            try:
                link.call(self._shutdown, self._call_timeout)
            except Exception:
                pass
            try:
                link.stop()
            finally:
                # Also release the pool if the connector loop was already unavailable.
                if self._forwarder is not None:
                    self._forwarder.shutdown()
            if self._registry is not None:
                self._registry.flush()
            if self._share_store is not None:
                self._share_store.flush()
            self._sessions = {}
            self._share_sessions = {}
            self._pending_pairings = 0
            self.status_object.update(state='stopped' if self.config.enabled else 'disabled')
            LOG.info('relay connector stopped')

    def _shutdown(self):
        if self._forwarder is not None:
            self._forwarder.shutdown()
        if self._connector is not None:
            self._connector.cancel_pairing()
        self._offer = None
        self._pending_pairings = 0

    @property
    def running(self):
        return self._link is not None and self._link.running

    def _call(self, fn):
        link = self._link
        if link is None or not link.running:
            snap = self.status_object.snapshot()
            raise RelayUnavailable(snap.get('message') or '远程访问未启用')
        return link.call(fn, self._call_timeout)

    def _post(self, fn):
        link = self._link
        if link is not None:
            link.post(fn)

    # ----- events (connector thread) --------------------------------------------------------------------------

    def _notify(self, kind, data):
        if self._listener is None:
            return
        try:
            self._listener(kind, data)
        except Exception:
            LOG.exception('relay listener failed')

    def _on_events(self, events):
        from .agent import (ConnectionEnded, LinkFailed, PairingCompleted, PairingConfirmationEnded,
                            PairingConfirmationRequested, RelayReady, RemoteRequest, RemoteRequestData,
                            RemoteStreamCancelled, SessionOpened, ShareSessionOpened, SlugRegistered)
        forwarder = self._forwarder
        for event in events:
            if self._broker_publisher is not None:
                self._broker_publisher.on_event(event)
            if isinstance(event, RemoteRequest):
                forwarder.on_request(event)
            elif isinstance(event, RemoteRequestData):
                forwarder.on_data(event)
            elif isinstance(event, RemoteStreamCancelled):
                forwarder.on_cancel(event.conn_id, event.stream_id)
            elif isinstance(event, RelayReady):
                if self.config.custom_slug:
                    self._slug_status = 'pending'
                    self._slug_error = None
                self._notify('relay_online', {})
            elif isinstance(event, SlugRegistered):
                if event.code == ErrorCode.OK:
                    self._slug_status = 'ok'
                    self._slug_error = None
                elif event.code == ErrorCode.SLUG_TAKEN:
                    self._slug_status = 'taken'
                    self._slug_error = f'专属后缀「{event.slug}」已被占用，请更换一个名称'
                else:
                    self._slug_status = 'error'
                    self._slug_error = '专属后缀注册失败，请检查格式后重试'
                self._notify('slug_registered', {'slug': event.slug, 'status': self._slug_status, 'error': self._slug_error})
            elif isinstance(event, LinkFailed):
                reason = ERROR_NAMES.get(event.code, event.code)
                LOG.warning('relay link failed: code=%d reason=%s', event.code, reason)
                self._notify('relay_offline', {'code': reason})
            elif isinstance(event, SessionOpened):
                LOG.info('relay session opened: conn=%d device=%s', event.conn_id, device_tag(event.device_id))
                self._sessions[event.conn_id] = event.device_id
                self._registry.touch(event.device_id)
                self._notify('device_online', {'device_id': b64url_encode(event.device_id)})
            elif isinstance(event, ShareSessionOpened):
                LOG.info('relay share session opened: conn=%d device=%s', event.conn_id, device_tag(None, event.share_scope))
                self._share_sessions[event.conn_id] = event.share_scope.share_id_str
                self._notify('share_guest_online', {'share_id': event.share_scope.share_id_str})
            elif isinstance(event, ConnectionEnded):
                forwarder.on_connection_ended(event.conn_id)
                device_id = self._sessions.pop(event.conn_id, None)
                share_id_str = self._share_sessions.pop(event.conn_id, None)
                tag = 'share:' + share_id_str[:8] if share_id_str else device_tag(device_id or event.device_id)
                LOG.info('relay session ended: conn=%d device=%s code=%d reason=%s by_peer=%s',
                         event.conn_id, tag, event.code, ERROR_NAMES.get(event.code, event.code), event.by_peer)
                if event.code == ErrorCode.QUOTA_EXCEEDED:
                    self.status_object.update(quota_exceeded_at=self._clock())
                if device_id is not None:
                    self._notify('device_offline', {'device_id': b64url_encode(device_id),
                                                    'code': ERROR_NAMES.get(event.code, event.code)})
                elif share_id_str is not None:
                    self._notify('share_guest_offline', {'share_id': share_id_str,
                                                         'code': ERROR_NAMES.get(event.code, event.code)})
            elif isinstance(event, PairingConfirmationRequested):
                self._pending_pairings = len(self._connector.pending_pairings()) if self._connector is not None else 0
                LOG.info('pairing confirmation requested')
                self._notify('pairing_requested', self._attempt_view(event))
            elif isinstance(event, PairingConfirmationEnded):
                self._pending_pairings = len(self._connector.pending_pairings()) if self._connector is not None else 0
                self._notify('pairing_ended', {'attempt_id': event.attempt_id,
                                               'code': ERROR_NAMES.get(event.code, event.code)})
            elif isinstance(event, PairingCompleted):
                self._pending_pairings = len(self._connector.pending_pairings()) if self._connector is not None else 0
                LOG.info('device paired')
                self._offer = None
                self._notify('device_paired', {'device_id': b64url_encode(event.device.device_id),
                                               'name': event.device.name})

    def _attempt_view(self, attempt):
        return {'attempt_id': attempt.attempt_id, 'device_name': attempt.device_name,
                'device_id': b64url_encode(attempt.device_id), 'verification_code': attempt.display_code,
                'expires_in': max(0, int(round(attempt.expires_at - self._monotonic())))}

    def _drain(self):
        """After a command: collect the events it produced (the core queues them until the next tick)."""
        self._link._dispatch(self._connector.tick(self._monotonic()))

    # ----- status ---------------------------------------------------------------------------------------------

    def forward_metrics(self):
        forwarder = self._forwarder
        result = (forwarder.route_metrics() if forwarder is not None else
                  {'in_process': 0, 'loopback': 0, 'pool_workers': 0, 'routes': {}})
        if self._broker_publisher is not None:
            result['broker'] = self._broker_publisher.metrics()
        return result

    def status(self):
        """Health-panel snapshot: state, reason, message, last_error, since, retry_in, relay_limits, ... plus the
        agent id, device and live-session counts and whether the device registry failed to save."""
        snap = self.status_object.snapshot()
        snap['enabled'] = bool(self.config.enabled)
        snap['relay_url'] = self._endpoint.agent_url if self._endpoint else None
        connector = self._connector
        snap['agent_id'] = b64url_encode(connector.agent_id) if connector is not None else None
        registry = self._registry
        snap['devices'] = registry.count() if registry is not None else 0
        snap['sessions'] = len(self._sessions)
        snap['guest_sessions'] = len(self._share_sessions)
        snap['active_shares'] = self._share_store.count_active() if self._share_store is not None else 0
        snap['pending_pairings'] = self._pending_pairings
        snap['registry_error'] = registry.last_error if registry is not None else None
        snap['capabilities'] = dict(self._capabilities)
        slug = connector.custom_slug if connector is not None else (self.config.custom_slug or '')
        snap['custom_slug'] = slug or None
        snap['has_pin'] = bool(self.config.access_pin)
        snap['slug_status'] = self._slug_status
        snap['slug_error'] = self._slug_error
        snap['access_url'] = self._endpoint.access_url(slug) if (self._endpoint and slug) else None
        return snap

    def set_capabilities(self, allow_folder_browse=_UNSET, allow_global_settings=_UNSET):
        """Change the two remote capability switches (11.5) at runtime; takes effect for the next request.
        Only the local principal may change them; enforcing that is the caller's job."""
        if allow_folder_browse is not _UNSET:
            self._capabilities[routes.FOLDER_BROWSE] = bool(allow_folder_browse)
            self.config.allow_folder_browse = bool(allow_folder_browse)
        if allow_global_settings is not _UNSET:
            self._capabilities[routes.GLOBAL_SETTINGS] = bool(allow_global_settings)
            self.config.allow_global_settings = bool(allow_global_settings)
        return dict(self._capabilities)

    def reconnect_now(self):
        if self._link is not None:
            self._link.reconnect_now()

    # ----- pairing --------------------------------------------------------------------------------------------

    def create_pairing_link(self):
        """A new QR link (``https://<relay>/pair#v=1&a=…&s=…``); the previous one stops working. Contains the
        one-time pairing secret: show it as a QR code, never log it."""
        def run():
            self._offer = self._connector.create_pairing(self._monotonic())
            url = self._offer.url(self._endpoint.pair_origin)
            self._drain()
            return url
        return self._call(run)

    def current_pairing(self):
        """``{'expires_in': seconds}`` for the QR code on screen, or None when there is no usable one."""
        def run():
            offer = self._offer
            now = self._monotonic()
            if offer is None or not offer.usable(now):
                return None
            return {'expires_in': max(0, int(offer.expires_at - now))}
        return self._call(run)

    def cancel_pairing(self):
        def run():
            self._offer = None
            self._connector.cancel_pairing()
            self._drain()
        self._call(run)

    def pending_pairings(self):
        """Requests awaiting the user: device name, verification code (``"315 135"``), seconds left."""
        return self._call(lambda: [self._attempt_view(a) for a in self._connector.pending_pairings()])

    def confirm_pairing(self, attempt_id):
        def run():
            done = self._connector.confirm_pairing(str(attempt_id), self._monotonic())
            self._drain()
            return done
        return self._call(run)

    def reject_pairing(self, attempt_id):
        def run():
            done = self._connector.reject_pairing(str(attempt_id))
            self._drain()
            return done
        return self._call(run)

    # ----- devices --------------------------------------------------------------------------------------------

    def list_devices(self):
        def run():
            online = set(self._sessions.values())
            return [{'device_id': b64url_encode(r.device_id), 'name': r.name, 'paired_at': r.paired_at,
                     'last_seen': r.last_seen, 'online': r.device_id in online} for r in self._registry.list()]
        return self._call(run)

    def rename_device(self, device_id, name):
        """False for an unknown device; ValueError for an invalid id or name (1–96 UTF-8 bytes, no controls)."""
        device = _device_id(device_id)
        encode_name(name)
        return self._call(lambda: self._registry.rename(device, name))

    def revoke_device(self, device_id):
        """Delete the device (saved at once) and close its live sessions with an authenticated ``revoked``."""
        device = _device_id(device_id)

        def run():
            removed = self._connector.revoke_device(device)
            if removed and self._broker_publisher is not None:
                self._broker_publisher.rotate_owner()
            self._drain()
            return removed
        return self._call(run)

    def revoke_share(self, share_id):
        """Revoke a share link and disconnect every live guest connection immediately."""
        def run():
            revoked = self._connector.revoke_share(share_id)
            if revoked and self._broker_publisher is not None:
                self._broker_publisher.rotate_share(share_id)
            self._drain()
            return revoked
        return self._call(run)

    def online_guests_by_share(self):
        """Return ``{share_id_str: count}`` of currently connected share guests."""
        def run():
            counts = {}
            for sid in self._share_sessions.values():
                counts[sid] = counts.get(sid, 0) + 1
            return counts
        return self._call(run)

    def reset_identity(self):
        """New agent identity: every paired device stops working and must pair again. Ask the user first.
        Returns the new agent id (base64url)."""
        from .agent import AgentConnector

        def run():
            self._forwarder.abort_all()
            self._connector.cancel_pairing()
            self._offer = None
            self._pending_pairings = 0
            self._share_sessions = {}
            identity = self._identity_store.reset()
            old = self._connector
            self._registry.clear()
            if self._share_store is not None:
                self._share_store.clear()
            old_link_ready = old.link_state != 'closed'
            self.status_object.update(state='connecting', online_since=None, retry_at=None, reason=None, message=None)
            self._connector = AgentConnector(identity, self._registry, self._endpoint.relay_host,
                                             self.config.agent_name,
                                             confirmation_timeout=self.config.confirmation_timeout,
                                             custom_slug=self.config.custom_slug,
                                             access_pin=self.config.access_pin,
                                             share_store=self._share_store,
                                             wall_clock=self._clock)
            if self._broker_publisher is not None:
                self._broker_publisher.replace_connector(self._connector)
            if old_link_ready:
                # The socket was authenticated as the old identity: drop it and dial again as the new one.
                old.link_closed()
            return b64url_encode(self._connector.agent_id)
        agent_id = self._call(run)
        self._link.reconnect_now()
        return agent_id
