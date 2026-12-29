"""Agent (desktop connector) core: one relay link, many client connections, the device registry and revocation.

Sans-I/O. The I/O layer (a later task) opens the WebSocket, calls ``link_opened()``, feeds every received
message to ``receive()``, writes everything ``data_to_send()`` returns, and calls ``tick()`` about once a second.
Request events are answered with ``respond()`` / ``send_body()``; forwarding rules live in the specification.

Pairing needs the user's confirmation by default: a verified attempt yields ``PairingConfirmationRequested``
(device name plus the 6-digit code both screens show) and waits for ``confirm_pairing()`` / ``reject_pairing()``.
"""

import os
import struct
import time

from . import crypto, envelope
from .constants import (AGENT_LINK_PING_SECONDS, CONFIRMATION_TIMEOUT_SECONDS, DEFAULT_MAX_DEVICES, EnvelopeType,
                        ErrorCode, HANDSHAKE_TIMEOUT_SECONDS, InnerType, MAX_CONFIRMATION_TIMEOUT_SECONDS,
                        MAX_PAIRING_ATTEMPTS, MAX_PIN_FAILURES, PIN_LOCKOUT_SECONDS, SUPPORTED_VERSIONS, BrokerGrantFlags)
from .errors import RelayProtocolError
from .handshake import AgentHandshake
from .keys import SystemRandomness
from .messages import encode_alert, parse_alert, parse_hello, peek_type
from .pairing import AgentPairing, PairingOffer
from .schedule import agent_id_for, format_verification_code
from .session import DataReceived, RequestReceived, SecureSession, SessionClosed, StreamCancelled
from .share_auth import AgentShareAuth
from .share_store import ShareScope, decode_share_id
from .spake2 import AgentPinUnlock


class DeviceRecord:
    __slots__ = ('device_id', 'public_key', 'name', 'paired_at', 'last_seen')

    def __init__(self, device_id, public_key, name, paired_at, last_seen=None):
        self.device_id = device_id
        self.public_key = public_key
        self.name = name
        self.paired_at = paired_at
        self.last_seen = last_seen


class MemoryDeviceRegistry:
    """In-memory registry; the persistent one (a later task) implements the same four methods."""

    def __init__(self):
        self._devices = {}

    def get(self, device_id):
        return self._devices.get(bytes(device_id))

    def add(self, record):
        self._devices[bytes(record.device_id)] = record

    def remove(self, device_id):
        return self._devices.pop(bytes(device_id), None) is not None

    def count(self):
        return len(self._devices)

    def list(self):
        return list(self._devices.values())


# ----- events ---------------------------------------------------------------------------------------------------

class BrokerReady:
    def __init__(self, enabled, max_object_bytes=0, max_agent_cache_bytes=0):
        self.enabled = enabled
        self.max_object_bytes = max_object_bytes
        self.max_agent_cache_bytes = max_agent_cache_bytes


class BrokerDemandChanged:
    def __init__(self, channel_id, subscriber_count, topic_ids):
        self.channel_id = channel_id
        self.subscriber_count = subscriber_count
        self.topic_ids = tuple(topic_ids)


class BrokerPullRequested:
    def __init__(self, channel_id, topic_id):
        self.channel_id = channel_id
        self.topic_id = topic_id


class RelayReady:
    __slots__ = ('max_clients', 'max_devices', 'max_envelope', 'daily_quota_mib')

    def __init__(self, max_clients, max_devices, max_envelope, daily_quota_mib):
        self.max_clients = max_clients
        self.max_devices = max_devices
        self.max_envelope = max_envelope
        self.daily_quota_mib = daily_quota_mib


class SlugRegistered:
    __slots__ = ('code', 'slug')

    def __init__(self, code, slug):
        self.code = code
        self.slug = slug


class LinkFailed:
    """The relay link must be closed and redialed (relay ERROR, malformed relay message, or replaced)."""
    __slots__ = ('code',)

    def __init__(self, code):
        self.code = code


class PairingCompleted:
    __slots__ = ('conn_id', 'device')

    def __init__(self, conn_id, device):
        self.conn_id = conn_id
        self.device = device


class PairingConfirmationRequested:
    """A device proved it holds the QR code; show its name and code and ask the user to confirm or reject."""
    __slots__ = ('attempt_id', 'conn_id', 'device_id', 'device_name', 'verification_code', 'expires_at')

    def __init__(self, attempt_id, conn_id, device_id, device_name, verification_code, expires_at):
        self.attempt_id = attempt_id
        self.conn_id = conn_id
        self.device_id = device_id
        self.device_name = device_name
        self.verification_code = verification_code      # int 0..999999
        self.expires_at = expires_at

    @property
    def display_code(self):
        return format_verification_code(self.verification_code)


class PairingConfirmationEnded:
    """A pending request went away unconfirmed (rejected, timed out, superseded, cancelled, or the device left)."""
    __slots__ = ('attempt_id', 'conn_id', 'code')

    def __init__(self, attempt_id, conn_id, code):
        self.attempt_id = attempt_id
        self.conn_id = conn_id
        self.code = code


class SessionOpened:
    __slots__ = ('conn_id', 'device_id', 'version')

    def __init__(self, conn_id, device_id, version=1):
        self.conn_id = conn_id
        self.device_id = device_id
        self.version = version


class ShareSessionOpened:
    __slots__ = ('conn_id', 'share_scope', 'version')

    def __init__(self, conn_id, share_scope, version=1):
        self.conn_id = conn_id
        self.share_scope = share_scope
        self.version = version


class RemoteRequest:
    """A request from an authenticated device or isolated share guest."""
    __slots__ = ('conn_id', 'device_id', 'share_scope', 'stream_id', 'method', 'path', 'headers', 'body_length', 'version')

    def __init__(self, conn_id, device_id, event, share_scope=None, version=1):
        self.conn_id = conn_id
        self.device_id = device_id
        self.share_scope = share_scope
        self.stream_id = event.stream_id
        self.method = event.method
        self.path = event.path
        self.headers = event.headers
        self.body_length = event.body_length
        self.version = version


class RemoteRequestData:
    __slots__ = ('conn_id', 'stream_id', 'data', 'end_stream')

    def __init__(self, conn_id, event):
        self.conn_id = conn_id
        self.stream_id = event.stream_id
        self.data = event.data
        self.end_stream = event.end_stream


class RemoteStreamCancelled:
    __slots__ = ('conn_id', 'stream_id', 'code')

    def __init__(self, conn_id, stream_id, code):
        self.conn_id = conn_id
        self.stream_id = stream_id
        self.code = code


class ConnectionEnded:
    """A client connection is gone. ``device_id`` is None for unpaired attempts and share guests."""
    __slots__ = ('conn_id', 'device_id', 'code', 'by_peer', 'share_id')

    def __init__(self, conn_id, device_id, code, by_peer, share_id=None):
        self.conn_id = conn_id
        self.device_id = device_id
        self.code = code
        self.by_peer = by_peer
        self.share_id = share_id


class _Conn:
    __slots__ = ('id', 'phase', 'phase_started', 'pairing', 'pin_unlock', 'pin_attempt_active', 'handshake',
                 'share_auth', 'share_scope', 'session', 'device_id', 'version', 'ready_sent', 'attempt',
                 'paired_device')

    def __init__(self, conn_id, now):
        self.id = conn_id
        self.phase = 'new'
        self.phase_started = now
        self.pairing = None
        self.pin_unlock = None
        self.pin_attempt_active = False
        self.handshake = None
        self.share_auth = None
        self.share_scope = None
        self.session = None
        self.device_id = None
        self.version = None
        self.ready_sent = False
        self.attempt = None          # the PairingConfirmationRequested while awaiting the user
        self.paired_device = None


class AgentConnector:
    def __init__(self, identity, registry, relay_host, agent_name, randomness=None, versions=SUPPORTED_VERSIONS,
                 max_devices=DEFAULT_MAX_DEVICES, session_options=None, require_confirmation=True,
                 confirmation_timeout=CONFIRMATION_TIMEOUT_SECONDS, custom_slug='', access_pin='',
                 share_store=None, wall_clock=time.time):
        """``require_confirmation=False`` pairs anyone holding the QR code without asking the user. It exists only
        for tests and future headless setups; the specification (5.8) explains why it must stay on otherwise."""
        if not 1 <= confirmation_timeout <= MAX_CONFIRMATION_TIMEOUT_SECONDS:
            raise ValueError('confirmation timeout out of range')
        self.identity = identity
        self.agent_id = agent_id_for(identity.public_raw)
        self.registry = registry
        self.share_store = share_store
        self._wall_clock = wall_clock
        self.relay_host = envelope.normalize_relay_host(relay_host)
        self.agent_name = agent_name
        self.custom_slug = envelope.normalize_slug(custom_slug) if custom_slug else ''
        self.access_pin = access_pin or ''
        self._randomness = randomness or SystemRandomness()
        self._versions = versions
        self.max_devices = max_devices
        self._session_options = dict(session_options or {})
        self._offer = None
        self._out = []
        self._events = []
        self._conns = {}
        self._last_data_conn = None
        self.broker_enabled = False
        self.link_state = 'closed'
        self.require_confirmation = require_confirmation
        self.confirmation_timeout = confirmation_timeout
        self._link_last_sent = None
        self._link_sent_since_tick = False
        self._link_pings = 0
        self._pin_failures = 0
        self._pin_locked_until = 0.0

    # ----- relay link -----------------------------------------------------------------------------------------

    def link_opened(self):
        """A new WebSocket to the relay is open; wait for its CHALLENGE."""
        self._drop_all(ErrorCode.SHUTDOWN, by_peer=True)
        self._out = []
        self.broker_enabled = False
        self.link_state = 'awaiting_challenge'

    def link_closed(self):
        if self.broker_enabled:
            self._events.append(BrokerReady(False))
        self._drop_all(ErrorCode.SHUTDOWN, by_peer=True)
        self._out = []
        self.broker_enabled = False
        self.link_state = 'closed'
        return self._take_events()

    def _drop_all(self, code, by_peer):
        for conn in list(self._conns.values()):
            self._forget_pairing(conn, code)
            share_id = conn.share_scope.share_id if conn.share_scope is not None else None
            self._events.append(ConnectionEnded(conn.id, conn.device_id, code, by_peer, share_id=share_id))
        self._conns = {}
        self._last_data_conn = None

    def _forget_pairing(self, conn, code, now=None):
        """However a connection ends: give back its attempt slot and retire its pending confirmation request."""
        if conn.pin_attempt_active:
            conn.pin_attempt_active = False
            conn.pin_unlock = None
            if now is not None and code != ErrorCode.SHUTDOWN:
                self._record_pin_failure(now)
        if conn.pairing is not None:
            conn.pairing.offer.attempts -= 1
            conn.pairing = None
        if conn.attempt is not None:
            self._events.append(PairingConfirmationEnded(conn.attempt.attempt_id, conn.id, code))
            conn.attempt = None

    def _record_pin_failure(self, now):
        self._pin_failures += 1
        if self._pin_failures >= MAX_PIN_FAILURES:
            self._pin_failures = 0
            self._pin_locked_until = now + PIN_LOCKOUT_SECONDS

    def _link_failure(self, code):
        self.broker_enabled = False
        self.link_state = 'failed'
        self._drop_all(code, by_peer=True)
        self._events.append(LinkFailed(code))

    def receive(self, data, now):
        """Process one message from the relay and return the resulting events."""
        try:
            message = envelope.parse_envelope(data)
        except RelayProtocolError as exc:
            self._link_failure(exc.code)
            return self._take_events()
        kind = message.type
        if kind == EnvelopeType.CHALLENGE and self.link_state == 'awaiting_challenge':
            self._out.append(envelope.sign_relay_auth(self.identity, self.relay_host, message.nonce))
            self.link_state = 'authenticating'
        elif kind == EnvelopeType.AGENT_READY and self.link_state == 'authenticating':
            if not crypto.ct_equal(message.agent_id, self.agent_id):
                self._link_failure(ErrorCode.AGENT_AUTH_FAILED)
            else:
                self.link_state = 'ready'
                self._link_last_sent = now
                self._link_sent_since_tick = False
                if message.max_devices:   # 0: the relay announces no device limit
                    self.max_devices = min(self.max_devices, message.max_devices)
                if self.custom_slug:
                    self._out.append(envelope.encode_agent_slug(self.custom_slug))
                self._events.append(RelayReady(message.max_clients, message.max_devices, message.max_envelope,
                                               message.daily_quota_mib))
        elif kind == EnvelopeType.AGENT_SLUG_ACK and self.link_state == 'ready':
            self._events.append(SlugRegistered(message.code, message.slug))
        elif kind == EnvelopeType.ERROR:
            self._link_failure(message.code)
        elif kind == EnvelopeType.PING:
            self._out.append(envelope.encode_ping(EnvelopeType.PONG, message.payload))
        elif kind == EnvelopeType.PONG:
            pass
        elif self.link_state != 'ready':
            self._link_failure(ErrorCode.UNEXPECTED_MESSAGE)
        elif kind == EnvelopeType.BROKER_CAP:
            self.broker_enabled = bool(message.flags & 1)
            self._events.append(BrokerReady(self.broker_enabled, message.max_object_bytes,
                                            message.max_agent_cache_bytes))
        elif kind in (EnvelopeType.BROKER_DEMAND, EnvelopeType.BROKER_PULL):
            if not self.broker_enabled:
                self._link_failure(ErrorCode.UNEXPECTED_MESSAGE)
            elif kind == EnvelopeType.BROKER_DEMAND:
                self._events.append(BrokerDemandChanged(message.channel_id, message.subscriber_count,
                                                        message.topic_ids))
            else:
                self._events.append(BrokerPullRequested(message.channel_id, message.topic_id))
        elif kind == EnvelopeType.CONN_OPEN:
            if message.conn_id in self._conns:
                self._link_failure(ErrorCode.PROTOCOL_ERROR)
            else:
                self._conns[message.conn_id] = _Conn(message.conn_id, now)
        elif kind == EnvelopeType.CONN_CLOSED:
            conn = self._conns.pop(message.conn_id, None)
            if conn is not None:
                self._forget_pairing(conn, message.code, now=now)
                share_id = conn.share_scope.share_id if conn.share_scope is not None else None
                self._events.append(ConnectionEnded(conn.id, conn.device_id, message.code, True, share_id=share_id))
        elif kind == EnvelopeType.DATA:
            conn = self._conns.get(message.conn_id)
            if conn is not None:   # data racing our own CONN_CLOSE is dropped
                self._on_inner(conn, message.payload, now)
        else:
            self._link_failure(ErrorCode.UNEXPECTED_MESSAGE)
        return self._take_events()

    def _take_events(self):
        events, self._events = self._events, []
        return events

    def has_pending_data(self):
        return bool(self._out) or any(conn.session is not None and conn.session.has_pending_frames()
                                      for conn in self._conns.values())

    def data_to_send(self, max_data_per_conn=None, *, max_data_frames=None):
        """Drain relay and session control frames, then share the DATA budget across connections."""
        for conn in list(self._conns.values()):
            self._flush(conn, max_data_frames=0)
        if max_data_per_conn != 0 and max_data_frames != 0:
            conns = list(self._conns.values())
            if max_data_frames is not None:
                # Resume after the last served connection if the shared budget ran out.
                for index, conn in enumerate(conns):
                    if conn.id == self._last_data_conn:
                        conns = conns[index + 1:] + conns[:index + 1]
                        break
            for conn in conns:
                limit = max_data_per_conn
                if max_data_frames is not None:
                    limit = max_data_frames if limit is None else min(limit, max_data_frames)
                sent = self._flush(conn, max_data_frames=limit)
                if sent and max_data_frames is not None:
                    self._last_data_conn = conn.id
                    max_data_frames -= sent
                    if max_data_frames == 0:
                        break
        out, self._out = self._out, []
        if out:
            self._link_sent_since_tick = True
        return out

    def _flush(self, conn, max_data_frames=None):
        session = conn.session
        if session is None:
            return 0
        records = session.data_to_send(max_data_frames=max_data_frames)
        for record in records:
            self._out.append(envelope.encode_data(conn.id, record))
        if session.state == 'closed' and conn.id in self._conns:
            self._end(conn, session.close_code, by_peer=False)
        return len(records)

    def _send_inner(self, conn, payload):
        self._out.append(envelope.encode_data(conn.id, payload))

    def _mark_ready(self, conn):
        """CONN_READY: the peer is authenticated, so the relay lifts its handshake timer. Sent once per connection."""
        if not conn.ready_sent:
            conn.ready_sent = True
            self._out.append(envelope.encode_conn(EnvelopeType.CONN_READY, conn.id))

    def _end(self, conn, code, by_peer, now=None):
        """Forget a connection and, unless the peer already left, ask the relay to drop it."""
        if self._conns.pop(conn.id, None) is None:
            return
        self._forget_pairing(conn, code, now=now)
        if conn.session is not None:
            conn.session.close(code)
            for record in conn.session.data_to_send():
                self._out.append(envelope.encode_data(conn.id, record))
        if not by_peer:
            self._out.append(envelope.encode_conn(EnvelopeType.CONN_CLOSE, conn.id, code))
        share_id = conn.share_scope.share_id if conn.share_scope is not None else None
        self._events.append(ConnectionEnded(conn.id, conn.device_id, code, by_peer, share_id=share_id))

    def _abort(self, conn, code, now=None):
        """End a connection with ``code``: an encrypted CLOSE in a session, an encrypted PAIR_DONE once a pairing is
        authenticated, otherwise a plaintext ALERT."""
        if conn.session is None:
            if conn.pairing is not None and conn.pairing.authenticated:
                self._send_inner(conn, conn.pairing.done(code, self.agent_name))
            elif conn.pin_unlock is not None and conn.pin_unlock.authenticated:
                self._send_inner(conn, conn.pin_unlock.done(code))
            else:
                self._send_inner(conn, encode_alert(code, conn.version or 1))
        self._end(conn, code, by_peer=False, now=now)

    # ----- end-to-end messages --------------------------------------------------------------------------------

    def _on_inner(self, conn, payload, now):
        try:
            _, kind = peek_type(payload)
            if kind == InnerType.ALERT:
                self._end(conn, parse_alert(payload), by_peer=False)
            elif conn.phase == 'session':
                if kind != InnerType.RECORD:
                    raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected a record')
                self._on_session_events(conn, conn.session.receive(payload, now))
            elif conn.phase == 'new' and kind == InnerType.PAIR_HELLO:
                self._start_pairing(conn, payload, now)
            elif conn.phase == 'new' and kind == InnerType.PIN_HELLO:
                self._start_pin_unlock(conn, payload, now)
            elif conn.phase == 'new' and kind == InnerType.SHARE_HELLO:
                self._start_share_auth(conn, payload, now)
            elif conn.phase in ('new', 'paired') and kind == InnerType.HELLO:
                conn.handshake = AgentHandshake(self.identity, self._randomness, self._versions)
                reply = conn.handshake.receive_hello(payload)
                conn.version = conn.handshake.version
                conn.phase, conn.phase_started = 'handshake', now
                self._send_inner(conn, reply)
            elif conn.phase == 'pairing' and kind == InnerType.PAIR_AUTH:
                self._finish_pairing(conn, payload, now)
            elif conn.phase == 'pin_unlock' and kind == InnerType.PIN_AUTH:
                self._finish_pin_unlock(conn, payload, now)
            elif conn.phase == 'share_auth' and kind == InnerType.SHARE_AUTH:
                self._finish_share_auth(conn, payload, now)
            elif conn.phase == 'handshake' and kind == InnerType.AUTH:
                self._finish_handshake(conn, payload, now)
            else:
                raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'message not valid in this phase')
        except RelayProtocolError as exc:
            if conn.phase == 'pairing' and conn.pairing is not None and not conn.pairing.authenticated \
                    and exc.code != ErrorCode.PAIRING_INVALID:
                conn.pairing.offer.failures += 1
            self._abort(conn, exc.code, now=now)

    def _evict_inactive_device_if_needed(self):
        if self.registry.count() < self.max_devices:
            return
        active_ids = {c.device_id for c in self._conns.values() if c.device_id is not None}
        candidates = [
            rec for rec in self.registry.list()
            if bytes(rec.device_id) not in active_ids
        ]
        if not candidates:
            raise RelayProtocolError(ErrorCode.DEVICE_LIMIT, 'too many active devices')
        candidates.sort(key=lambda r: (r.last_seen if r.last_seen is not None else r.paired_at, r.paired_at))
        self.registry.remove(candidates[0].device_id)

    def _start_pin_unlock(self, conn, payload, now):
        if not self.custom_slug or not self.access_pin:
            raise RelayProtocolError(ErrorCode.PIN_INVALID, 'PIN access not configured')
        if now < self._pin_locked_until:
            raise RelayProtocolError(ErrorCode.PIN_LOCKED, 'too many failed PIN attempts')
        flow = AgentPinUnlock(self.identity, self.custom_slug, self.access_pin, self.agent_name, self._randomness)
        conn.pin_attempt_active = True
        reply = flow.receive_hello(payload)
        conn.pin_unlock = flow
        conn.version = 1
        conn.phase, conn.phase_started = 'pin_unlock', now
        self._send_inner(conn, reply)

    def _finish_pin_unlock(self, conn, payload, now):
        if now < self._pin_locked_until:
            raise RelayProtocolError(ErrorCode.PIN_LOCKED, 'too many failed PIN attempts')
        device = conn.pin_unlock.receive_auth(payload)
        self._evict_inactive_device_if_needed()
        conn.pin_attempt_active = False
        self._pin_failures = 0
        self._pin_locked_until = 0.0
        record = DeviceRecord(device.device_id, device.public_raw, device.name, now)
        self.registry.add(record)
        self._send_inner(conn, conn.pin_unlock.done(ErrorCode.OK))
        conn.pin_unlock = None
        self._mark_ready(conn)
        conn.phase, conn.phase_started = 'paired', now
        self._events.append(PairingCompleted(conn.id, record))

    def _start_pairing(self, conn, payload, now):
        offer = self._offer
        hello = parse_hello(payload, InnerType.PAIR_HELLO)
        if offer is None or not offer.usable(now) or not crypto.ct_equal(hello.pairing_id, offer.pairing_id) \
                or offer.attempts >= MAX_PAIRING_ATTEMPTS:
            raise RelayProtocolError(ErrorCode.PAIRING_INVALID, 'pairing offer unknown, expired or used')
        if self.registry.count() >= self.max_devices:
            raise RelayProtocolError(ErrorCode.DEVICE_LIMIT, 'too many paired devices')
        pairing = AgentPairing(self.identity, offer, self._randomness, self._versions)
        reply = pairing.receive_hello(payload)
        offer.attempts += 1
        conn.pairing = pairing
        conn.version = pairing.version
        conn.phase, conn.phase_started = 'pairing', now
        self._send_inner(conn, reply)

    def _finish_pairing(self, conn, payload, now):
        pairing = conn.pairing
        device = pairing.receive_auth(payload)
        if not pairing.offer.usable(now):
            raise RelayProtocolError(ErrorCode.PAIRING_INVALID, 'pairing offer expired or used')
        if self.registry.count() >= self.max_devices:
            raise RelayProtocolError(ErrorCode.DEVICE_LIMIT, 'too many paired devices')
        conn.paired_device = device
        if not self.require_confirmation:
            self._complete_pairing(conn, now)
            return
        conn.attempt = PairingConfirmationRequested(os.urandom(8).hex(), conn.id, device.device_id, device.name,
                                                    device.verification_code, now + self.confirmation_timeout)
        conn.phase, conn.phase_started = 'awaiting_confirmation', now
        self._send_inner(conn, pairing.wait(self.confirmation_timeout))
        self._mark_ready(conn)
        self._events.append(conn.attempt)

    def _complete_pairing(self, conn, now):
        """Register the device, burn the offer, answer PAIR_DONE(ok) and end every other attempt on that offer."""
        pairing = conn.pairing
        offer = pairing.offer
        device = conn.paired_device
        offer.consumed = True
        if self._offer is offer:
            self._offer = None
        record = DeviceRecord(device.device_id, device.public_raw, device.name, now)
        self.registry.add(record)
        self._send_inner(conn, pairing.done(ErrorCode.OK, self.agent_name))
        conn.attempt = None
        self._forget_pairing(conn, ErrorCode.OK)
        conn.phase, conn.phase_started = 'paired', now
        self._events.append(PairingCompleted(conn.id, record))
        self._retire_attempts(offer, ErrorCode.PAIRING_SUPERSEDED)

    def _retire_attempts(self, offer, code):
        for other in list(self._conns.values()):
            if other.pairing is not None and other.pairing.offer is offer:
                self._abort(other, code)

    def _finish_handshake(self, conn, payload, now):
        result = conn.handshake.receive_auth(payload)
        conn.handshake = None
        options = dict(self._session_options)
        conn.session = SecureSession('agent', result.keys, result.version, now, **options)
        conn.device_id = result.device_id
        record = self.registry.get(result.device_id)
        if record is None or not crypto.ct_equal(record.public_key, result.device_public):
            # Authenticated rejection: the device proved its key, the agent no longer knows it (revoked or never paired).
            conn.device_id = None
            self._end(conn, ErrorCode.DEVICE_NOT_RECOGNIZED, by_peer=False)
            return
        record.last_seen = now
        conn.session.accept(self.agent_name, now * 1000)
        conn.phase, conn.phase_started = 'session', now
        self._flush(conn)
        self._mark_ready(conn)
        self._events.append(SessionOpened(conn.id, conn.device_id, conn.session.version))

    def _start_share_auth(self, conn, payload, now):
        if self.share_store is None:
            raise RelayProtocolError(ErrorCode.SHARE_INVALID, 'session sharing not available')
        hello = parse_hello(payload, InnerType.SHARE_HELLO)
        record, err_code = self.share_store.get_active(hello.pairing_id, now=self._wall_clock())
        if err_code is not None or record is None:
            raise RelayProtocolError(err_code or ErrorCode.SHARE_INVALID, 'share unavailable')
        flow = AgentShareAuth(self.identity, record, self._randomness, self._versions)
        reply = flow.receive_hello(payload)
        conn.share_auth = flow
        conn.version = flow.version
        conn.phase, conn.phase_started = 'share_auth', now
        self._send_inner(conn, reply)

    def _finish_share_auth(self, conn, payload, now):
        flow = conn.share_auth
        conn.share_auth = None
        if flow is None or self.share_store is None:
            raise RelayProtocolError(ErrorCode.SHARE_INVALID, 'share auth missing')
        result = flow.receive_auth(payload)
        wall_now = self._wall_clock()
        record, err_code = self.share_store.get_active(flow.record.share_id, now=wall_now)
        if err_code is not None or record is None:
            raise RelayProtocolError(err_code or ErrorCode.SHARE_INVALID, 'share unavailable')
        if record.has_passcode:
            ok, locked = self.share_store.verify_passcode(record.share_id, result.passcode, now=wall_now)
            if not ok:
                raise RelayProtocolError(
                    ErrorCode.PIN_LOCKED if locked else ErrorCode.PIN_INVALID,
                    'invalid share passcode',
                )
        options = dict(self._session_options)
        conn.session = SecureSession('agent', result.keys, result.version, now, **options)
        conn.share_scope = ShareScope(
            record.share_id,
            record.session_id,
            record.mode,
            record.tool_policy,
            result.nickname,
            record.expires_at,
        )
        self.share_store.touch(record.share_id, count_access=True)
        conn.session.accept(self.agent_name, now * 1000)
        conn.phase, conn.phase_started = 'session', now
        self._flush(conn)
        self._mark_ready(conn)
        self._events.append(ShareSessionOpened(conn.id, conn.share_scope, conn.session.version))

    def _on_session_events(self, conn, events):
        for event in events:
            if isinstance(event, RequestReceived):
                self._events.append(RemoteRequest(
                    conn.id, conn.device_id, event, share_scope=conn.share_scope, version=conn.version,
                ))
            elif isinstance(event, DataReceived):
                self._events.append(RemoteRequestData(conn.id, event))
            elif isinstance(event, StreamCancelled):
                self._events.append(RemoteStreamCancelled(conn.id, event.stream_id, event.code))
            elif isinstance(event, SessionClosed):
                # by_peer: the device sent an encrypted CLOSE and closes its own link, after which the relay
                # reports CONN_CLOSED (ignored for a forgotten conn_id); no CONN_CLOSE is needed from us.
                self._end(conn, event.code, by_peer=event.by_peer)

    # ----- pairing and devices --------------------------------------------------------------------------------

    def create_pairing(self, now):
        """Start a new pairing offer. Any earlier offer stops working, so only the QR on screen is valid; attempts
        still running or awaiting confirmation on the old offer end with ``pairing_invalid``."""
        self.cancel_pairing()
        self._offer = PairingOffer.create(self.agent_id, now, self._randomness)
        return self._offer

    def cancel_pairing(self):
        offer, self._offer = self._offer, None
        if offer is not None:
            self._retire_attempts(offer, ErrorCode.PAIRING_INVALID)

    def pending_pairings(self):
        """Requests awaiting the user, oldest first (several devices may have scanned the same QR code)."""
        return sorted((conn.attempt for conn in self._conns.values() if conn.attempt is not None),
                      key=lambda attempt: attempt.expires_at)

    def _awaiting(self, attempt_id):
        wanted = str(attempt_id).encode('utf-8')
        for conn in self._conns.values():
            if conn.attempt is not None and crypto.ct_equal(conn.attempt.attempt_id.encode('ascii'), wanted):
                return conn
        return None

    def confirm_pairing(self, attempt_id, now):
        """The user confirmed (on this computer or on an already paired device). Returns True when the device was
        registered; False when the request is gone or can no longer succeed (it then ends with the reason)."""
        conn = self._awaiting(attempt_id)
        if conn is None:
            return False
        if conn.pairing.offer.consumed:
            self._abort(conn, ErrorCode.PAIRING_SUPERSEDED)
            return False
        if self.registry.count() >= self.max_devices:
            self._abort(conn, ErrorCode.DEVICE_LIMIT)
            return False
        self._complete_pairing(conn, now)
        return True

    def reject_pairing(self, attempt_id):
        """The user rejected the request. Counts as a failed attempt on the offer (three end the QR code)."""
        conn = self._awaiting(attempt_id)
        if conn is None:
            return False
        conn.pairing.offer.failures += 1
        self._abort(conn, ErrorCode.PAIRING_REJECTED)
        return True

    def revoke_device(self, device_id):
        """Delete the device and close its live sessions at once. Returns True when a record was removed."""
        removed = self.registry.remove(device_id)
        for conn in list(self._conns.values()):
            if conn.device_id is not None and crypto.ct_equal(conn.device_id, device_id):
                self._end(conn, ErrorCode.REVOKED, by_peer=False)
        return removed

    def revoke_share(self, share_id):
        """Revoke a share link and immediately close every live guest connection using it."""
        raw_id = decode_share_id(share_id)
        revoked = self.share_store.revoke(raw_id) if self.share_store is not None else False
        for conn in list(self._conns.values()):
            if conn.share_scope is not None and crypto.ct_equal(conn.share_scope.share_id, raw_id):
                self._end(conn, ErrorCode.REVOKED, by_peer=False)
        return revoked

    # ----- application side -----------------------------------------------------------------------------------

    def _session(self, conn_id):
        conn = self._conns.get(conn_id)
        if conn is None or conn.session is None or not conn.session.is_open:
            return None
        return conn.session

    def session_version(self, conn_id):
        session = self._session(conn_id)
        return session.version if session else None

    def active_owner_conn_ids(self):
        return tuple(c.id for c in self._conns.values()
                     if c.share_scope is None and c.device_id is not None and self._session(c.id))

    def active_share_conn_ids(self, share_id=None):
        return tuple(c.id for c in self._conns.values() if c.share_scope is not None
                     and (share_id is None or c.share_scope.share_id == share_id) and self._session(c.id))

    def grant_broker_channel(self, conn_id, channel_id, flags=BrokerGrantFlags.READ):
        if not self.broker_enabled or (self.session_version(conn_id) or 0) < 3:
            return False
        self._out.append(envelope.encode_broker_grant(conn_id, channel_id, flags))
        return True

    def send_channel_key(self, conn_id, scope, channel_id, key_epoch, channel_key, flags=BrokerGrantFlags.READ):
        session = self._session(conn_id)
        if not self.broker_enabled or session is None or session.version < 3:
            return False
        session.send_channel_key(scope, channel_id, key_epoch, channel_key, flags)
        return True

    def send_broker_pub(self, channel_id, topic_id, seq, key_epoch, kind, blob):
        from .broker_crypto import split_broker_chunks
        if not self.broker_enabled or self.link_state != 'ready':
            return False
        chunks = split_broker_chunks(blob)
        self._out.extend(envelope.encode_broker_pub(channel_id, topic_id, seq, key_epoch, kind, idx,
                                                   len(chunks), chunk) for idx, chunk in enumerate(chunks))
        return True

    def send_broker_purge(self, channel_id, topic_id=bytes(16)):
        if not self.broker_enabled:
            return False
        self._out.append(envelope.encode_broker_purge(channel_id, topic_id))
        return True

    def send_broker_pull_err(self, channel_id, topic_id, code):
        if not self.broker_enabled:
            return False
        self._out.append(envelope.encode_broker_pull_err(channel_id, topic_id, code))
        return True

    def respond(self, conn_id, stream_id, status, headers=(), end_stream=False):
        session = self._session(conn_id)
        if session is None:
            return False
        session.send_response(stream_id, status, headers, end_stream)
        return True

    def send_body(self, conn_id, stream_id, data, end_stream=False):
        session = self._session(conn_id)
        if session is None:
            return False
        session.send_data(stream_id, data, end_stream)
        return True

    def set_stream_priority(self, conn_id, stream_id, priority):
        session = self._session(conn_id)
        if session is None:
            return False
        return session.set_stream_priority(stream_id, priority)

    def cancel_stream(self, conn_id, stream_id, code=ErrorCode.CANCELLED):
        session = self._session(conn_id)
        if session is not None:
            session.cancel(stream_id, code)

    def ack(self, conn_id, stream_id, size):
        session = self._session(conn_id)
        if session is not None:
            session.ack(stream_id, size)

    def pending_bytes(self, conn_id, stream_id=None):
        session = self._session(conn_id)
        return session.pending_bytes(stream_id) if session else 0

    def device_of(self, conn_id):
        conn = self._conns.get(conn_id)
        return conn.device_id if conn and conn.phase == 'session' else None

    def tick(self, now):
        """Timers: phase timeouts, confirmation deadlines, share expiry, session heartbeats and keepalive."""
        wall_now = self._wall_clock()
        for conn in list(self._conns.values()):
            if conn.phase == 'session':
                if conn.share_scope is not None:
                    if conn.share_scope.expires_at is not None and wall_now >= conn.share_scope.expires_at:
                        self._end(conn, ErrorCode.SHARE_EXPIRED, by_peer=False)
                        continue
                    if self.share_store is not None:
                        _, err_code = self.share_store.get_active(conn.share_scope.share_id, now=wall_now)
                        if err_code in (ErrorCode.SHARE_INVALID, ErrorCode.SHARE_EXPIRED):
                            self._end(
                                conn,
                                ErrorCode.SHARE_EXPIRED if err_code == ErrorCode.SHARE_EXPIRED else ErrorCode.REVOKED,
                                by_peer=False,
                            )
                            continue
                self._on_session_events(conn, conn.session.tick(now))
            elif conn.phase == 'awaiting_confirmation':
                if now >= conn.attempt.expires_at:
                    self._abort(conn, ErrorCode.PAIRING_UNCONFIRMED, now=now)
            elif now - conn.phase_started >= HANDSHAKE_TIMEOUT_SECONDS:
                self._abort(conn, ErrorCode.TIMEOUT, now=now)
        # An expired offer accepts no new attempts; attempts already awaiting confirmation keep their own deadline.
        if self._offer is not None and not self._offer.usable(now):
            self._offer = None
        if self.link_state == 'ready':
            if self._link_sent_since_tick:
                self._link_last_sent = now
                self._link_sent_since_tick = False
            if now - self._link_last_sent >= AGENT_LINK_PING_SECONDS:
                self._link_pings += 1
                self._out.append(envelope.encode_ping(EnvelopeType.PING, struct.pack('>Q', self._link_pings)))
                self._link_last_sent = now
        return self._take_events()
