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
from .wire import Reader, u8, u16, u32, u64
from .constants import (BROKER_CHANNEL_ID_SIZE, BROKER_TOPIC_ID_SIZE, MAX_BROKER_CHUNK_BYTES,
                        MAX_BROKER_DEMAND_TOPICS, BrokerKind, BrokerSubFlags, BrokerGrantFlags)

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
                 'max_clients', 'max_devices', 'max_envelope', 'daily_quota_mib', 'slug', 'flags',
                 'max_object_bytes', 'max_agent_cache_bytes', 'channel_id', 'topic_id', 'seq', 'key_epoch',
                 'kind', 'chunk_idx', 'chunk_cnt', 'subscriber_count', 'topic_ids', 'since_seq', 'latest_seq', 'status')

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
    elif type_ in _BROKER_TYPES:
        envelope = _parse_broker(type_, reader)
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


_BROKER_TYPES = frozenset((EnvelopeType.BROKER_CAP, EnvelopeType.BROKER_GRANT, EnvelopeType.BROKER_PUB,
                          EnvelopeType.BROKER_PURGE, EnvelopeType.BROKER_DEMAND, EnvelopeType.BROKER_PULL,
                          EnvelopeType.BROKER_PULL_ERR, EnvelopeType.CLIENT_BROKER_SUB,
                          EnvelopeType.CLIENT_BROKER_DATA, EnvelopeType.CLIENT_BROKER_SYNC))


def _broker_id(value, size=16):
    raw = bytes(value)
    if len(raw) != size:
        raise ValueError('broker identifier size')
    return raw


def _broker_flags(flags, allowed):
    if not flags or flags & ~allowed:
        raise ValueError('invalid broker flags')


def _broker_chunk(kind, chunk_idx, chunk_cnt, payload):
    if kind not in (BrokerKind.SNAPSHOT, BrokerKind.DELTA, BrokerKind.CACHE_OBJ):
        raise ValueError('invalid broker kind')
    if not 1 <= chunk_cnt <= 65535 or not 0 <= chunk_idx < chunk_cnt:
        raise ValueError('invalid broker chunk index/count')
    if len(payload) > MAX_BROKER_CHUNK_BYTES:
        raise ValueError('broker chunk too large')


def encode_broker_cap(flags, max_object_bytes, max_agent_cache_bytes):
    return _head(EnvelopeType.BROKER_CAP) + u32(flags) + u32(max_object_bytes) + u32(max_agent_cache_bytes)


def encode_broker_grant(conn_id, channel_id, flags=BrokerGrantFlags.READ):
    _broker_flags(flags, BrokerGrantFlags.READ | BrokerGrantFlags.REVOKE)
    if flags == (BrokerGrantFlags.READ | BrokerGrantFlags.REVOKE):
        raise ValueError('conflicting grant flags')
    return _head(EnvelopeType.BROKER_GRANT) + u32(conn_id) + _broker_id(channel_id) + u8(flags)


def encode_broker_pub(channel_id, topic_id, seq, key_epoch, kind, chunk_idx, chunk_cnt, payload,
                      type_=EnvelopeType.BROKER_PUB):
    if type_ not in (EnvelopeType.BROKER_PUB, EnvelopeType.CLIENT_BROKER_DATA):
        raise ValueError('invalid broker publication type')
    payload = bytes(payload)
    _broker_chunk(kind, chunk_idx, chunk_cnt, payload)
    out = (_head(type_) + _broker_id(channel_id) + _broker_id(topic_id) + u64(seq) + u64(key_epoch)
           + u8(kind) + u16(chunk_idx) + u16(chunk_cnt) + payload)
    if len(out) > MAX_ENVELOPE_SIZE:
        raise ValueError('envelope too large')
    return out


def encode_client_broker_data(channel_id, topic_id, seq, key_epoch, kind, chunk_idx, chunk_cnt, payload):
    return encode_broker_pub(channel_id, topic_id, seq, key_epoch, kind, chunk_idx, chunk_cnt, payload,
                             EnvelopeType.CLIENT_BROKER_DATA)


def _broker_topic_head(type_, channel_id, topic_id):
    return _head(type_) + _broker_id(channel_id) + _broker_id(topic_id)


def encode_broker_purge(channel_id, topic_id=bytes(16)):
    return _broker_topic_head(EnvelopeType.BROKER_PURGE, channel_id, topic_id)


def encode_broker_pull(channel_id, topic_id):
    return _broker_topic_head(EnvelopeType.BROKER_PULL, channel_id, topic_id)


def encode_broker_pull_err(channel_id, topic_id, code):
    return _broker_topic_head(EnvelopeType.BROKER_PULL_ERR, channel_id, topic_id) + u16(code)


def encode_broker_demand(channel_id, subscriber_count, topic_ids):
    topics = tuple(_broker_id(topic) for topic in topic_ids)
    if len(topics) > MAX_BROKER_DEMAND_TOPICS or len(set(topics)) != len(topics):
        raise ValueError('invalid broker demand topics')
    return (_head(EnvelopeType.BROKER_DEMAND) + _broker_id(channel_id) + u16(subscriber_count)
            + u16(len(topics)) + b''.join(topics))


def encode_client_broker_sub(channel_id, topic_id, since_seq=0, flags=BrokerSubFlags.SUBSCRIBE):
    _broker_flags(flags, BrokerSubFlags.SUBSCRIBE | BrokerSubFlags.UNSUBSCRIBE | BrokerSubFlags.FETCH_ONCE)
    if flags & BrokerSubFlags.UNSUBSCRIBE and flags != BrokerSubFlags.UNSUBSCRIBE:
        raise ValueError('conflicting subscription flags')
    return (_broker_topic_head(EnvelopeType.CLIENT_BROKER_SUB, channel_id, topic_id)
            + u64(since_seq) + u8(flags))


def encode_client_broker_sync(channel_id, topic_id, latest_seq, status):
    return (_broker_topic_head(EnvelopeType.CLIENT_BROKER_SYNC, channel_id, topic_id)
            + u64(latest_seq) + u16(status))


def _parse_broker(type_, reader):
    fields = {}
    try:
        if type_ == EnvelopeType.BROKER_CAP:
            fields.update(flags=reader.u32(), max_object_bytes=reader.u32(), max_agent_cache_bytes=reader.u32())
        elif type_ == EnvelopeType.BROKER_GRANT:
            fields.update(conn_id=reader.u32(), channel_id=reader.take(BROKER_CHANNEL_ID_SIZE), flags=reader.u8())
            _broker_flags(fields['flags'], BrokerGrantFlags.READ | BrokerGrantFlags.REVOKE)
            if fields['flags'] == 3:
                raise ValueError('conflicting grant flags')
        else:
            fields['channel_id'] = reader.take(BROKER_CHANNEL_ID_SIZE)
            if type_ == EnvelopeType.BROKER_DEMAND:
                fields['subscriber_count'] = reader.u16()
                count = reader.u16()
                if count > MAX_BROKER_DEMAND_TOPICS:
                    raise ValueError('too many broker demand topics')
                fields['topic_ids'] = tuple(reader.take(BROKER_TOPIC_ID_SIZE) for _ in range(count))
                if len(set(fields['topic_ids'])) != count:
                    raise ValueError('duplicate demand topic')
            else:
                fields['topic_id'] = reader.take(BROKER_TOPIC_ID_SIZE)
                if type_ in (EnvelopeType.BROKER_PUB, EnvelopeType.CLIENT_BROKER_DATA):
                    fields.update(seq=reader.u64(), key_epoch=reader.u64(), kind=reader.u8(),
                                  chunk_idx=reader.u16(), chunk_cnt=reader.u16(), payload=reader.rest())
                    _broker_chunk(fields['kind'], fields['chunk_idx'], fields['chunk_cnt'], fields['payload'])
                elif type_ == EnvelopeType.BROKER_PULL_ERR:
                    fields['code'] = reader.u16()
                elif type_ == EnvelopeType.CLIENT_BROKER_SUB:
                    fields.update(since_seq=reader.u64(), flags=reader.u8())
                    _broker_flags(fields['flags'], 7)
                    if fields['flags'] & BrokerSubFlags.UNSUBSCRIBE and fields['flags'] != BrokerSubFlags.UNSUBSCRIBE:
                        raise ValueError('conflicting subscription flags')
                elif type_ == EnvelopeType.CLIENT_BROKER_SYNC:
                    fields.update(latest_seq=reader.u64(), status=reader.u16())
    except ValueError as exc:
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, str(exc)) from None
    return Envelope(type_, **fields)
