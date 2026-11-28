"""Encoding of the end-to-end pairing and handshake messages (sections 5 and 6 of the specification)."""

from .constants import (ErrorCode, FINISHED_SIZE, ID_SIZE, InnerType, MAX_INNER_MESSAGE_SIZE, NONCE_SIZE,
                        PAIRING_ID_SIZE, PROTOCOL_VERSION, PUBLIC_KEY_SIZE, SIGNATURE_SIZE, TAG_SIZE)
from .errors import RelayProtocolError
from .schedule import validate_versions
from .wire import Reader, u8, u16

# HELLO and PAIR_HELLO always start with this byte; replies and later messages carry the selected version.
HELLO_FRAMING = 1

REPLY_PLAINTEXT = {InnerType.PAIR_REPLY: PUBLIC_KEY_SIZE + SIGNATURE_SIZE + FINISHED_SIZE,
                   InnerType.SHARE_REPLY: PUBLIC_KEY_SIZE + 1 + SIGNATURE_SIZE + FINISHED_SIZE,
                   InnerType.HELLO_REPLY: SIGNATURE_SIZE + FINISHED_SIZE}
AUTH_PLAINTEXT = PUBLIC_KEY_SIZE + SIGNATURE_SIZE + FINISHED_SIZE


def peek_type(data):
    """Return (first byte, message type) after the size checks every inner message must pass."""
    if len(data) > MAX_INNER_MESSAGE_SIZE:
        raise RelayProtocolError(ErrorCode.MESSAGE_TOO_LARGE, 'inner message too large')
    if len(data) < 2:
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'inner message too short')
    return data[0], data[1]


def encode_versions(versions):
    versions = validate_versions(versions)
    return u8(len(versions)) + bytes(versions)


def read_versions(reader):
    return validate_versions(reader.take(reader.u8()))


class Hello:
    __slots__ = ('versions', 'agent_id', 'pairing_id', 'ephemeral', 'nonce')

    def __init__(self, versions, agent_id, pairing_id, ephemeral, nonce):
        self.versions = versions
        self.agent_id = agent_id
        self.pairing_id = pairing_id
        self.ephemeral = ephemeral
        self.nonce = nonce


def encode_hello(kind, versions, agent_id, ephemeral, nonce, pairing_id=None):
    """kind is InnerType.PAIR_HELLO, InnerType.SHARE_HELLO (carry 16-byte handle) or InnerType.HELLO."""
    body = encode_versions(versions) + bytes(agent_id)
    if kind in (InnerType.PAIR_HELLO, InnerType.SHARE_HELLO):
        body += bytes(pairing_id)
    return bytes([HELLO_FRAMING, kind]) + body + bytes(ephemeral) + bytes(nonce)


def parse_hello(data, kind):
    first, kind_seen = peek_type(data)
    if kind_seen != kind:
        raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected message type')
    if first != HELLO_FRAMING:
        raise RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unknown hello framing')
    reader = Reader(data)
    reader.take(2)
    versions = read_versions(reader)
    agent_id = reader.take(ID_SIZE)
    pairing_id = reader.take(PAIRING_ID_SIZE) if kind in (InnerType.PAIR_HELLO, InnerType.SHARE_HELLO) else None
    ephemeral = reader.take(PUBLIC_KEY_SIZE)
    nonce = reader.take(NONCE_SIZE)
    reader.end()
    return Hello(versions, agent_id, pairing_id, ephemeral, nonce)


class Reply:
    __slots__ = ('version', 'versions', 'ephemeral', 'nonce', 'prefix', 'ciphertext')

    def __init__(self, version, versions, ephemeral, nonce, prefix, ciphertext):
        self.version = version
        self.versions = versions
        self.ephemeral = ephemeral
        self.nonce = nonce
        self.prefix = prefix
        self.ciphertext = ciphertext


def encode_reply_prefix(kind, version, versions, ephemeral, nonce):
    return bytes([version, kind]) + encode_versions(versions) + bytes(ephemeral) + bytes(nonce)


def parse_reply(data, kind):
    version, kind_seen = peek_type(data)
    if kind_seen != kind:
        raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected message type')
    reader = Reader(data)
    reader.take(2)
    versions = read_versions(reader)
    ephemeral = reader.take(PUBLIC_KEY_SIZE)
    nonce = reader.take(NONCE_SIZE)
    prefix = data[:reader.offset]
    ciphertext = reader.take(REPLY_PLAINTEXT[kind] + TAG_SIZE)
    reader.end()
    return Reply(version, versions, ephemeral, nonce, prefix, ciphertext)


def header(version, kind):
    return bytes([version, kind])


def split_sealed(data, kind, version):
    """For AUTH, PAIR_AUTH and PAIR_DONE: return (2-byte header used as AAD, ciphertext)."""
    first, kind_seen = peek_type(data)
    if kind_seen != kind:
        raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected message type')
    if first != version:
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'version mismatch')
    if len(data) < 2 + TAG_SIZE:
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'ciphertext too short')
    return bytes(data[:2]), bytes(data[2:])


def encode_alert(code, version=PROTOCOL_VERSION):
    return bytes([version, InnerType.ALERT]) + u16(code)


def parse_alert(data):
    reader = Reader(data)
    reader.take(2)
    code = reader.u16()
    reader.end()
    return code
