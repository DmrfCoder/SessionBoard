"""The relay-visible outer envelope (section 9 of the specification) and the agent's signed relay challenge.

The relay parses only these messages. Inner payloads are opaque bytes to it. The relay vendors this module
together with its import closure, so it imports only small modules (ids, sig, wire), never crypto or schedule.
"""

import re

from .constants import (ENVELOPE_VERSION, EnvelopeType, ErrorCode, ID_SIZE, MAX_ENVELOPE_SIZE, MAX_SLUG_BYTES,
                        MIN_SLUG_BYTES, NONCE_SIZE, PING_SIZE, PUBLIC_KEY_SIZE, RELAY_AUTH_LABEL, RESERVED_SLUGS,
                        SIGNATURE_SIZE)
from .errors import RelayProtocolError
from .ids import agent_id_for
from .sig import ecdsa_verify
from .wire import Reader, u8, u16, u32

_HOST = re.compile(r'[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?')
_SLUG = re.compile(r'[a-z0-9][a-z0-9_-]{1,31}')


def normalize_slug(slug):
    """Validate and canonicalize a custom access slug (2..32 lowercase ASCII [a-z0-9_-], non-reserved)."""
    if not isinstance(slug, str):
        raise ValueError('专属路径后缀必须是字符串')
    cleaned = slug.strip().lower()
    if not (MIN_SLUG_BYTES <= len(cleaned) <= MAX_SLUG_BYTES) or not _SLUG.fullmatch(cleaned):
        raise ValueError('专属路径后缀需为 2–32 位字母、数字、下划线或连字符，且以字母或数字开头')
    if cleaned in RESERVED_SLUGS:
        raise ValueError(f'「{cleaned}」为系统保留路径，请换一个专属名称')
    return cleaned


class Envelope:
    __slots__ = ('type', 'conn_id', 'payload', 'nonce', 'agent_public', 'signature', 'agent_id', 'code',
                 'max_clients', 'max_devices', 'max_envelope', 'daily_quota_mib', 'slug')

    def __init__(self, type_, **fields):
        self.type = type_
        for name in self.__slots__[1:]:
            setattr(self, name, fields.get(name))


def _head(type_):
    return bytes([ENVELOPE_VERSION, type_])


def encode_challenge(nonce):
    return _head(EnvelopeType.CHALLENGE) + bytes(nonce)


def encode_agent_auth(agent_public, signature):
    return _head(EnvelopeType.AGENT_AUTH) + bytes(agent_public) + bytes(signature)


def encode_agent_ready(agent_id, max_clients, max_devices, max_envelope, daily_quota_mib):
    return (_head(EnvelopeType.AGENT_READY) + bytes(agent_id) + u16(max_clients) + u16(max_devices)
            + u32(max_envelope) + u32(daily_quota_mib))


def encode_agent_slug(slug):
    raw = normalize_slug(slug).encode('ascii')
    return _head(EnvelopeType.AGENT_SLUG) + u8(len(raw)) + raw


def encode_agent_slug_ack(code, slug):
    raw = normalize_slug(slug).encode('ascii')
    return _head(EnvelopeType.AGENT_SLUG_ACK) + u16(code) + u8(len(raw)) + raw


def encode_conn(type_, conn_id, code=None):
    """CONN_OPEN / CONN_READY carry only the connection id; CONN_CLOSE / CONN_CLOSED add a close code."""
    body = u32(conn_id)
    if type_ in (EnvelopeType.CONN_CLOSE, EnvelopeType.CONN_CLOSED):
        body += u16(code)
    return _head(type_) + body


def encode_data(conn_id, payload):
    return _head(EnvelopeType.DATA) + u32(conn_id) + bytes(payload)


def encode_client_open(agent_id):
    return _head(EnvelopeType.CLIENT_OPEN) + bytes(agent_id)


def encode_client_open_slug(slug):
    raw = normalize_slug(slug).encode('ascii')
    return _head(EnvelopeType.CLIENT_OPEN_SLUG) + u8(len(raw)) + raw


def encode_client_opened():
    return _head(EnvelopeType.CLIENT_OPENED)


def encode_client_slug_opened(agent_id):
    return _head(EnvelopeType.CLIENT_SLUG_OPENED) + bytes(agent_id)


def encode_client_data(payload):
    return _head(EnvelopeType.CLIENT_DATA) + bytes(payload)


def encode_ping(type_, payload):
    if len(payload) != PING_SIZE:
        raise ValueError('ping payload size')
    return _head(type_) + bytes(payload)


def encode_error(code):
    return _head(EnvelopeType.ERROR) + u16(code)


def parse_envelope(data):
    if len(data) > MAX_ENVELOPE_SIZE:
        raise RelayProtocolError(ErrorCode.MESSAGE_TOO_LARGE, 'envelope too large')
    reader = Reader(data)
    if reader.u8() != ENVELOPE_VERSION:
        raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unknown envelope version')
    type_ = reader.u8()
    if type_ == EnvelopeType.CHALLENGE:
        envelope = Envelope(type_, nonce=reader.take(NONCE_SIZE))
    elif type_ == EnvelopeType.AGENT_AUTH:
        envelope = Envelope(type_, agent_public=reader.take(PUBLIC_KEY_SIZE), signature=reader.take(SIGNATURE_SIZE))
    elif type_ == EnvelopeType.AGENT_READY:
        envelope = Envelope(type_, agent_id=reader.take(ID_SIZE), max_clients=reader.u16(), max_devices=reader.u16(),
                            max_envelope=reader.u32(), daily_quota_mib=reader.u32())
    elif type_ == EnvelopeType.AGENT_SLUG:
        slen = reader.u8()
        raw_slug = reader.take(slen)
        try:
            slug = normalize_slug(raw_slug.decode('ascii'))
        except (UnicodeDecodeError, ValueError):
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid slug') from None
        envelope = Envelope(type_, slug=slug)
    elif type_ == EnvelopeType.AGENT_SLUG_ACK:
        code = reader.u16()
        slen = reader.u8()
        raw_slug = reader.take(slen)
        try:
            slug = normalize_slug(raw_slug.decode('ascii'))
        except (UnicodeDecodeError, ValueError):
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid slug') from None
        envelope = Envelope(type_, code=code, slug=slug)
    elif type_ in (EnvelopeType.CONN_OPEN, EnvelopeType.CONN_READY):
        envelope = Envelope(type_, conn_id=reader.u32())
    elif type_ in (EnvelopeType.CONN_CLOSE, EnvelopeType.CONN_CLOSED):
        envelope = Envelope(type_, conn_id=reader.u32(), code=reader.u16())
    elif type_ in (EnvelopeType.DATA, EnvelopeType.CLIENT_DATA):
        # The payload limit (MAX_INNER_MESSAGE_SIZE) is enforced per connection by the endpoints, so one
        # oversized client message ends that connection rather than the agent's whole relay link.
        conn_id = reader.u32() if type_ == EnvelopeType.DATA else None
        return Envelope(type_, conn_id=conn_id, payload=reader.rest())
    elif type_ in (EnvelopeType.PING, EnvelopeType.PONG):
        envelope = Envelope(type_, payload=reader.take(PING_SIZE))
    elif type_ == EnvelopeType.ERROR:
        envelope = Envelope(type_, code=reader.u16())
    elif type_ == EnvelopeType.CLIENT_OPEN:
        envelope = Envelope(type_, agent_id=reader.take(ID_SIZE))
    elif type_ == EnvelopeType.CLIENT_OPEN_SLUG:
        slen = reader.u8()
        raw_slug = reader.take(slen)
        try:
            slug = normalize_slug(raw_slug.decode('ascii'))
        except (UnicodeDecodeError, ValueError):
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid slug') from None
        envelope = Envelope(type_, slug=slug)
    elif type_ == EnvelopeType.CLIENT_OPENED:
        envelope = Envelope(type_)
    elif type_ == EnvelopeType.CLIENT_SLUG_OPENED:
        envelope = Envelope(type_, agent_id=reader.take(ID_SIZE))
    else:
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'unknown envelope type')
    reader.end()
    return envelope


def normalize_relay_host(host):
    """The relay authority as the agent dialed it (lowercase host, optional :port), bound into the signature."""
    host = host.lower()
    if not _HOST.fullmatch(host):
        raise ValueError('invalid relay host')
    return host


def relay_auth_message(relay_host, nonce, agent_id):
    host = normalize_relay_host(relay_host).encode('ascii')
    return RELAY_AUTH_LABEL + b'\x00' + u8(len(host)) + host + bytes(nonce) + bytes(agent_id)


def sign_relay_auth(identity, relay_host, nonce):
    """Agent side: answer a CHALLENGE with an AGENT_AUTH envelope."""
    if len(nonce) != NONCE_SIZE:
        raise ValueError('challenge nonce size')
    agent_id = agent_id_for(identity.public_raw)
    signature = identity.sign(relay_auth_message(relay_host, nonce, agent_id))
    return encode_agent_auth(identity.public_raw, signature)


def verify_relay_auth(relay_host, nonce, agent_public, signature):
    """Relay side: return the authenticated agent_id or raise AGENT_AUTH_FAILED. No registry is consulted."""
    try:
        agent_id = agent_id_for(agent_public)
        valid = ecdsa_verify(agent_public, signature, relay_auth_message(relay_host, nonce, agent_id))
    except RelayProtocolError:
        valid = False
    if not valid:
        raise RelayProtocolError(ErrorCode.AGENT_AUTH_FAILED, 'relay challenge signature invalid')
    return agent_id
