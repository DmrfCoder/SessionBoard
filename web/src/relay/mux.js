// Codec for the multiplexing frames carried inside encrypted records (mirrors tatai/remote/mux.py).

import {
  BrokerScope, BrokerGrantFlags,
  ErrorCode, FLAG_END_STREAM, MAX_HEADER_NAME, MAX_HEADER_VALUE, MAX_HEADERS, MAX_PATH_BYTES, MAX_RECORD_PLAINTEXT,
  MAX_STREAM_ID, MAX_WINDOW, METHOD_NAMES, METHODS, MuxType, PING_SIZE, requestHeadersFor, responseHeadersFor,
} from './constants.js';
import { Reader, asciiBytes, asciiText, concat, nameField, readName, toBytes, u8, u16, u32, u64 } from './bytes.js';
import { RelayProtocolError } from './errors.js';

const protocolError = (detail) => new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, detail);
const printable = (bytes) => bytes.every((b) => b >= 0x20 && b <= 0x7e);
const HEADER_NAME = new RegExp(`^[a-z0-9-]{1,${MAX_HEADER_NAME}}$`);

function encodeHeaders(headers, allowed) {
  const list = Array.from(headers, ([name, value]) => [String(name), String(value)]);
  if (list.length > MAX_HEADERS) throw new TypeError('too many headers');
  const seen = new Set();
  const parts = [u8(list.length)];
  for (const [name, value] of list) {
    const nameBytes = asciiBytes(name);
    const valueBytes = asciiBytes(value);
    if (!allowed.includes(name) || seen.has(name) || valueBytes.length > MAX_HEADER_VALUE || !printable(valueBytes)) {
      throw new TypeError('header not allowed');
    }
    seen.add(name);
    parts.push(u8(nameBytes.length), nameBytes, u16(valueBytes.length), valueBytes);
  }
  return concat(...parts);
}

function readHeaders(reader, allowed) {
  const count = reader.u8();
  if (count > MAX_HEADERS) throw protocolError('too many headers');
  const headers = [];
  const seen = new Set();
  for (let i = 0; i < count; i++) {
    const nameBytes = reader.take(reader.u8());
    const valueBytes = reader.take(reader.u16());
    const name = asciiText(nameBytes);
    if (!HEADER_NAME.test(name) || valueBytes.length > MAX_HEADER_VALUE || !printable(valueBytes)) throw protocolError('malformed header');
    if (!allowed.includes(name) || seen.has(name)) throw protocolError('header not allowed');
    seen.add(name);
    headers.push([name, asciiText(valueBytes)]);
  }
  return headers;
}

const validPath = (bytes) => bytes.length >= 1 && bytes.length <= MAX_PATH_BYTES && bytes[0] === 0x2f
  && bytes.every((b) => b >= 0x21 && b <= 0x7e && b !== 0x23);

const head = (type, streamId) => concat(u8(type), u32(streamId));

export const encodeAccept = (agentName, maxStreams, heartbeat, agentTimeMs) =>
  concat(head(MuxType.ACCEPT, 0), u16(maxStreams), u16(heartbeat), u64(agentTimeMs), nameField(agentName));
export const encodeClose = (code) => concat(head(MuxType.CLOSE, 0), u16(code));
export function encodePing(payload) {
  if (toBytes(payload).length !== PING_SIZE) throw new TypeError('ping payload size');
  return concat(head(MuxType.PING, 0), payload);
}
export const encodePong = (payload) => concat(head(MuxType.PONG, 0), payload);
export function encodeWindow(streamId, increment) {
  if (!Number.isInteger(increment) || increment < 1 || increment > MAX_WINDOW) throw new RangeError('window increment');
  return concat(head(MuxType.WINDOW, streamId), u32(increment));
}
export function encodeRequest(streamId, method, path, headers, bodyLength, version = 1) {
  const pathBytes = asciiBytes(path);
  if (!(method in METHODS) || !validPath(pathBytes) || streamId < 1 || streamId > MAX_STREAM_ID) throw new TypeError('invalid request');
  return concat(head(MuxType.REQUEST, streamId), u8(METHODS[method]), u32(bodyLength), u16(pathBytes.length), pathBytes,
    encodeHeaders(headers, requestHeadersFor(version)));
}
export function encodeResponse(streamId, status, headers, endStream, version = 1) {
  if (!Number.isInteger(status) || status < 100 || status > 599) throw new TypeError('invalid status');
  return concat(head(MuxType.RESPONSE, streamId), u16(status), u8(endStream ? FLAG_END_STREAM : 0),
    encodeHeaders(headers, responseHeadersFor(version)));
}
export const encodeData = (streamId, data, endStream) => concat(head(MuxType.DATA, streamId), u8(endStream ? FLAG_END_STREAM : 0), data);
export const encodeCancel = (streamId, code) => concat(head(MuxType.CANCEL, streamId), u16(code));

function readFlags(reader) {
  const flags = reader.u8();
  if (flags & ~FLAG_END_STREAM) throw protocolError('unknown flags');
  return Boolean(flags & FLAG_END_STREAM);
}

export function parseFrame(data, version = 1) {
  const bytes = toBytes(data);
  if (bytes.length > MAX_RECORD_PLAINTEXT) throw new RelayProtocolError(ErrorCode.MESSAGE_TOO_LARGE, 'record plaintext too large');
  const reader = new Reader(bytes);
  const type = reader.u8();
  const streamId = reader.u32();
  if ([MuxType.ACCEPT, MuxType.CLOSE, MuxType.PING, MuxType.PONG, MuxType.CHANNEL_KEY].includes(type) && streamId !== 0) throw protocolError('connection frame on a stream');
  if ([MuxType.REQUEST, MuxType.RESPONSE, MuxType.DATA, MuxType.CANCEL].includes(type) && streamId === 0) throw protocolError('stream frame on stream 0');
  let frame;
  switch (type) {
    case MuxType.ACCEPT: {
      const maxStreams = reader.u16();
      const heartbeat = reader.u16();
      const agentTimeMs = Number(reader.u64());
      const agentName = readName(reader);
      if (maxStreams < 1 || maxStreams > 256 || heartbeat < 5 || heartbeat > 300) throw protocolError('invalid session parameters');
      frame = { type, streamId, maxStreams, heartbeat, agentTimeMs, agentName };
      break;
    }
    case MuxType.CHANNEL_KEY: {
      if (version < 3) throw protocolError('channel key requires v3');
      frame = { type, streamId, scope: reader.u8(), channelId: reader.take(16), keyEpoch: reader.u64(), channelKey: reader.take(32), flags: reader.u8() };
      checkChannelKey(frame.scope, frame.flags);
      break;
    }
    case MuxType.CLOSE:
    case MuxType.CANCEL:
      frame = { type, streamId, code: reader.u16() };
      break;
    case MuxType.PING:
    case MuxType.PONG:
      frame = { type, streamId, payload: reader.take(PING_SIZE) };
      break;
    case MuxType.WINDOW: {
      const increment = reader.u32();
      if (increment < 1 || increment > MAX_WINDOW) throw new RelayProtocolError(ErrorCode.FLOW_CONTROL_ERROR, 'invalid window increment');
      frame = { type, streamId, increment };
      break;
    }
    case MuxType.REQUEST: {
      const method = METHOD_NAMES[reader.u8()];
      const bodyLength = reader.u32();
      const pathBytes = reader.take(reader.u16());
      if (!method || !validPath(pathBytes)) throw protocolError('invalid request line');
      frame = { type, streamId, method, bodyLength, path: asciiText(pathBytes), headers: readHeaders(reader, requestHeadersFor(version)) };
      break;
    }
    case MuxType.RESPONSE: {
      const status = reader.u16();
      if (status < 100 || status > 599) throw protocolError('invalid status');
      const endStream = readFlags(reader);
      frame = { type, streamId, status, endStream, headers: readHeaders(reader, responseHeadersFor(version)) };
      break;
    }
    case MuxType.DATA: {
      const endStream = readFlags(reader);
      return { type, streamId, endStream, data: reader.rest() };
    }
    default:
      throw protocolError('unknown frame type');
  }
  reader.end();
  return frame;
}

function checkChannelKey(scope, flags) {
  if (!Object.values(BrokerScope).includes(scope) || !Number.isInteger(flags) || ![BrokerGrantFlags.READ, BrokerGrantFlags.REVOKE].includes(flags)) throw protocolError('invalid channel key');
}
export function encodeChannelKey(scope, channelId, keyEpoch, channelKey, flags = BrokerGrantFlags.READ, version = 3) {
  if (version < 3) throw protocolError('channel key requires v3');
  checkChannelKey(scope, flags);
  if (toBytes(channelId).length !== 16 || toBytes(channelKey).length !== 32) throw protocolError('invalid channel key size');
  if (typeof keyEpoch !== 'bigint' && !Number.isSafeInteger(keyEpoch)) throw protocolError('unsafe epoch');
  return concat(head(MuxType.CHANNEL_KEY, 0), u8(scope), channelId, u64(keyEpoch), channelKey, u8(flags));
}
