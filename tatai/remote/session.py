"""The established session: AES-256-GCM records plus request/response stream multiplexing with flow control.

Sans-I/O: feed records with ``receive()``, collect outgoing records with ``data_to_send()``,
and drive timers with ``tick(now)``. Nothing here touches sockets, threads or clocks.
"""

from collections import deque
import struct

from . import crypto, mux
from .constants import (CONNECTION_WINDOW, ErrorCode, EVENT_STREAM_TYPE, HEARTBEAT_SECONDS, IDLE_TIMEOUT_SECONDS,
                        InnerType, MAX_CONCURRENT_STREAMS, MAX_DATA_CHUNK, MAX_INNER_MESSAGE_SIZE, MAX_PENDING_SEND,
                        MAX_RECORD_PLAINTEXT, MAX_RECORDS_PER_DIRECTION, MAX_REQUEST_BODY, MAX_RESPONSE_BODY,
                        MAX_SESSION_SECONDS, MAX_STREAM_ID, MAX_WINDOW, MuxType, RECORD_HEADER_SIZE, STREAM_WINDOW,
                        TAG_SIZE, BrokerGrantFlags)
from .errors import RelayProtocolError
from .schedule import nonce_for


class Accepted:
    __slots__ = ('agent_name', 'max_streams', 'heartbeat', 'agent_time_ms')

    def __init__(self, agent_name, max_streams, heartbeat, agent_time_ms):
        self.agent_name = agent_name
        self.max_streams = max_streams
        self.heartbeat = heartbeat
        self.agent_time_ms = agent_time_ms


class ChannelKeyReceived:
    __slots__ = ('scope', 'channel_id', 'key_epoch', 'channel_key', 'flags')

    def __init__(self, scope, channel_id, key_epoch, channel_key, flags):
        self.scope = scope
        self.channel_id = channel_id
        self.key_epoch = key_epoch
        self.channel_key = channel_key
        self.flags = flags


class RequestReceived:
    __slots__ = ('stream_id', 'method', 'path', 'headers', 'body_length')

    def __init__(self, stream_id, method, path, headers, body_length):
        self.stream_id = stream_id
        self.method = method
        self.path = path
        self.headers = headers
        self.body_length = body_length


class ResponseReceived:
    __slots__ = ('stream_id', 'status', 'headers', 'end_stream')

    def __init__(self, stream_id, status, headers, end_stream):
        self.stream_id = stream_id
        self.status = status
        self.headers = headers
        self.end_stream = end_stream


class DataReceived:
    __slots__ = ('stream_id', 'data', 'end_stream')

    def __init__(self, stream_id, data, end_stream):
        self.stream_id = stream_id
        self.data = data
        self.end_stream = end_stream


class StreamCancelled:
    __slots__ = ('stream_id', 'code', 'by_peer')

    def __init__(self, stream_id, code, by_peer):
        self.stream_id = stream_id
        self.code = code
        self.by_peer = by_peer


class PongReceived:
    __slots__ = ('payload',)

    def __init__(self, payload):
        self.payload = payload


class SessionClosed:
    __slots__ = ('code', 'by_peer')

    def __init__(self, code, by_peer):
        self.code = code
        self.by_peer = by_peer


class BufferFull(ValueError):
    """The bounded outbound buffer is full; wait for window updates before queueing more data."""


PRIORITY_HIGH = 0
PRIORITY_NORMAL = 1
PRIORITY_LOW = 2
_PRIORITY_LEVELS = (PRIORITY_HIGH, PRIORITY_NORMAL, PRIORITY_LOW)
# Keep one stream window (256 KiB of the 1 MiB connection window) free for high/normal streams so
# concurrent bulk downloads (images / file-raw) can never starve control, SSE, or list refreshes.
# Because CONNECTION_WINDOW - BULK_WINDOW_RESERVE (768 KiB) exceeds the peer's CONNECTION_WINDOW // 2
# (512 KiB) ack threshold, bulk streams alone still trigger timely connection WINDOW updates.
BULK_WINDOW_RESERVE = min(STREAM_WINDOW, max(0, CONNECTION_WINDOW - (CONNECTION_WINDOW // 2) - MAX_DATA_CHUNK))


class _Stream:
    __slots__ = ('id', 'send_window', 'recv_window', 'pending', 'pending_end', 'local_end', 'remote_end',
                 'queued_bytes', 'end_queued', 'responded', 'body_length', 'body_sent', 'body_seen', 'event_stream',
                 'unacked', 'consumed', 'priority')

    def __init__(self, stream_id):
        self.id = stream_id
        self.send_window = STREAM_WINDOW
        self.recv_window = STREAM_WINDOW
        self.pending = bytearray()
        self.pending_end = False
        self.local_end = False
        self.remote_end = False
        self.queued_bytes = 0
        self.end_queued = False
        self.responded = False
        self.body_length = 0     # request body length declared by the device
        self.body_sent = 0       # device: request body bytes queued so far
        self.body_seen = 0       # body bytes received (request body on the agent, response body on the device)
        self.event_stream = False
        self.unacked = 0
        self.consumed = 0
        self.priority = PRIORITY_NORMAL


def _error(code, detail):
    return RelayProtocolError(code, detail)


class RecordLayer:
    """AES-256-GCM records: header = version || 0x20 || u64 seq (also the AAD), nonce = iv XOR seq.

    Each direction has its own key and counter. The receiver accepts exactly the next sequence number,
    so replayed, dropped and reordered records all fail; the counter never wraps (see max_records).
    """

    __slots__ = ('version', 'max_records', 'send_seq', 'recv_seq', '_send', '_recv')

    def __init__(self, role, keys, version, max_records=MAX_RECORDS_PER_DIRECTION):
        self.version = version
        self.max_records = max_records
        self._send, self._recv = (keys.a2d, keys.d2a) if role == 'agent' else (keys.d2a, keys.a2d)
        self.send_seq = 0
        self.recv_seq = 0

    def seal(self, frame):
        if self.send_seq >= self.max_records:
            raise RelayProtocolError(ErrorCode.REKEY, 'record limit reached')
        if len(frame) > MAX_RECORD_PLAINTEXT:
            raise ValueError('record plaintext too large')
        header = bytes([self.version, InnerType.RECORD]) + struct.pack('>Q', self.send_seq)
        record = header + crypto.aes_gcm_seal(self._send.key, nonce_for(self._send.iv, self.send_seq), frame, header)
        self.send_seq += 1
        return record

    def open(self, record):
        if len(record) > MAX_INNER_MESSAGE_SIZE or len(record) - RECORD_HEADER_SIZE - TAG_SIZE > MAX_RECORD_PLAINTEXT:
            raise RelayProtocolError(ErrorCode.MESSAGE_TOO_LARGE, 'record too large')
        if len(record) < RECORD_HEADER_SIZE + TAG_SIZE:
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'record too short')
        if record[1] != InnerType.RECORD:
            raise RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected a record')
        if record[0] != self.version:
            raise RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'record version mismatch')
        sequence = struct.unpack('>Q', record[2:RECORD_HEADER_SIZE])[0]
        if sequence != self.recv_seq or sequence >= self.max_records:
            raise RelayProtocolError(ErrorCode.REPLAY_OR_REORDER, 'unexpected record sequence number')
        plaintext = crypto.aes_gcm_open(self._recv.key, nonce_for(self._recv.iv, sequence),
                                        record[RECORD_HEADER_SIZE:], record[:RECORD_HEADER_SIZE],
                                        ErrorCode.DECRYPT_FAILED)
        self.recv_seq += 1
        return plaintext


class SecureSession:
    def __init__(self, role, keys, version, now, max_streams=MAX_CONCURRENT_STREAMS,
                 max_records=MAX_RECORDS_PER_DIRECTION, max_session_seconds=MAX_SESSION_SECONDS,
                 heartbeat=HEARTBEAT_SECONDS, idle_timeout=IDLE_TIMEOUT_SECONDS):
        if role not in ('agent', 'device'):
            raise ValueError('role')
        self.role = role
        self.version = version
        self._records = RecordLayer(role, keys, version, max_records)
        self._control_queue = deque()
        self._data_queues = (deque(), deque(), deque())
        self.state = 'new' if role == 'agent' else 'awaiting_accept'
        self.close_code = None
        self.max_streams = max_streams
        self.heartbeat = heartbeat
        self._idle_timeout = idle_timeout
        self._max_session_seconds = max_session_seconds
        self._streams = {}
        self._last_stream = 0          # highest stream id opened (by the device) so far
        self._conn_send_window = CONNECTION_WINDOW
        self._conn_queued_bytes = 0
        self._conn_recv_window = CONNECTION_WINDOW
        self._conn_unacked = 0
        self._conn_consumed = 0
        self._pending_total = 0
        self._created = now
        self._last_ping_sent = now
        self._last_received = now
        self._ping_counter = 0

    def _has_queued_data(self):
        return any(self._data_queues)

    def _pop_data_frame(self):
        for queue in self._data_queues:
            if queue:
                return queue.popleft()
        return None

    def has_pending_frames(self):
        return bool(self._control_queue or self._has_queued_data())

    def set_stream_priority(self, stream_id, priority):
        stream = self._streams.get(stream_id)
        if stream is None:
            return False
        level = PRIORITY_HIGH if priority <= PRIORITY_HIGH else (
            PRIORITY_LOW if priority >= PRIORITY_LOW else PRIORITY_NORMAL
        )
        if stream.priority == level:
            return True
        old_level = stream.priority
        stream.priority = level
        if stream.queued_bytes or stream.end_queued:
            moved = []
            kept = deque()
            for entry in self._data_queues[old_level]:
                if entry[0] == stream.id:
                    moved.append(entry)
                else:
                    kept.append(entry)
            self._data_queues[old_level].clear()
            self._data_queues[old_level].extend(kept)
            self._data_queues[level].extend(moved)
        if level < old_level and (stream.pending or stream.pending_end):
            self._pump()
        return True

    def data_to_send(self, max_data_frames=None):
        """Seal control frames first, then up to the given number of DATA frames in priority order."""
        records = []
        layer = self._records
        while self._control_queue or (self._has_queued_data() and (max_data_frames is None or max_data_frames > 0)):
            if layer.send_seq >= layer.max_records:
                self._mark_closed(ErrorCode.REKEY)
                break
            frame = self._control_queue.popleft() if self._control_queue else None
            if layer.send_seq == layer.max_records - 1 and (frame is None or frame[0] != MuxType.CLOSE):
                frame = mux.encode_close(ErrorCode.REKEY)
                self._mark_closed(ErrorCode.REKEY)
            elif frame is None:
                stream_id, chunk, end = self._pop_data_frame()
                frame = mux.encode_data(stream_id, chunk, end)
                stream = self._streams[stream_id]
                stream.queued_bytes -= len(chunk)
                self._conn_queued_bytes -= len(chunk)
                if end:
                    stream.end_queued = False
                    self._maybe_finish(stream)
                if max_data_frames is not None:
                    max_data_frames -= 1
            records.append(layer.seal(frame))
            if frame[0] == MuxType.CLOSE:
                break
        return records

    # ----- lifecycle ----------------------------------------------------------------------------------------------

    @property
    def is_open(self):
        return self.state == 'open'

    def _mark_closed(self, code):
        self.state = 'closed'
        if self.close_code is None:
            self.close_code = code
        self._control_queue.clear()
        for queue in self._data_queues:
            queue.clear()
        self._streams.clear()
        self._pending_total = 0
        self._conn_queued_bytes = 0

    def accept(self, agent_name, now_ms):
        """Agent only: the first record of every session; tells the device the handshake succeeded."""
        if self.role != 'agent' or self.state != 'new':
            raise ValueError('accept is only valid once, on the agent')
        self._control_queue.append(mux.encode_accept(agent_name, self.max_streams, self.heartbeat, int(now_ms)))
        self.state = 'open'

    def close(self, code=ErrorCode.SHUTDOWN):
        """Immediately end the session: unsent frames are dropped and CLOSE is the last record."""
        if self.state == 'closed':
            return
        self._mark_closed(code)
        self._control_queue.append(mux.encode_close(code))

    def _fail(self, code):
        self.close(code)
        return [SessionClosed(code, False)]

    def tick(self, now):
        if self.state == 'closed':
            return []
        if now - self._last_received >= self._idle_timeout:
            return self._fail(ErrorCode.TIMEOUT)
        if self.role == 'agent' and now - self._created >= self._max_session_seconds:
            return self._fail(ErrorCode.REKEY)
        # Outbound application data does not confirm the peer is alive.
        if (self.state == 'open' and now - self._last_received >= self.heartbeat
                and now - self._last_ping_sent >= self.heartbeat):
            self.ping()
            self._last_ping_sent = now
        return []

    def ping(self):
        self._require_open()
        self._ping_counter += 1
        self._control_queue.append(mux.encode_ping(struct.pack('>Q', self._ping_counter)))

    # ----- outbound streams ---------------------------------------------------------------------------------------

    def _require_open(self):
        if self.state != 'open':
            raise ValueError('session is not open')

    def _stream(self, stream_id):
        stream = self._streams.get(stream_id)
        if stream is None:
            raise ValueError('unknown or closed stream')
        return stream

    def open_request(self, method, path, headers=(), body_length=0):
        """Device only. Returns the new stream id; send the body with send_data()."""
        self._require_open()
        if self.role != 'device':
            raise ValueError('only the device opens streams')
        if len(self._streams) >= self.max_streams:
            raise ValueError('too many concurrent streams')
        if not 0 <= body_length <= MAX_REQUEST_BODY:
            raise ValueError('request body too large')
        if self._last_stream >= MAX_STREAM_ID:
            raise ValueError('stream ids exhausted; reconnect')
        stream_id = self._last_stream + 1
        frame = mux.encode_request(stream_id, method, path, headers, body_length, self.version)
        self._last_stream = stream_id
        stream = _Stream(stream_id)
        stream.body_length = body_length
        stream.local_end = body_length == 0
        self._streams[stream_id] = stream
        self._control_queue.append(frame)
        return stream_id

    def send_channel_key(self, scope, channel_id, key_epoch, channel_key, flags=BrokerGrantFlags.READ):
        self._require_open()
        if self.role != 'agent' or self.version < 3:
            raise ValueError('channel keys are agent-to-device v3 only')
        self._control_queue.append(mux.encode_channel_key(scope, channel_id, key_epoch, channel_key,
                                                        flags, self.version))

    def send_response(self, stream_id, status, headers=(), end_stream=False):
        self._require_open()
        stream = self._stream(stream_id)
        if self.role != 'agent' or stream.responded:
            raise ValueError('response already sent')
        self._control_queue.append(mux.encode_response(stream_id, status, headers, end_stream, self.version))
        stream.responded = True
        if end_stream:
            stream.local_end = True
            self._maybe_finish(stream)

    def send_data(self, stream_id, data, end_stream=False):
        """Queue body bytes. The device's request body ends automatically at its declared length."""
        self._require_open()
        stream = self._stream(stream_id)
        data = bytes(data)
        if stream.local_end or stream.pending_end:
            raise ValueError('stream already ended')
        if self.role == 'device':
            if stream.body_sent + len(data) > stream.body_length:
                raise ValueError('more data than the declared body length')
            stream.body_sent += len(data)
            end_stream = stream.body_sent == stream.body_length
        elif not stream.responded:
            raise ValueError('send the response head first')
        if self._pending_total + len(data) > MAX_PENDING_SEND:
            raise BufferFull('outbound buffer full')
        stream.pending += data
        stream.pending_end = end_stream
        self._pending_total += len(data)
        self._pump()

    def pending_bytes(self, stream_id=None):
        """Body bytes still waiting for flow credit or encryption."""
        if stream_id is None:
            return self._pending_total + self._conn_queued_bytes
        stream = self._streams.get(stream_id)
        return len(stream.pending) + stream.queued_bytes if stream else 0

    def cancel(self, stream_id, code=ErrorCode.CANCELLED):
        if self.state != 'open':
            return
        stream = self._streams.pop(stream_id, None)
        if stream is None:
            return
        self._control_queue.append(mux.encode_cancel(stream_id, code))
        self._release(stream)

    def ack(self, stream_id, size):
        """Report that ``size`` received body bytes were consumed; returns flow-control credit to the peer."""
        if size < 0 or size > self._conn_unacked:
            raise ValueError('ack exceeds received data')
        if self.state != 'open':
            return
        stream = self._streams.get(stream_id)
        if stream is not None:
            if size > stream.unacked:
                raise ValueError('ack exceeds received data')
            stream.unacked -= size
            if not stream.remote_end:
                stream.consumed += size
                if stream.consumed >= STREAM_WINDOW // 2:
                    self._control_queue.append(mux.encode_window(stream_id, stream.consumed))
                    stream.recv_window += stream.consumed
                    stream.consumed = 0
        self._conn_unacked -= size
        self._credit_connection(size)

    def _credit_connection(self, size):
        self._conn_consumed += size
        if self._conn_consumed >= CONNECTION_WINDOW // 2:
            self._control_queue.append(mux.encode_window(0, self._conn_consumed))
            self._conn_recv_window += self._conn_consumed
            self._conn_consumed = 0

    def _release(self, stream):
        """Release a cancelled stream's unsealed send and unconsumed receive credit."""
        self._pending_total -= len(stream.pending)
        stream.pending = bytearray()
        if stream.queued_bytes or stream.end_queued:
            queue = self._data_queues[stream.priority]
            kept = deque(entry for entry in queue if entry[0] != stream.id)
            queue.clear()
            queue.extend(kept)
            self._conn_queued_bytes -= stream.queued_bytes
            self._conn_send_window += stream.queued_bytes
            self._pump()
        if stream.unacked:
            self._conn_unacked -= stream.unacked
            self._credit_connection(stream.unacked)
            stream.unacked = 0

    def _maybe_finish(self, stream):
        if stream.local_end and stream.remote_end and not stream.end_queued:
            self._streams.pop(stream.id, None)

    def _pump(self):
        """Move pending bytes into prioritized DATA queues within stream and connection windows."""
        for level in _PRIORITY_LEVELS:
            queue = self._data_queues[level]
            reserve = BULK_WINDOW_RESERVE if level == PRIORITY_LOW else 0
            progress = True
            while progress:
                progress = False
                for stream in list(self._streams.values()):
                    if stream.priority != level or stream.local_end or (not stream.pending and not stream.pending_end):
                        continue
                    available_conn = max(0, self._conn_send_window - reserve)
                    size = min(len(stream.pending), stream.send_window, available_conn, MAX_DATA_CHUNK)
                    if size == 0 and stream.pending:
                        continue
                    chunk = bytes(stream.pending[:size])
                    del stream.pending[:size]
                    stream.send_window -= size
                    self._conn_send_window -= size
                    stream.queued_bytes += size
                    self._conn_queued_bytes += size
                    self._pending_total -= size
                    end = stream.pending_end and not stream.pending
                    queue.append((stream.id, chunk, end))
                    progress = True
                    if end:
                        stream.local_end = True
                        stream.pending_end = False
                        stream.end_queued = True

    # ----- inbound ------------------------------------------------------------------------------------------------

    def receive(self, record, now):
        """Process one record; returns events. A protocol violation closes the session (SessionClosed event)."""
        if self.state == 'closed':
            return []
        try:
            frame = mux.parse_frame(self._records.open(record), self.version)
            self._last_received = now
            return self._handle(frame)
        except RelayProtocolError as exc:
            return self._fail(exc.code)

    def _known(self, stream_id):
        return 0 < stream_id <= self._last_stream

    def _handle(self, frame):
        kind = frame.type
        if self.state == 'awaiting_accept':
            if kind == MuxType.ACCEPT:
                self.state = 'open'
                self.max_streams = min(self.max_streams, frame.max_streams)
                self.heartbeat = frame.heartbeat
                return [Accepted(frame.agent_name, frame.max_streams, frame.heartbeat, frame.agent_time_ms)]
            if kind == MuxType.CLOSE:
                self._mark_closed(frame.code)
                return [SessionClosed(frame.code, True)]
            raise _error(ErrorCode.UNEXPECTED_MESSAGE, 'expected ACCEPT')
        if self.state != 'open':
            raise _error(ErrorCode.UNEXPECTED_MESSAGE, 'session not accepted')
        if kind == MuxType.CLOSE:
            self._mark_closed(frame.code)
            return [SessionClosed(frame.code, True)]
        if kind == MuxType.PING:
            self._control_queue.append(mux.encode_pong(frame.payload))
            return []
        if kind == MuxType.PONG:
            return [PongReceived(frame.payload)]
        if kind == MuxType.CHANNEL_KEY:
            if self.role != 'device' or self.version < 3:
                raise _error(ErrorCode.UNEXPECTED_MESSAGE, 'channel key direction/version')
            return [ChannelKeyReceived(frame.scope, frame.channel_id, frame.key_epoch, frame.channel_key, frame.flags)]
        if kind == MuxType.WINDOW:
            return self._on_window(frame)
        if kind == MuxType.REQUEST:
            return self._on_request(frame)
        if kind == MuxType.RESPONSE:
            return self._on_response(frame)
        if kind == MuxType.DATA:
            return self._on_data(frame)
        if kind == MuxType.CANCEL:
            stream = self._streams.pop(frame.stream_id, None)
            if stream is None:
                if not self._known(frame.stream_id):
                    raise _error(ErrorCode.PROTOCOL_ERROR, 'cancel for an unknown stream')
                return []
            self._release(stream)
            return [StreamCancelled(frame.stream_id, frame.code, True)]
        raise _error(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected frame')

    def _on_window(self, frame):
        if frame.stream_id == 0:
            self._conn_send_window += frame.increment
            if self._conn_send_window + self._conn_queued_bytes > MAX_WINDOW:
                raise _error(ErrorCode.FLOW_CONTROL_ERROR, 'connection window overflow')
        else:
            stream = self._streams.get(frame.stream_id)
            if stream is None:
                if not self._known(frame.stream_id):
                    raise _error(ErrorCode.PROTOCOL_ERROR, 'window for an unknown stream')
                return []
            stream.send_window += frame.increment
            if stream.send_window + stream.queued_bytes > MAX_WINDOW:
                raise _error(ErrorCode.FLOW_CONTROL_ERROR, 'stream window overflow')
        self._pump()
        return []

    def _on_request(self, frame):
        if self.role != 'agent':
            raise _error(ErrorCode.UNEXPECTED_MESSAGE, 'device received a request')
        if frame.stream_id <= self._last_stream:
            raise _error(ErrorCode.PROTOCOL_ERROR, 'stream id not increasing')
        self._last_stream = frame.stream_id
        # Refused streams never reach the application; their late DATA only returns connection credit.
        if frame.body_length > MAX_REQUEST_BODY:
            self._control_queue.append(mux.encode_cancel(frame.stream_id, ErrorCode.MESSAGE_TOO_LARGE))
            return []
        if len(self._streams) >= self.max_streams:
            self._control_queue.append(mux.encode_cancel(frame.stream_id, ErrorCode.REFUSED_STREAM))
            return []
        stream = _Stream(frame.stream_id)
        stream.body_length = frame.body_length
        stream.remote_end = frame.body_length == 0
        self._streams[frame.stream_id] = stream
        return [RequestReceived(frame.stream_id, frame.method, frame.path, frame.headers, frame.body_length)]

    def _on_response(self, frame):
        if self.role != 'device':
            raise _error(ErrorCode.UNEXPECTED_MESSAGE, 'agent received a response')
        stream = self._streams.get(frame.stream_id)
        if stream is None:
            if not self._known(frame.stream_id):
                raise _error(ErrorCode.PROTOCOL_ERROR, 'response for an unknown stream')
            return []
        if stream.responded:
            raise _error(ErrorCode.PROTOCOL_ERROR, 'duplicate response')
        stream.responded = True
        content_type = dict(frame.headers).get('content-type', '')
        stream.event_stream = content_type.split(';', 1)[0].strip().lower() == EVENT_STREAM_TYPE
        if frame.end_stream:
            stream.remote_end = True
            self._maybe_finish(stream)
        return [ResponseReceived(frame.stream_id, frame.status, frame.headers, frame.end_stream)]

    def _on_data(self, frame):
        size = len(frame.data)
        self._conn_recv_window -= size
        if self._conn_recv_window < 0:
            raise _error(ErrorCode.FLOW_CONTROL_ERROR, 'connection window exceeded')
        stream = self._streams.get(frame.stream_id)
        if stream is None:
            if not self._known(frame.stream_id):
                raise _error(ErrorCode.PROTOCOL_ERROR, 'data for an unknown stream')
            self._credit_connection(size)   # late data for a cancelled stream
            return []
        if stream.remote_end or (self.role == 'device' and not stream.responded):
            raise _error(ErrorCode.PROTOCOL_ERROR, 'data outside a body')
        stream.recv_window -= size
        if stream.recv_window < 0:
            raise _error(ErrorCode.FLOW_CONTROL_ERROR, 'stream window exceeded')
        stream.body_seen += size
        stream.unacked += size
        self._conn_unacked += size
        if self.role == 'agent':
            complete = stream.body_seen == stream.body_length
            if stream.body_seen > stream.body_length or complete != frame.end_stream:
                raise _error(ErrorCode.PROTOCOL_ERROR, 'request body length mismatch')
        elif not stream.event_stream and stream.body_seen > MAX_RESPONSE_BODY:
            self._streams.pop(stream.id, None)
            self._control_queue.append(mux.encode_cancel(stream.id, ErrorCode.MESSAGE_TOO_LARGE))
            self._release(stream)
            return [StreamCancelled(stream.id, ErrorCode.MESSAGE_TOO_LARGE, False)]
        if frame.end_stream:
            stream.remote_end = True
        events = [DataReceived(frame.stream_id, frame.data, frame.end_stream)]
        self._maybe_finish(stream)
        return events
