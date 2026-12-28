"""Broker v1 content encryption. Imported only by endpoints, never by the relay."""
import gzip
import hashlib
import hmac
import io
import os

from . import crypto
from .constants import BrokerKind, ErrorCode, MAX_BROKER_CHUNK_BYTES, MAX_BROKER_OBJECT_BYTES
from .errors import RelayProtocolError
from .wire import u8, u64

MAX_BROKER_PLAINTEXT_BYTES = 32 * 1024 * 1024


class BrokerBlobTooLarge(ValueError):
    pass


_PREFIX = b'tatai-broker-v1'


def _fixed(value, size):
    raw = bytes(value)
    if len(raw) != size:
        raise ValueError('invalid broker identifier/key size')
    return raw


def owner_channel_id(agent_id):
    return hashlib.sha256(_PREFIX + b':owner:' + _fixed(agent_id, 32)).digest()[:16]


def share_channel_id(agent_id, share_id_bytes):
    return hashlib.sha256(_PREFIX + b':share:' + _fixed(agent_id, 32) + _fixed(share_id_bytes, 16)).digest()[:16]


def topic_id_for(channel_key, topic_name):
    return hmac.new(_fixed(channel_key, 32), _PREFIX + b':topic:' + topic_name.encode('utf-8'),
                    hashlib.sha256).digest()[:16]


def broker_aad(agent_id, channel_id, topic_id, key_epoch, seq, kind):
    if kind not in (BrokerKind.SNAPSHOT, BrokerKind.DELTA, BrokerKind.CACHE_OBJ):
        raise ValueError('invalid broker kind')
    return (_PREFIX + b'\x00' + _fixed(agent_id, 32) + _fixed(channel_id, 16) + _fixed(topic_id, 16)
            + u64(key_epoch) + u64(seq) + u8(kind))


def seal_broker_blob(channel_key, agent_id, channel_id, topic_id, key_epoch, seq, kind, body_bytes,
                     compress=True):
    body = bytes(body_bytes)
    if len(body) > MAX_BROKER_PLAINTEXT_BYTES:
        raise BrokerBlobTooLarge('broker plaintext too large')
    zipped = gzip.compress(body, compresslevel=1, mtime=0) if compress else body
    flag = 1 if compress and len(zipped) < len(body) else 0
    plain = bytes([flag]) + (zipped if flag else body)
    nonce = os.urandom(12)
    blob = nonce + crypto.aes_gcm_seal(_fixed(channel_key, 32), nonce, plain,
                                      broker_aad(agent_id, channel_id, topic_id, key_epoch, seq, kind))
    if len(blob) > MAX_BROKER_OBJECT_BYTES:
        raise BrokerBlobTooLarge('broker ciphertext too large')
    return blob


def open_broker_blob(channel_key, agent_id, channel_id, topic_id, key_epoch, seq, kind, blob):
    blob = bytes(blob)
    if not 29 <= len(blob) <= MAX_BROKER_OBJECT_BYTES:
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'broker blob size')
    plain = crypto.aes_gcm_open(_fixed(channel_key, 32), blob[:12], blob[12:],
                                broker_aad(agent_id, channel_id, topic_id, key_epoch, seq, kind),
                                ErrorCode.DECRYPT_FAILED)
    if plain[0] == 0:
        return plain[1:]
    if plain[0] != 1:
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'broker compression flag')
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(plain[1:])) as stream:
            body = stream.read(MAX_BROKER_PLAINTEXT_BYTES + 1)
    except (OSError, EOFError):
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid broker gzip') from None
    if len(body) > MAX_BROKER_PLAINTEXT_BYTES:
        raise RelayProtocolError(ErrorCode.MESSAGE_TOO_LARGE, 'broker decompressed body too large')
    return body


def split_broker_chunks(blob, chunk_bytes=MAX_BROKER_CHUNK_BYTES):
    blob = bytes(blob)
    if len(blob) > MAX_BROKER_OBJECT_BYTES or not 1 <= chunk_bytes <= MAX_BROKER_CHUNK_BYTES:
        raise ValueError('invalid broker chunk size')
    return tuple(blob[i:i + chunk_bytes] for i in range(0, len(blob), chunk_bytes)) or (b'',)


def reassemble_broker_chunks(chunks):
    chunks = tuple(bytes(chunk) for chunk in chunks)
    if not chunks or any(len(chunk) > MAX_BROKER_CHUNK_BYTES for chunk in chunks):
        raise ValueError('invalid broker chunks')
    if sum(map(len, chunks)) > MAX_BROKER_OBJECT_BYTES:
        raise ValueError('broker object too large')
    return b''.join(chunks)
