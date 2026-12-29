// The established session (mirrors tatai/remote/session.py): AES-256-GCM records plus request/response
// stream multiplexing with credit-based flow control. Sans-I/O: queue operations synchronously, then
// `await drain()` for outgoing records and `await receive(record, now)` for incoming ones. Each
// direction is serialized internally so records are sealed and opened in sequence order.

import {
  CONNECTION_WINDOW, ErrorCode, EVENT_STREAM_TYPE, HEARTBEAT_SECONDS, IDLE_TIMEOUT_SECONDS, InnerType,
  MAX_CONCURRENT_STREAMS, MAX_DATA_CHUNK, MAX_INNER_MESSAGE_SIZE, MAX_PENDING_SEND, MAX_RECORD_PLAINTEXT,
  MAX_RECORDS_PER_DIRECTION, MAX_REQUEST_BODY, MAX_RESPONSE_BODY, MAX_SESSION_SECONDS, MAX_STREAM_ID, MAX_WINDOW,
  MuxType, RECORD_HEADER_SIZE, STREAM_WINDOW, TAG_SIZE,
} from './constants.js';
import { concat, toBytes, u64 } from './bytes.js';
import { aesGcmOpen, aesGcmSeal, importAesKey } from './crypto.js';
import { RelayProtocolError } from './errors.js';
import * as mux from './mux.js';
import { nonceFor } from './schedule.js';

const error = (code, detail) => new RelayProtocolError(code, detail);

// AES-256-GCM records: header = version || 0x20 || u64 seq (also the AAD); nonce = iv XOR seq.
export class RecordLayer {
  #sendKey; #sendIv; #recvKey; #recvIv;

  constructor(version, maxRecords, sendKey, sendIv, recvKey, recvIv) {
    this.version = version;
    this.maxRecords = maxRecords;
    this.sendSeq = 0;
    this.recvSeq = 0;
    this.#sendKey = sendKey;
    this.#sendIv = toBytes(sendIv).slice();
    this.#recvKey = recvKey;
    this.#recvIv = toBytes(recvIv).slice();
  }

  // Consumes `keys`: raw key bytes are imported as non-extractable CryptoKeys and then wiped.
  static async create(role, keys, version, maxRecords = MAX_RECORDS_PER_DIRECTION) {
    const [send, recv] = role === 'agent' ? [keys.a2d, keys.d2a] : [keys.d2a, keys.a2d];
    const layer = new RecordLayer(version, maxRecords, await importAesKey(send.key), send.iv, await importAesKey(recv.key), recv.iv);
    for (const direction of [keys.a2d, keys.d2a]) {
      direction.key.fill(0);
      direction.iv.fill(0);
    }
    return layer;
  }

  async seal(frame) {
    if (this.sendSeq >= this.maxRecords) throw error(ErrorCode.REKEY, 'record limit reached');
    if (frame.length > MAX_RECORD_PLAINTEXT) throw new RangeError('record plaintext too large');
    const seq = this.sendSeq++;
    const head = concat(Uint8Array.of(this.version, InnerType.RECORD), u64(seq));
    return concat(head, await aesGcmSeal(this.#sendKey, nonceFor(this.#sendIv, seq), frame, head));
  }

  async open(record) {
    const bytes = toBytes(record);
    if (bytes.length > MAX_INNER_MESSAGE_SIZE || bytes.length - RECORD_HEADER_SIZE - TAG_SIZE > MAX_RECORD_PLAINTEXT) {
      throw error(ErrorCode.MESSAGE_TOO_LARGE, 'record too large');
    }
    if (bytes.length < RECORD_HEADER_SIZE + TAG_SIZE) throw error(ErrorCode.PROTOCOL_ERROR, 'record too short');
    if (bytes[1] !== InnerType.RECORD) throw error(ErrorCode.UNEXPECTED_MESSAGE, 'expected a record');
    if (bytes[0] !== this.version) throw error(ErrorCode.PROTOCOL_ERROR, 'record version mismatch');
    const seq = new DataView(bytes.buffer, bytes.byteOffset + 2, 8).getBigUint64(0);
    if (seq !== BigInt(this.recvSeq) || seq >= BigInt(this.maxRecords)) throw error(ErrorCode.REPLAY_OR_REORDER, 'unexpected record sequence number');
    const plaintext = await aesGcmOpen(this.#recvKey, nonceFor(this.#recvIv, seq), bytes.subarray(RECORD_HEADER_SIZE),
      bytes.subarray(0, RECORD_HEADER_SIZE), ErrorCode.DECRYPT_FAILED);
    this.recvSeq++;
    return plaintext;
  }
}

class Stream {
  constructor(id) {
    this.id = id;
    this.sendWindow = STREAM_WINDOW;
    this.recvWindow = STREAM_WINDOW;
    this.pending = [];          // queued body chunks (Uint8Array)
    this.pendingBytes = 0;
    this.pendingEnd = false;
    this.localEnd = false;
    this.remoteEnd = false;
    this.queuedBytes = 0;
    this.endQueued = false;
    this.responded = false;
    this.bodyLength = 0;        // request body length declared by the device
    this.bodySent = 0;          // device: request body bytes queued
    this.bodySeen = 0;          // body bytes received
    this.eventStream = false;
    this.unacked = 0;
    this.consumed = 0;
  }

  takePending(size) {
    const out = new Uint8Array(size);
    let offset = 0;
    while (offset < size) {
      const head = this.pending[0];
      const n = Math.min(head.length, size - offset);
      out.set(head.subarray(0, n), offset);
      offset += n;
      if (n === head.length) this.pending.shift();
      else this.pending[0] = head.subarray(n);
    }
    this.pendingBytes -= size;
    return out;
  }
}

// Session events: { type: 'accepted' | 'request' | 'response' | 'data' | 'cancelled' | 'pong' | 'closed', ... }
export class SecureSession {
  #records; #controlQueue = []; #dataQueue = []; #streams = new Map();
  #sendChain = Promise.resolve(); #recvChain = Promise.resolve();
  #lastStream = 0; #connSendWindow = CONNECTION_WINDOW; #connRecvWindow = CONNECTION_WINDOW; #connUnacked = 0;
  #connQueuedBytes = 0;
  #connConsumed = 0; #pendingTotal = 0; #created; #lastSent; #lastReceived; #sentSinceTick = false; #pingCounter = 0n;
  #idleTimeout; #maxSessionSeconds;

  constructor(role, records, now, options = {}) {
    this.role = role;
    this.#records = records;
    this.version = records.version;
    this.state = role === 'agent' ? 'new' : 'awaitingAccept';
    this.closeCode = null;
    this.maxStreams = options.maxStreams ?? MAX_CONCURRENT_STREAMS;
    this.heartbeat = options.heartbeat ?? HEARTBEAT_SECONDS;
    this.#idleTimeout = options.idleTimeout ?? IDLE_TIMEOUT_SECONDS;
    this.#maxSessionSeconds = options.maxSessionSeconds ?? MAX_SESSION_SECONDS;
    this.#created = now;
    this.#lastSent = now;
    this.#lastReceived = now;
  }

  static async create(role, keys, version, now, options = {}) {
    if (role !== 'agent' && role !== 'device') throw new TypeError('role');
    const records = await RecordLayer.create(role, keys, version, options.maxRecords ?? MAX_RECORDS_PER_DIRECTION);
    return new SecureSession(role, records, now, options);
  }

  get isOpen() { return this.state === 'open'; }

  get hasPendingFrames() { return this.#controlQueue.length > 0 || this.#dataQueue.length > 0; }

  // ----- records ------------------------------------------------------------------------------------------

  // Seal control frames first, then up to the given number of DATA frames.
  drain(maxDataFrames = null) {
    const run = this.#sendChain.then(async () => {
      const out = [];
      const layer = this.#records;
      while (this.#controlQueue.length || (this.#dataQueue.length && (maxDataFrames === null || maxDataFrames > 0))) {
        if (layer.sendSeq >= layer.maxRecords) {
          this.#markClosed(ErrorCode.REKEY);
          break;
        }
        let frame = this.#controlQueue.shift();
        if (layer.sendSeq === layer.maxRecords - 1 && frame?.[0] !== MuxType.CLOSE) {
          frame = mux.encodeClose(ErrorCode.REKEY);
          this.#markClosed(ErrorCode.REKEY);
        } else if (!frame) {
          const [streamId, chunk, end] = this.#dataQueue.shift();
          frame = mux.encodeData(streamId, chunk, end);
          const stream = this.#streams.get(streamId);
          stream.queuedBytes -= chunk.length;
          this.#connQueuedBytes -= chunk.length;
          if (end) {
            stream.endQueued = false;
            this.#maybeFinish(stream);
          }
          if (maxDataFrames !== null) maxDataFrames--;
        }
        out.push(await layer.seal(frame));
        if (frame[0] === MuxType.CLOSE) break;
      }
      if (out.length) this.#sentSinceTick = true;
      return out;
    });
    this.#sendChain = run.catch(() => {});
    return run;
  }

  // Process one record; resolves to events. A protocol violation closes the session ('closed' event).
  receive(record, now) {
    const run = this.#recvChain.then(async () => {
      if (this.state === 'closed') return [];
      try {
        const frame = mux.parseFrame(await this.#records.open(record), this.version);
        this.#lastReceived = now;
        return this.#handle(frame);
      } catch (err) {
        if (err instanceof RelayProtocolError) return this.#fail(err.code);
        throw err;
      }
    });
    this.#recvChain = run.catch(() => {});
    return run;
  }

  // ----- lifecycle ----------------------------------------------------------------------------------------

  #markClosed(code) {
    this.state = 'closed';
    if (this.closeCode === null) this.closeCode = code;
    this.#controlQueue = [];
    this.#dataQueue = [];
    this.#streams.clear();
    this.#pendingTotal = 0;
    this.#connQueuedBytes = 0;
  }

  accept(agentName, nowMs) {
    if (this.role !== 'agent' || this.state !== 'new') throw new TypeError('accept is only valid once, on the agent');
    this.#controlQueue.push(mux.encodeAccept(agentName, this.maxStreams, this.heartbeat, Math.floor(nowMs)));
    this.state = 'open';
  }

  // Immediately end the session: unsent frames are dropped and CLOSE is the last record.
  close(code = ErrorCode.SHUTDOWN) {
    if (this.state === 'closed') return;
    this.#markClosed(code);
    this.#controlQueue.push(mux.encodeClose(code));
  }

  #fail(code) {
    this.close(code);
    return [{ type: 'closed', code, byPeer: false }];
  }

  tick(now) {
    if (this.state === 'closed') return [];
    if (this.#sentSinceTick) {
      this.#lastSent = now;
      this.#sentSinceTick = false;
    }
    if (now - this.#lastReceived >= this.#idleTimeout) return this.#fail(ErrorCode.TIMEOUT);
    if (this.role === 'agent' && now - this.#created >= this.#maxSessionSeconds) return this.#fail(ErrorCode.REKEY);
    if (this.state === 'open' && now - this.#lastSent >= this.heartbeat) {
      this.ping();
      this.#lastSent = now;
    }
    return [];
  }

  ping() {
    this.#requireOpen();
    this.#pingCounter += 1n;
    this.#controlQueue.push(mux.encodePing(u64(this.#pingCounter)));
  }

  sendChannelKey(scope, channelId, keyEpoch, channelKey, flags = 1) {
    this.#requireOpen();
    if (this.role !== 'agent' || this.version < 3) throw new TypeError('only a v3 agent sends channel keys');
    this.#controlQueue.push(mux.encodeChannelKey(scope, channelId, keyEpoch, channelKey, flags, this.version));
  }

  // ----- outbound streams -------------------------------------------------------------------------------

  #requireOpen() {
    if (this.state !== 'open') throw new TypeError('session is not open');
  }

  #stream(streamId) {
    const stream = this.#streams.get(streamId);
    if (!stream) throw new TypeError('unknown or closed stream');
    return stream;
  }

  get activeStreams() { return this.#streams.size; }

  // Device only. Returns the new stream id; send the body with sendData().
  openRequest(method, path, headers = [], bodyLength = 0) {
    this.#requireOpen();
    if (this.role !== 'device') throw new TypeError('only the device opens streams');
    if (this.#streams.size >= this.maxStreams) throw new TypeError('too many concurrent streams');
    if (!Number.isInteger(bodyLength) || bodyLength < 0 || bodyLength > MAX_REQUEST_BODY) throw new RangeError('request body too large');
    if (this.#lastStream >= MAX_STREAM_ID) throw new TypeError('stream ids exhausted; reconnect');
    const streamId = this.#lastStream + 1;
    const frame = mux.encodeRequest(streamId, method, path, headers, bodyLength, this.version);
    this.#lastStream = streamId;
    const stream = new Stream(streamId);
    stream.bodyLength = bodyLength;
    stream.localEnd = bodyLength === 0;
    this.#streams.set(streamId, stream);
    this.#controlQueue.push(frame);
    return streamId;
  }

  sendResponse(streamId, status, headers = [], endStream = false) {
    this.#requireOpen();
    const stream = this.#stream(streamId);
    if (this.role !== 'agent' || stream.responded) throw new TypeError('response already sent');
    this.#controlQueue.push(mux.encodeResponse(streamId, status, headers, endStream, this.version));
    stream.responded = true;
    if (endStream) {
      stream.localEnd = true;
      this.#maybeFinish(stream);
    }
  }

  // Queue body bytes. The device's request body ends automatically at its declared length.
  sendData(streamId, data, endStream = false) {
    this.#requireOpen();
    const stream = this.#stream(streamId);
    const bytes = toBytes(data);
    if (stream.localEnd || stream.pendingEnd) throw new TypeError('stream already ended');
    if (this.role === 'device') {
      if (stream.bodySent + bytes.length > stream.bodyLength) throw new RangeError('more data than the declared body length');
      stream.bodySent += bytes.length;
      endStream = stream.bodySent === stream.bodyLength;
    } else if (!stream.responded) {
      throw new TypeError('send the response head first');
    }
    if (this.#pendingTotal + bytes.length > MAX_PENDING_SEND) throw new RangeError('outbound buffer full');
    if (bytes.length) stream.pending.push(bytes.slice());
    stream.pendingBytes += bytes.length;
    stream.pendingEnd = endStream;
    this.#pendingTotal += bytes.length;
    this.#pump();
  }

  pendingBytes(streamId = null) {
    if (streamId === null) return this.#pendingTotal + this.#connQueuedBytes;
    const stream = this.#streams.get(streamId);
    return stream ? stream.pendingBytes + stream.queuedBytes : 0;
  }

  cancel(streamId, code = ErrorCode.CANCELLED) {
    if (this.state !== 'open') return;
    const stream = this.#streams.get(streamId);
    if (!stream) return;
    this.#streams.delete(streamId);
    this.#controlQueue.push(mux.encodeCancel(streamId, code));
    this.#release(stream);
  }

  // Report that `size` received body bytes were consumed; returns flow-control credit to the peer.
  ack(streamId, size) {
    if (!Number.isInteger(size) || size < 0 || size > this.#connUnacked) throw new RangeError('ack exceeds received data');
    if (this.state !== 'open') return;
    const stream = this.#streams.get(streamId);
    if (stream) {
      if (size > stream.unacked) throw new RangeError('ack exceeds received data');
      stream.unacked -= size;
      if (!stream.remoteEnd) {
        stream.consumed += size;
        if (stream.consumed >= STREAM_WINDOW / 2) {
          this.#controlQueue.push(mux.encodeWindow(streamId, stream.consumed));
          stream.recvWindow += stream.consumed;
          stream.consumed = 0;
        }
      }
    }
    this.#connUnacked -= size;
    this.#creditConnection(size);
  }

  #creditConnection(size) {
    this.#connConsumed += size;
    if (this.#connConsumed >= CONNECTION_WINDOW / 2) {
      this.#controlQueue.push(mux.encodeWindow(0, this.#connConsumed));
      this.#connRecvWindow += this.#connConsumed;
      this.#connConsumed = 0;
    }
  }

  #release(stream) {
    this.#pendingTotal -= stream.pendingBytes;
    stream.pending = [];
    stream.pendingBytes = 0;
    if (stream.queuedBytes || stream.endQueued) {
      this.#dataQueue = this.#dataQueue.filter(([streamId]) => streamId !== stream.id);
      this.#connQueuedBytes -= stream.queuedBytes;
      this.#connSendWindow += stream.queuedBytes;
      this.#pump();
    }
    if (stream.unacked) {
      this.#connUnacked -= stream.unacked;
      this.#creditConnection(stream.unacked);
      stream.unacked = 0;
    }
  }

  #maybeFinish(stream) {
    if (stream.localEnd && stream.remoteEnd && !stream.endQueued) this.#streams.delete(stream.id);
  }

  // Move pending bytes into DATA frames within the windows, one chunk per stream per pass.
  #pump() {
    let progress = true;
    while (progress) {
      progress = false;
      for (const stream of [...this.#streams.values()]) {
        if (stream.localEnd || (!stream.pendingBytes && !stream.pendingEnd)) continue;
        const size = Math.min(stream.pendingBytes, stream.sendWindow, this.#connSendWindow, MAX_DATA_CHUNK);
        if (size === 0 && stream.pendingBytes) continue;
        const chunk = stream.takePending(size);
        stream.sendWindow -= size;
        this.#connSendWindow -= size;
        stream.queuedBytes += size;
        this.#connQueuedBytes += size;
        this.#pendingTotal -= size;
        const end = stream.pendingEnd && !stream.pendingBytes;
        this.#dataQueue.push([stream.id, chunk, end]);
        progress = true;
        if (end) {
          stream.localEnd = true;
          stream.pendingEnd = false;
          stream.endQueued = true;
        }
      }
    }
  }

  // ----- inbound ------------------------------------------------------------------------------------------

  #known(streamId) { return streamId > 0 && streamId <= this.#lastStream; }

  #handle(frame) {
    const { type } = frame;
    if (this.state === 'awaitingAccept') {
      if (type === MuxType.ACCEPT) {
        this.state = 'open';
        this.maxStreams = Math.min(this.maxStreams, frame.maxStreams);
        this.heartbeat = frame.heartbeat;
        return [{ type: 'accepted', agentName: frame.agentName, maxStreams: frame.maxStreams, heartbeat: frame.heartbeat, agentTimeMs: frame.agentTimeMs }];
      }
      if (type === MuxType.CLOSE) return this.#peerClosed(frame.code);
      throw error(ErrorCode.UNEXPECTED_MESSAGE, 'expected ACCEPT');
    }
    if (this.state !== 'open') throw error(ErrorCode.UNEXPECTED_MESSAGE, 'session not accepted');
    switch (type) {
      case MuxType.CHANNEL_KEY:
        if (this.role !== 'device' || this.version < 3) throw error(ErrorCode.UNEXPECTED_MESSAGE, 'only a v3 device receives channel keys');
        return [{ type: 'channelKey', scope: frame.scope, channelId: frame.channelId, keyEpoch: frame.keyEpoch, channelKey: frame.channelKey, flags: frame.flags }];
      case MuxType.CLOSE: return this.#peerClosed(frame.code);
      case MuxType.PING: this.#controlQueue.push(mux.encodePong(frame.payload)); return [];
      case MuxType.PONG: return [{ type: 'pong', payload: frame.payload }];
      case MuxType.WINDOW: return this.#onWindow(frame);
      case MuxType.REQUEST: return this.#onRequest(frame);
      case MuxType.RESPONSE: return this.#onResponse(frame);
      case MuxType.DATA: return this.#onData(frame);
      case MuxType.CANCEL: {
        const stream = this.#streams.get(frame.streamId);
        if (!stream) {
          if (!this.#known(frame.streamId)) throw error(ErrorCode.PROTOCOL_ERROR, 'cancel for an unknown stream');
          return [];
        }
        this.#streams.delete(frame.streamId);
        this.#release(stream);
        return [{ type: 'cancelled', streamId: frame.streamId, code: frame.code, byPeer: true }];
      }
      default: throw error(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected frame');
    }
  }

  #peerClosed(code) {
    this.#markClosed(code);
    return [{ type: 'closed', code, byPeer: true }];
  }

  #onWindow(frame) {
    if (frame.streamId === 0) {
      this.#connSendWindow += frame.increment;
      if (this.#connSendWindow + this.#connQueuedBytes > MAX_WINDOW) throw error(ErrorCode.FLOW_CONTROL_ERROR, 'connection window overflow');
    } else {
      const stream = this.#streams.get(frame.streamId);
      if (!stream) {
        if (!this.#known(frame.streamId)) throw error(ErrorCode.PROTOCOL_ERROR, 'window for an unknown stream');
        return [];
      }
      stream.sendWindow += frame.increment;
      if (stream.sendWindow + stream.queuedBytes > MAX_WINDOW) throw error(ErrorCode.FLOW_CONTROL_ERROR, 'stream window overflow');
    }
    this.#pump();
    return [];
  }

  #onRequest(frame) {
    if (this.role !== 'agent') throw error(ErrorCode.UNEXPECTED_MESSAGE, 'device received a request');
    if (frame.streamId <= this.#lastStream) throw error(ErrorCode.PROTOCOL_ERROR, 'stream id not increasing');
    this.#lastStream = frame.streamId;
    if (frame.bodyLength > MAX_REQUEST_BODY) {
      this.#controlQueue.push(mux.encodeCancel(frame.streamId, ErrorCode.MESSAGE_TOO_LARGE));
      return [];
    }
    if (this.#streams.size >= this.maxStreams) {
      this.#controlQueue.push(mux.encodeCancel(frame.streamId, ErrorCode.REFUSED_STREAM));
      return [];
    }
    const stream = new Stream(frame.streamId);
    stream.bodyLength = frame.bodyLength;
    stream.remoteEnd = frame.bodyLength === 0;
    this.#streams.set(frame.streamId, stream);
    return [{ type: 'request', streamId: frame.streamId, method: frame.method, path: frame.path, headers: frame.headers, bodyLength: frame.bodyLength }];
  }

  #onResponse(frame) {
    if (this.role !== 'device') throw error(ErrorCode.UNEXPECTED_MESSAGE, 'agent received a response');
    const stream = this.#streams.get(frame.streamId);
    if (!stream) {
      if (!this.#known(frame.streamId)) throw error(ErrorCode.PROTOCOL_ERROR, 'response for an unknown stream');
      return [];
    }
    if (stream.responded) throw error(ErrorCode.PROTOCOL_ERROR, 'duplicate response');
    stream.responded = true;
    const contentType = frame.headers.find(([name]) => name === 'content-type')?.[1] ?? '';
    stream.eventStream = contentType.split(';')[0].trim().toLowerCase() === EVENT_STREAM_TYPE;
    if (frame.endStream) {
      stream.remoteEnd = true;
      this.#maybeFinish(stream);
    }
    return [{ type: 'response', streamId: frame.streamId, status: frame.status, headers: frame.headers, endStream: frame.endStream }];
  }

  #onData(frame) {
    const size = frame.data.length;
    this.#connRecvWindow -= size;
    if (this.#connRecvWindow < 0) throw error(ErrorCode.FLOW_CONTROL_ERROR, 'connection window exceeded');
    const stream = this.#streams.get(frame.streamId);
    if (!stream) {
      if (!this.#known(frame.streamId)) throw error(ErrorCode.PROTOCOL_ERROR, 'data for an unknown stream');
      this.#creditConnection(size);
      return [];
    }
    if (stream.remoteEnd || (this.role === 'device' && !stream.responded)) throw error(ErrorCode.PROTOCOL_ERROR, 'data outside a body');
    stream.recvWindow -= size;
    if (stream.recvWindow < 0) throw error(ErrorCode.FLOW_CONTROL_ERROR, 'stream window exceeded');
    stream.bodySeen += size;
    stream.unacked += size;
    this.#connUnacked += size;
    if (this.role === 'agent') {
      const complete = stream.bodySeen === stream.bodyLength;
      if (stream.bodySeen > stream.bodyLength || complete !== frame.endStream) throw error(ErrorCode.PROTOCOL_ERROR, 'request body length mismatch');
    } else if (!stream.eventStream && stream.bodySeen > MAX_RESPONSE_BODY) {
      this.#streams.delete(stream.id);
      this.#controlQueue.push(mux.encodeCancel(stream.id, ErrorCode.MESSAGE_TOO_LARGE));
      this.#release(stream);
      return [{ type: 'cancelled', streamId: stream.id, code: ErrorCode.MESSAGE_TOO_LARGE, byPeer: false }];
    }
    if (frame.endStream) stream.remoteEnd = true;
    const events = [{ type: 'data', streamId: frame.streamId, data: frame.data, endStream: frame.endStream }];
    this.#maybeFinish(stream);
    return events;
  }
}
