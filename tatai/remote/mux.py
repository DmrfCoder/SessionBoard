"""Codec for the multiplexing frames carried inside encrypted records (section 8 of the specification)."""

import re

from .constants import (ErrorCode, FLAG_END_STREAM, MAX_HEADER_NAME, MAX_HEADER_VALUE, MAX_HEADERS, MAX_PATH_BYTES,
                        MAX_RECORD_PLAINTEXT, MAX_STREAM_ID, MAX_WINDOW, METHOD_NAMES, METHODS, MuxType, PING_SIZE,
                        request_headers_for, response_headers_for, BrokerScope, BrokerGrantFlags)
from .errors import RelayProtocolError
from .wire import Reader, name_field, read_name, u8, u16, u32, u64

_HEADER_NAME = re.compile(rb'[a-z0-9-]{1,%d}' % MAX_HEADER_NAME)


def _protocol_error(detail):
    return RelayProtocolError(ErrorCode.PROTOCOL_ERROR, detail)


class Frame:
    """A decoded frame. Only the attributes relevant to ``type`` are meaningful."""

    __slots__ = ('type', 'stream_id', 'code', 'payload', 'increment', 'method', 'path', 'headers', 'body_length',
                 'status', 'end_stream', 'data', 'max_streams', 'heartbeat', 'agent_time_ms', 'agent_name',
                 'scope', 'channel_id', 'key_epoch', 'channel_key', 'flags')

    def __init__(self, type_, stream_id, **fields):
        self.type = type_
        self.stream_id = stream_id
        for name in self.__slots__[2:]:
            setattr(self, name, fields.get(name))


def _encode_headers(headers, allowed):
    headers = tuple((str(name), str(value)) for name, value in headers)
    if len(headers) > MAX_HEADERS:
        raise ValueError('too many headers')
    seen = set()
    out = [u8(len(headers))]
    for name, value in headers:
        name_bytes = name.encode('ascii')
        value_bytes = value.encode('ascii')
        if name not in allowed or name in seen or len(value_bytes) > MAX_HEADER_VALUE \
                or any(not 0x20 <= b <= 0x7E for b in value_bytes):
            raise ValueError('header not allowed')
        seen.add(name)
        out.append(u8(len(name_bytes)) + name_bytes + u16(len(value_bytes)) + value_bytes)
    return b''.join(out)


def _read_headers(reader, allowed):
    count = reader.u8()
    if count > MAX_HEADERS:
        raise _protocol_error('too many headers')
    headers = []
    seen = set()
    for _ in range(count):
        name_bytes = reader.take(reader.u8())
        value_bytes = reader.take(reader.u16())
        if not _HEADER_NAME.fullmatch(name_bytes) or len(value_bytes) > MAX_HEADER_VALUE \
                or any(not 0x20 <= b <= 0x7E for b in value_bytes):
            raise _protocol_error('malformed header')
        name = name_bytes.decode('ascii')
        if name not in allowed or name in seen:
            raise _protocol_error('header not allowed')
        seen.add(name)
        headers.append((name, value_bytes.decode('ascii')))
    return tuple(headers)


def _check_path(path_bytes):
    if not 1 <= len(path_bytes) <= MAX_PATH_BYTES or path_bytes[:1] != b'/' or b'#' in path_bytes \
            or any(not 0x21 <= b <= 0x7E for b in path_bytes):
        return False
    return True


def _head(type_, stream_id):
    return u8(type_) + u32(stream_id)


def encode_accept(agent_name, max_streams, heartbeat, agent_time_ms):
    return _head(MuxType.ACCEPT, 0) + u16(max_streams) + u16(heartbeat) + u64(agent_time_ms) + name_field(agent_name)


def encode_close(code):
    return _head(MuxType.CLOSE, 0) + u16(code)


def encode_ping(payload):
    if len(payload) != PING_SIZE:
        raise ValueError('ping payload size')
    return _head(MuxType.PING, 0) + bytes(payload)


def encode_pong(payload):
    return _head(MuxType.PONG, 0) + bytes(payload)


def encode_window(stream_id, increment):
    if not 1 <= increment <= MAX_WINDOW:
        raise ValueError('window increment')
    return _head(MuxType.WINDOW, stream_id) + u32(increment)


def encode_request(stream_id, method, path, headers, body_length, version=1):
    path_bytes = path.encode('ascii')
    if method not in METHODS or not _check_path(path_bytes) or not 1 <= stream_id <= MAX_STREAM_ID:
        raise ValueError('invalid request')
    return (_head(MuxType.REQUEST, stream_id) + u8(METHODS[method]) + u32(body_length) + u16(len(path_bytes))
            + path_bytes + _encode_headers(headers, request_headers_for(version)))


def encode_response(stream_id, status, headers, end_stream, version=1):
    if not 100 <= status <= 599:
        raise ValueError('invalid status')
    return (_head(MuxType.RESPONSE, stream_id) + u16(status) + u8(FLAG_END_STREAM if end_stream else 0)
            + _encode_headers(headers, response_headers_for(version)))


def encode_data(stream_id, data, end_stream):
    return _head(MuxType.DATA, stream_id) + u8(FLAG_END_STREAM if end_stream else 0) + bytes(data)


def encode_cancel(stream_id, code):
    return _head(MuxType.CANCEL, stream_id) + u16(code)


def _flags(reader):
    flags = reader.u8()
    if flags & ~FLAG_END_STREAM:
        raise _protocol_error('unknown flags')
    return bool(flags & FLAG_END_STREAM)


def parse_frame(data, version=1):
    if len(data) > MAX_RECORD_PLAINTEXT:
        raise RelayProtocolError(ErrorCode.MESSAGE_TOO_LARGE, 'record plaintext too large')
    reader = Reader(data)
    type_ = reader.u8()
    stream_id = reader.u32()
    connection_level = type_ in (MuxType.ACCEPT, MuxType.CLOSE, MuxType.PING, MuxType.PONG, MuxType.CHANNEL_KEY)
    if connection_level and stream_id != 0:
        raise _protocol_error('connection frame on a stream')
    if type_ in (MuxType.REQUEST, MuxType.RESPONSE, MuxType.DATA, MuxType.CANCEL) and stream_id == 0:
        raise _protocol_error('stream frame on stream 0')
    if type_ == MuxType.ACCEPT:
        max_streams, heartbeat, agent_time_ms = reader.u16(), reader.u16(), reader.u64()
        agent_name = read_name(reader)
        if not 1 <= max_streams <= 256 or not 5 <= heartbeat <= 300:
            raise _protocol_error('invalid session parameters')
        frame = Frame(type_, 0, max_streams=max_streams, heartbeat=heartbeat, agent_time_ms=agent_time_ms,
                      agent_name=agent_name)
    elif type_ == MuxType.CHANNEL_KEY:
        if version < 3:
            raise _protocol_error('channel key requires v3')
        scope = reader.u8()
        if scope not in (BrokerScope.OWNER, BrokerScope.SHARE):
            raise _protocol_error('invalid broker scope')
        frame = Frame(type_, 0, scope=scope, channel_id=reader.take(16), key_epoch=reader.u64(),
                      channel_key=reader.take(32), flags=reader.u8())
        if frame.flags not in (BrokerGrantFlags.READ, BrokerGrantFlags.REVOKE):
            raise _protocol_error('invalid broker grant flags')
    elif type_ in (MuxType.CLOSE, MuxType.CANCEL):
        frame = Frame(type_, stream_id, code=reader.u16())
    elif type_ in (MuxType.PING, MuxType.PONG):
        frame = Frame(type_, 0, payload=reader.take(PING_SIZE))
    elif type_ == MuxType.WINDOW:
        increment = reader.u32()
        if not 1 <= increment <= MAX_WINDOW:
            raise RelayProtocolError(ErrorCode.FLOW_CONTROL_ERROR, 'invalid window increment')
        frame = Frame(type_, stream_id, increment=increment)
    elif type_ == MuxType.REQUEST:
        method = METHOD_NAMES.get(reader.u8())
        body_length = reader.u32()
        path_bytes = reader.take(reader.u16())
        if method is None or not _check_path(path_bytes):
            raise _protocol_error('invalid request line')
        frame = Frame(type_, stream_id, method=method, body_length=body_length, path=path_bytes.decode('ascii'),
                      headers=_read_headers(reader, request_headers_for(version)))
    elif type_ == MuxType.RESPONSE:
        status = reader.u16()
        if not 100 <= status <= 599:
            raise _protocol_error('invalid status')
        end_stream = _flags(reader)
        frame = Frame(type_, stream_id, status=status, end_stream=end_stream,
                      headers=_read_headers(reader, response_headers_for(version)))
    elif type_ == MuxType.DATA:
        end_stream = _flags(reader)
        return Frame(type_, stream_id, end_stream=end_stream, data=reader.rest())
    else:
        raise _protocol_error('unknown frame type')
    reader.end()
    return frame


def encode_channel_key(scope, channel_id, key_epoch, channel_key, flags=BrokerGrantFlags.READ, version=3):
    if version < 3 or scope not in (BrokerScope.OWNER, BrokerScope.SHARE):
        raise ValueError('channel key requires v3 and a valid scope')
    if flags not in (BrokerGrantFlags.READ, BrokerGrantFlags.REVOKE):
        raise ValueError('invalid broker grant flags')
    if len(channel_id) != 16 or len(channel_key) != 32:
        raise ValueError('invalid channel id/key size')
    return (_head(MuxType.CHANNEL_KEY, 0) + u8(scope) + bytes(channel_id) + u64(key_epoch)
            + bytes(channel_key) + u8(flags))
