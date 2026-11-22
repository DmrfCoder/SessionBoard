"""Byte-level helpers: big-endian integers, strict base64url and UTF-8 names. No third-party imports."""

import base64
import re
import struct

from .constants import ErrorCode, MAX_NAME_BYTES
from .errors import RelayProtocolError

_B64URL = re.compile(r'[A-Za-z0-9_-]*')


def u8(value):
    return struct.pack('>B', value)


def u16(value):
    return struct.pack('>H', value)


def u32(value):
    return struct.pack('>I', value)


def u64(value):
    return struct.pack('>Q', value)


class Reader:
    """Sequential parser; every malformed input raises RelayProtocolError(PROTOCOL_ERROR)."""

    __slots__ = ('_data', '_pos')

    def __init__(self, data):
        self._data = bytes(data)
        self._pos = 0

    @property
    def offset(self):
        return self._pos

    def remaining(self):
        return len(self._data) - self._pos

    def take(self, size):
        end = self._pos + size
        if size < 0 or end > len(self._data):
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'truncated message')
        chunk = self._data[self._pos:end]
        self._pos = end
        return chunk

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return struct.unpack('>H', self.take(2))[0]

    def u32(self):
        return struct.unpack('>I', self.take(4))[0]

    def u64(self):
        return struct.unpack('>Q', self.take(8))[0]

    def rest(self):
        return self.take(len(self._data) - self._pos)

    def end(self):
        if self._pos != len(self._data):
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'trailing bytes')


def b64url_encode(data):
    return base64.urlsafe_b64encode(bytes(data)).rstrip(b'=').decode('ascii')


def b64url_decode(text, size=None):
    """Decode unpadded base64url; reject non-canonical encodings so every value has one spelling."""
    if not isinstance(text, str) or not _B64URL.fullmatch(text) or len(text) % 4 == 1:
        raise ValueError('invalid base64url')
    data = base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
    if b64url_encode(data) != text or (size is not None and len(data) != size):
        raise ValueError('invalid base64url')
    return data


def encode_name(name):
    """A display name: 1..96 bytes of UTF-8 without control characters."""
    if not isinstance(name, str):
        raise ValueError('name must be a string')
    data = name.encode('utf-8')
    if not 1 <= len(data) <= MAX_NAME_BYTES or any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in name):
        raise ValueError('invalid display name')
    return data


def decode_name(data):
    try:
        name = bytes(data).decode('utf-8')
        encode_name(name)
    except (UnicodeDecodeError, ValueError):
        raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid display name') from None
    return name


def read_name(reader):
    return decode_name(reader.take(reader.u8()))


def name_field(name):
    data = encode_name(name)
    return u8(len(data)) + data
