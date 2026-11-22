"""Long-connection frames: a minimal protobuf (proto2) codec for ``pbbp2.Frame``.

Schema, from the official SDKs (oapi-sdk-python ``lark_oapi/ws/pb/pbbp2_pb2.py``, oapi-sdk-go
``ws/pbbp2.pb.go``)::

    message Header { required string key = 1; required string value = 2; }
    message Frame {
      required uint64 SeqID = 1;   required uint64 LogID = 2;
      required int32  service = 3; required int32  method = 4;   // 0 control, 1 data
      repeated Header headers = 5;
      optional string payload_encoding = 6; optional string payload_type = 7;
      optional bytes  payload = 8;          optional string LogIDNew = 9;
    }

Only wire types 0 (varint), 1 (64-bit), 2 (length-delimited) and 5 (32-bit) exist in proto2
without groups; unknown fields of those types are skipped, anything else is rejected.
"""

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .errors import FrameError

FRAME_CONTROL = 0
FRAME_DATA = 1

# Header keys (official SDK ws/const).
H_TYPE = 'type'            # event / card / ping / pong
H_MESSAGE_ID = 'message_id'
H_SUM = 'sum'              # number of fragments, 1 when not split
H_SEQ = 'seq'              # fragment index, from 0
H_TRACE_ID = 'trace_id'
H_BIZ_RT = 'biz_rt'        # handler time in ms, added to the response

MAX_FRAME = 16 * 1024 * 1024
_U64 = (1 << 64) - 1


@dataclass
class Frame:
    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: List[Tuple[str, str]] = field(default_factory=list)
    payload_encoding: Optional[str] = None
    payload_type: Optional[str] = None
    payload: Optional[bytes] = None
    log_id_new: Optional[str] = None

    def header(self, key, default=None):
        for k, v in self.headers:
            if k == key:
                return v
        return default

    def int_header(self, key, default=0):
        try:
            return int(self.header(key, default))
        except (TypeError, ValueError):
            return default

    def encode(self):
        return encode_frame(self)

    @classmethod
    def decode(cls, data):
        return decode_frame(data)


def ping_frame(service_id):
    return Frame(service=service_id, method=FRAME_CONTROL, headers=[(H_TYPE, 'ping')])


# -- encoding ---------------------------------------------------------------------------------

def _varint(value):
    if value < 0:
        value &= _U64  # int32/int64 negatives are sign-extended to ten bytes
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _key(number, wire):
    return _varint((number << 3) | wire)


def _bytes_field(number, data):
    return _key(number, 2) + _varint(len(data)) + data


def _text(value, name):
    if not isinstance(value, str):
        raise FrameError('frame field %s must be text' % name)
    return value.encode('utf-8')


def encode_frame(frame):
    for name in ('seq_id', 'log_id'):
        value = getattr(frame, name)
        if not isinstance(value, int) or not 0 <= value <= _U64:
            raise FrameError('frame field %s out of range' % name)
    for name in ('service', 'method'):
        value = getattr(frame, name)
        if not isinstance(value, int) or not -(1 << 31) <= value < (1 << 31):
            raise FrameError('frame field %s out of range' % name)
    out = bytearray()
    out += _key(1, 0) + _varint(frame.seq_id)
    out += _key(2, 0) + _varint(frame.log_id)
    out += _key(3, 0) + _varint(frame.service)
    out += _key(4, 0) + _varint(frame.method)
    for key, value in frame.headers:
        header = _bytes_field(1, _text(key, 'header key')) + _bytes_field(2, _text(value, 'header value'))
        out += _bytes_field(5, header)
    if frame.payload_encoding is not None:
        out += _bytes_field(6, _text(frame.payload_encoding, 'payload_encoding'))
    if frame.payload_type is not None:
        out += _bytes_field(7, _text(frame.payload_type, 'payload_type'))
    if frame.payload is not None:
        out += _bytes_field(8, bytes(frame.payload))
    if frame.log_id_new is not None:
        out += _bytes_field(9, _text(frame.log_id_new, 'LogIDNew'))
    return bytes(out)


# -- decoding ---------------------------------------------------------------------------------

def _read_varint(data, pos):
    result = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            raise FrameError('truncated varint')
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            if result > _U64:
                raise FrameError('varint overflow')
            return result, pos
    raise FrameError('varint too long')


def _fields(data):
    """Yield (number, wire, value) for each field; value is int or bytes."""
    pos, end = 0, len(data)
    while pos < end:
        key, pos = _read_varint(data, pos)
        number, wire = key >> 3, key & 7
        if number == 0:
            raise FrameError('invalid field number 0')
        if wire == 0:
            value, pos = _read_varint(data, pos)
        elif wire == 1:
            if pos + 8 > end:
                raise FrameError('truncated fixed64')
            value, pos = int.from_bytes(data[pos:pos + 8], 'little'), pos + 8
        elif wire == 5:
            if pos + 4 > end:
                raise FrameError('truncated fixed32')
            value, pos = int.from_bytes(data[pos:pos + 4], 'little'), pos + 4
        elif wire == 2:
            length, pos = _read_varint(data, pos)
            if length > end - pos:
                raise FrameError('length-delimited field overruns the frame')
            value, pos = bytes(data[pos:pos + length]), pos + length
        else:
            raise FrameError('unsupported wire type %d' % wire)
        yield number, wire, value


def _int32(value):
    value &= 0xFFFFFFFF
    return value - (1 << 32) if value & 0x80000000 else value


def _utf8(value, name):
    try:
        return value.decode('utf-8')
    except UnicodeDecodeError:
        raise FrameError('frame field %s is not UTF-8' % name) from None


def _expect(wire, wanted, name):
    if wire != wanted:
        raise FrameError('frame field %s has wire type %d' % (name, wire))


def _decode_header(data):
    key = value = None
    for number, wire, raw in _fields(data):
        if number == 1:
            _expect(wire, 2, 'header key')
            key = _utf8(raw, 'header key')
        elif number == 2:
            _expect(wire, 2, 'header value')
            value = _utf8(raw, 'header value')
    if key is None or value is None:
        raise FrameError('header without key or value')
    return key, value


def decode_frame(data):
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise FrameError('frame must be bytes')
    data = bytes(data)
    if len(data) > MAX_FRAME:
        raise FrameError('frame too large')
    frame = Frame()
    seen = set()
    for number, wire, value in _fields(data):
        if number in (1, 2, 3, 4):
            _expect(wire, 0, 'number %d' % number)
            seen.add(number)
            if number == 1:
                frame.seq_id = value
            elif number == 2:
                frame.log_id = value
            elif number == 3:
                frame.service = _int32(value)
            else:
                frame.method = _int32(value)
        elif number == 5:
            _expect(wire, 2, 'headers')
            frame.headers.append(_decode_header(value))
        elif number in (6, 7, 9):
            _expect(wire, 2, 'number %d' % number)
            text = _utf8(value, 'number %d' % number)
            if number == 6:
                frame.payload_encoding = text
            elif number == 7:
                frame.payload_type = text
            else:
                frame.log_id_new = text
        elif number == 8:
            _expect(wire, 2, 'payload')
            frame.payload = value
    missing = {1, 2, 3, 4} - seen
    if missing:
        raise FrameError('frame lacks required fields %s' % sorted(missing))
    return frame
