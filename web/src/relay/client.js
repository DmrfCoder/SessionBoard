// Device-side driver for one client link to the relay: pairing, handshake, and HTTP-like requests over the
// encrypted session. Network-agnostic: the caller supplies `link` ({ send(bytes), close(code) }) and feeds
// every incoming WebSocket message to `receive(bytes)`; `linkClosed(code)` reports a closed socket.

import { BrokerGrantFlags, BrokerSubFlags, CLIENT_LINK_PING_SECONDS, EnvelopeType, ErrorCode, HEARTBEAT_SECONDS, InnerType, SUPPORTED_VERSIONS } from './constants.js';
import { b64urlDecode, b64urlEncode, concat, toBytes, toHex } from './bytes.js';
import { constantTimeEqual, generateIdentity, identityFromKeys, systemRandomness } from './crypto.js';
import { encodeClientBrokerSub, encodeClientData, encodeClientOpen, encodeClientOpenSlug, encodePing, parseEnvelope } from './envelope.js';
import { RelayProtocolError } from './errors.js';
import { DeviceHandshake } from './handshake.js';
import { parseAlert, peekType } from './messages.js';
import { DevicePairing, parsePairingLink } from './pairing.js';
import { deviceIdFor, formatVerificationCode } from './schedule.js';
import { SecureSession } from './session.js';
import { GuestShareAuth, parseShareLink } from './share_auth.js';
import { DevicePinUnlock } from './spake2.js';

const encoder = new TextEncoder();

// A Blob body is read in slices and handed to the session only while the stream's queued bytes stay
// below the high-water mark (specification 8.3: the I/O layer applies backpressure to its data source),
// so an 8 MiB upload never sits in memory twice.
// Carries upload observers through the shared stream opener without changing protocol headers.
const uploadObservers = new WeakMap();
export function observeBlobUpload(body, callback) {
  if (!body || typeof body !== 'object' || typeof callback !== 'function') return () => {};
  uploadObservers.set(body, callback);
  return () => { if (uploadObservers.get(body) === callback) uploadObservers.delete(body); };
}

const BLOB_SLICE = 256 * 1024;
const BLOB_HIGH_WATER = 1024 * 1024;
const RECENT_PEER_FRAME_SECONDS = 3;

const isBlob = (body) => typeof Blob !== 'undefined' && body instanceof Blob;

function bodyBytes(body) {
  if (body === null || body === undefined) return null;
  if (typeof body === 'string') return encoder.encode(body);
  return toBytes(body);
}

function abortReason(signal) {
  if (signal.reason !== undefined) return signal.reason;
  return typeof DOMException === 'function' ? new DOMException('The operation was aborted.', 'AbortError') : new Error('AbortError');
}

function headerList(headers) {
  const entries = headers instanceof Map || Array.isArray(headers) ? [...headers] : Object.entries(headers ?? {});
  return entries.map(([name, value]) => [String(name).toLowerCase(), String(value)]);
}

function closedError(code, authenticated) {
  const err = new RelayProtocolError(code, authenticated ? 'closed by the computer' : 'connection closed');
  err.authenticated = authenticated;
  return err;
}

class ResponseStream {
  #loaded = 0; #total = 0;
  #controls; #chunks = []; #done = false; #error = null; #aborted = false; #wake = null; #resolve; #reject;

  constructor(controls) {
    this.#controls = controls;
    this.response = new Promise((resolve, reject) => {
      this.#resolve = resolve;
      this.#reject = reject;
    });
    this.response.catch(() => {});
  }

  #notify() {
    const wake = this.#wake;
    this.#wake = null;
    wake?.();
  }

  onResponse(event) {
    this.#total = Number(new Map(event.headers).get('content-length')) || 0;
    if (event.endStream) this.#done = true;
    this.#resolve(new RelayResponse(this, event));
  }

  onData(event) {
    if (event.data.length) this.#chunks.push(event.data);
    if (event.endStream) this.#done = true;
    this.#notify();
  }

  fail(err) {
    if (this.#done && !this.#chunks.length) return;
    this.#error = err;
    this.#reject(err);
    this.#notify();
  }

  // The response body has been received in full (nothing more will arrive).
  get complete() { return this.#done && !this.#aborted; }

  // AbortSignal: before the head the response promise rejects with `reason`; afterwards reading the body
  // does. Either way the stream is cancelled. A body that already arrived in full is not affected (fetch).
  abort(reason) {
    if (this.#aborted || (this.#done && !this.#error)) return;
    this.#aborted = true;
    this.#error = reason;
    this.#reject(reason);
    this.#chunks = [];
    if (!this.#done) {
      this.#done = true;
      this.#controls.cancel();
    }
    this.#notify();
  }

  async read() {
    for (;;) {
      if (this.#aborted) throw this.#error;
      if (this.#chunks.length) {
        const chunk = this.#chunks.shift();
        this.#controls.ack(chunk.length);
        this.#loaded += chunk.length;
        try { this.#controls.onDownloadProgress?.({loaded: this.#loaded, total: this.#total}); } catch {}
        return { value: chunk, done: false };
      }
      if (this.#done) return { value: undefined, done: true };
      if (this.#error) throw this.#error;
      await new Promise((resolve) => { this.#wake = resolve; });
    }
  }

  cancel() {
    if (this.#done) return;
    this.#done = true;
    this.#chunks = [];
    this.#controls.cancel();
    this.#notify();
  }
}

export class RelayResponse {
  #stream;

  constructor(stream, event) {
    this.#stream = stream;
    this.status = event.status;
    this.ok = event.status >= 200 && event.status < 300;
    this.headers = new Map(event.headers);
  }

  // Async iterator over body chunks; reading returns flow-control credit, so slow readers apply backpressure.
  get body() {
    const stream = this.#stream;
    return {
      [Symbol.asyncIterator]() {
        return { next: () => stream.read(), return: async () => { stream.cancel(); return { value: undefined, done: true }; } };
      },
    };
  }

  async arrayBuffer() {
    const chunks = [];
    for await (const chunk of this.body) chunks.push(chunk);
    return concat(...chunks).buffer;
  }

  async text() {
    return new TextDecoder().decode(await this.arrayBuffer());
  }

  async json() {
    return JSON.parse(await this.text());
  }

  cancel() {
    this.#stream.cancel();
  }
}

export class RelayClient {
  #link; #store; #randomness; #versions; #clock;
  #chain = Promise.resolve(); #out = Promise.resolve();
  #inbox = []; #waiters = []; #opened = null; #accept = null;
  #session = null; #streams = new Map(); #linkClosed = false; #lastLinkSend = 0; #linkPings = 0n; #progress = [];

  #brokerChannels = new Map(); #brokerEpochs = new Map(); #channelKeyWork = [];
  #lastPeerFrameAt = -Infinity; #probe = null;

  constructor({ link, store, randomness = systemRandomness, versions = SUPPORTED_VERSIONS, clock = () => Date.now() / 1000, onChannelKey = null, onBrokerEnvelope = null }) {
    this.#link = link;
    this.#store = store;
    this.#randomness = randomness;
    this.#versions = versions;
    this.#clock = clock;
    this.phase = 'idle';
    this.closeCode = null;
    this.onclose = null;
    this.onChannelKey = onChannelKey;
    this.onBrokerEnvelope = onBrokerEnvelope;
  }

  get version() { return this.#session?.version ?? 1; }

  // ----- transport side -----------------------------------------------------------------------------------

  receive(bytes) {
    const data = toBytes(bytes).slice();
    this.#chain = this.#chain.then(() => this.#process(data)).catch((err) => this.#fatal(err));
  }

  linkClosed(code = ErrorCode.SHUTDOWN) {
    this.#chain = this.#chain.then(() => {
      this.#linkClosed = true;
      this.#terminate(code, false);
    });
  }

  #send(bytes) {
    if (this.#linkClosed) return;
    this.#lastLinkSend = this.#clock();
    this.#link.send(bytes);
  }

  async #process(bytes) {
    if (this.phase === 'closed') return;
    const envelope = parseEnvelope(bytes);
    switch (envelope.type) {
      case EnvelopeType.CLIENT_OPENED:
        this.#opened?.resolve(null);
        this.#opened = null;
        return;
      case EnvelopeType.CLIENT_SLUG_OPENED:
        this.#opened?.resolve(envelope.agentId);
        this.#opened = null;
        return;
      case EnvelopeType.ERROR:
        this.#terminate(envelope.code, false);
        return;
      case EnvelopeType.PING:
        this.#send(encodePing(EnvelopeType.PONG, envelope.payload));
        return;
      case EnvelopeType.PONG:
        return;
      case EnvelopeType.CLIENT_BROKER_DATA:
      case EnvelopeType.CLIENT_BROKER_SYNC: {
        const grant = this.#brokerChannels.get(toHex(envelope.channelId));
        if (this.phase !== 'session' || this.version < 3 || !grant) throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unauthorized broker envelope');
        if (envelope.keyEpoch !== undefined && envelope.keyEpoch !== grant.keyEpoch) return;
        await this.onBrokerEnvelope?.(envelope);
        return;
      }
      case EnvelopeType.CLIENT_DATA:
        await this.#onInner(envelope.payload);
        return;
      default:
        throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected envelope');
    }
  }

  async #onInner(payload) {
    if (this.phase !== 'session') {
      const waiter = this.#waiters.shift();
      if (waiter) waiter.resolve(payload);
      else this.#inbox.push(payload);
      return;
    }
    const [, type] = peekType(payload);
    if (type === InnerType.ALERT) {
      this.#terminate(parseAlert(payload), false);
      return;
    }
    const events = await this.#session.receive(payload, this.#clock());
    if (this.#session.isOpen) {
      this.#lastPeerFrameAt = this.#clock();
      this.#probe?.finish(true);
    }
    await this.#flush();
    this.#dispatch(events);
    await Promise.all(this.#channelKeyWork.splice(0));
    this.#wakeProgress();
  }

  // Uploads waiting for flow-control credit re-check after every incoming record and when the link ends.
  #wakeProgress() {
    for (const wake of this.#progress.splice(0)) wake();
  }

  #nextProgress() {
    return new Promise((resolve) => this.#progress.push(resolve));
  }

  #fatal(err) {
    this.#terminate(err instanceof RelayProtocolError ? err.code : ErrorCode.INTERNAL_ERROR, false);
  }

  #terminate(code, authenticated) {
    if (this.phase === 'closed') return;
    this.phase = 'closed';
    this.closeCode = code;
    this.#probe?.finish(false);
    const err = closedError(code, authenticated);
    for (const waiter of this.#waiters.splice(0)) waiter.reject(err);
    this.#opened?.reject(err);
    this.#accept?.reject(err);
    this.#opened = this.#accept = null;
    for (const stream of this.#streams.values()) stream.fail(err);
    this.#streams.clear();
    for (const grant of this.#brokerChannels.values()) grant.channelKey.fill(0);
    this.#brokerChannels.clear();
    this.#brokerEpochs.clear();
    this.#wakeProgress();
    if (!this.#linkClosed) {
      this.#linkClosed = true;
      try { this.#link.close?.(4000 + code); } catch { /* already closed */ }
    }
    this.onclose?.(code, { authenticated });
  }

  #nextInner() {
    if (this.#inbox.length) return Promise.resolve(this.#inbox.shift());
    if (this.phase === 'closed') return Promise.reject(closedError(this.closeCode, false));
    return new Promise((resolve, reject) => this.#waiters.push({ resolve, reject }));
  }

  async #expect(...kinds) {
    const payload = await this.#nextInner();
    const [, type] = peekType(payload);
    if (type === InnerType.ALERT) throw closedError(parseAlert(payload), false);
    if (!kinds.includes(type)) throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected message');
    return payload;
  }

  #sendInner(payload) {
    this.#send(encodeClientData(payload));
  }

  #flush() {
    const run = this.#out.then(async () => {
      if (!this.#session) return;
      for (const record of await this.#session.drain()) this.#send(encodeClientData(record));
    });
    this.#out = run.catch(() => {});
    return run;
  }

  #dispatch(events) {
    for (const event of events) {
      if (event.type === 'accepted') {
        this.#accept?.resolve({ agentName: event.agentName, maxStreams: event.maxStreams, heartbeat: event.heartbeat, agentTimeMs: event.agentTimeMs });
        this.#accept = null;
      } else if (event.type === 'channelKey') {
        const id = toHex(event.channelId), previous = this.#brokerChannels.get(id), latest = this.#brokerEpochs.get(id);
        if (latest && (event.keyEpoch < latest.keyEpoch || (latest.revoked && event.keyEpoch === latest.keyEpoch))) continue;
        if (previous && (previous.scope !== event.scope || (!(event.flags & BrokerGrantFlags.REVOKE) && event.keyEpoch === previous.keyEpoch && !constantTimeEqual(previous.channelKey, event.channelKey)))) {
          throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'inconsistent broker channel key');
        }
        this.#brokerEpochs.set(id, { keyEpoch: event.keyEpoch, revoked: Boolean(event.flags & BrokerGrantFlags.REVOKE) });
        previous?.channelKey.fill(0);
        if (event.flags & BrokerGrantFlags.REVOKE) this.#brokerChannels.delete(id);
        else this.#brokerChannels.set(id, { keyEpoch: event.keyEpoch, channelKey: event.channelKey.slice(), scope: event.scope });
        // Callback work is sequenced before processing the next outer envelope.
        this.#channelKeyWork.push(Promise.resolve(this.onChannelKey?.(event)));
      } else if (event.type === 'response') {
        this.#streams.get(event.streamId)?.onResponse(event);
        if (event.endStream) this.#streams.delete(event.streamId);
      } else if (event.type === 'data') {
        const stream = this.#streams.get(event.streamId);
        stream?.onData(event);
        if (event.endStream) this.#streams.delete(event.streamId);
      } else if (event.type === 'cancelled') {
        this.#streams.get(event.streamId)?.fail(closedError(event.code, true));
        this.#streams.delete(event.streamId);
      } else if (event.type === 'closed') {
        this.#terminate(event.code, event.byPeer);
      }
    }
  }

  async #guard(action) {
    try {
      return await action();
    } catch (err) {
      this.#fatal(err);
      throw err;
    }
  }

  // ----- public API ---------------------------------------------------------------------------------------

  sendBrokerSub(channelId, topicId, sinceSeq = 0n, flags = BrokerSubFlags.SUBSCRIBE) {
    if (this.phase !== 'session' || this.version < 3 || this.#linkClosed || !this.#brokerChannels.has(toHex(channelId))) {
      throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'broker channel not authorized');
    }
    this.#send(encodeClientBrokerSub(channelId, topicId, sinceSeq, flags));
  }

  async open(agentId) {
    if (this.phase !== 'idle') throw new TypeError('link already opened');
    this.phase = 'opening';
    const id = typeof agentId === 'string' ? b64urlDecode(agentId, 32) : toBytes(agentId);
    const opened = new Promise((resolve, reject) => { this.#opened = { resolve, reject }; });
    this.#send(encodeClientOpen(id));
    await opened;
    this.phase = 'open';
  }

  async openBySlug(slug) {
    if (this.phase !== 'idle') throw new TypeError('link already opened');
    this.phase = 'opening';
    const opened = new Promise((resolve, reject) => { this.#opened = { resolve, reject }; });
    this.#send(encodeClientOpenSlug(slug));
    const agentId = await opened;
    this.phase = 'open';
    return agentId;
  }

  // Unlock and register this browser via custom URL slug + 6-digit PIN (SPAKE2); stores persistent device key.
  async unlockWithPin(slug, pin, deviceName, {expectedAgentId = ''} = {}) {
    let relayAgentId = null;
    if (this.phase === 'idle') relayAgentId = await this.openBySlug(slug);
    if (this.phase !== 'open') throw new TypeError('link not ready for PIN unlock');
    this.phase = 'pairing';
    return this.#guard(async () => {
      const assertExpectedAgent = (id) => {
        if (expectedAgentId && b64urlEncode(id) !== expectedAgentId) {
          const error = new RelayProtocolError(ErrorCode.HANDSHAKE_FAILED, 'discovered agent id mismatch');
          error.userMessage = '这台电脑的身份已变化，请确认专属链接后重新添加。';
          throw error;
        }
      };
      if (relayAgentId) assertExpectedAgent(relayAgentId);
      const identity = await generateIdentity();
      const flow = new DevicePinUnlock(slug, pin, identity, deviceName, this.#randomness);
      this.#sendInner(await flow.start());
      this.#sendInner(await flow.receiveReply(await this.#expect(InnerType.PIN_REPLY)));
      const result = await flow.receiveDone(await this.#expect(InnerType.PIN_DONE));
      if (result.status !== ErrorCode.OK) throw closedError(result.status, true);
      if (relayAgentId && !constantTimeEqual(relayAgentId, result.agentId)) {
        throw new RelayProtocolError(ErrorCode.HANDSHAKE_FAILED, 'relay agent id mismatch');
      }
      assertExpectedAgent(result.agentId);
      const record = {
        agentId: b64urlEncode(result.agentId),
        slug: result.slug,
        agentPublic: result.agentPublic,
        agentName: result.agentName,
        deviceId: b64urlEncode(await deviceIdFor(identity.publicRaw)),
        devicePublic: identity.publicRaw,
        devicePrivateKey: identity.privateKey,
        pairedAt: Date.now(),
      };
      await this.#store.put(record);
      this.phase = 'open';
      return record;
    });
  }

  // Pair from the QR link; stores and returns the pairing record. The link may then go on to connect().
  // When the computer asks its user to confirm, `onConfirmationRequired({ code, display, timeoutSeconds })` is
  // called: show `display` (e.g. "042 917") and ask the user to check it matches the computer's screen. While
  // waiting, call tick() about once a second so the relay link stays alive.
  async pair(linkText, deviceName, { onConfirmationRequired = null } = {}) {
    const link = parsePairingLink(linkText);
    if (this.phase === 'idle') await this.open(link.agentId);
    if (this.phase !== 'open') throw new TypeError('link not ready for pairing');
    this.phase = 'pairing';
    return this.#guard(async () => {
      const identity = await generateIdentity();
      const flow = new DevicePairing(link, identity, deviceName, this.#randomness, this.#versions);
      this.#sendInner(await flow.start());
      this.#sendInner(await flow.receiveReply(await this.#expect(InnerType.PAIR_REPLY)));
      let next = await this.#expect(InnerType.PAIR_WAIT, InnerType.PAIR_DONE);
      if (next[1] === InnerType.PAIR_WAIT) {
        const timeoutSeconds = await flow.receiveWait(next);
        this.phase = 'awaitingConfirmation';
        const code = flow.verificationCode;
        onConfirmationRequired?.({ code, display: formatVerificationCode(code), timeoutSeconds });
        next = await this.#expect(InnerType.PAIR_DONE);
      }
      const result = await flow.receiveDone(next);
      if (result.status !== ErrorCode.OK) throw closedError(result.status, true);
      const record = {
        agentId: b64urlEncode(link.agentId), agentPublic: result.agentPublic, agentName: result.agentName,
        deviceId: b64urlEncode(await deviceIdFor(identity.publicRaw)), devicePublic: identity.publicRaw,
        devicePrivateKey: identity.privateKey, pairedAt: Date.now(),
      };
      await this.#store.put(record);
      this.phase = 'open';
      return record;
    });
  }

  // Handshake with a paired computer; resolves with the agent's ACCEPT parameters.
  async connect(agentId) {
    const id = typeof agentId === 'string' ? agentId : b64urlEncode(agentId);
    const record = await this.#store.get(id);
    if (!record) throw new TypeError('this browser is not paired with that computer');
    if (this.phase === 'idle') await this.open(id);
    if (this.phase !== 'open') throw new TypeError('link not ready for a handshake');
    this.phase = 'handshaking';
    return this.#guard(async () => {
      const identity = identityFromKeys(record.devicePrivateKey, record.devicePublic);
      const flow = await DeviceHandshake.create(b64urlDecode(id, 32), record.agentPublic, identity, this.#randomness, this.#versions);
      this.#sendInner(await flow.start());
      this.#sendInner(await flow.receiveReply(await this.#expect(InnerType.HELLO_REPLY)));
      this.#session = await SecureSession.create('device', flow.result.keys, flow.result.version, this.#clock());
      const accepted = new Promise((resolve, reject) => { this.#accept = { resolve, reject }; });
      // Switch to session mode in arrival order: anything buffered meanwhile goes through the session first.
      this.#chain = this.#chain.then(async () => {
        if (this.phase === 'closed') return;
        this.phase = 'session';
        for (const payload of this.#inbox.splice(0)) await this.#onInner(payload);
      }).catch((err) => this.#fatal(err));
      return accepted;
    });
  }

  // Handshake as an isolated single-session share guest (no persistent device key stored).
  async connectShare(linkText, { passcode = '', nickname = '' } = {}) {
    const link = typeof linkText === 'string' ? parseShareLink(linkText) : linkText;
    if (this.phase === 'idle') await this.open(link.agentId);
    if (this.phase !== 'open') throw new TypeError('link not ready for a share handshake');
    this.phase = 'handshaking';
    return this.#guard(async () => {
      const flow = new GuestShareAuth(link, this.#randomness, { passcode, nickname, versions: this.#versions });
      this.#sendInner(await flow.start());
      this.#sendInner(await flow.receiveReply(await this.#expect(InnerType.SHARE_REPLY)));
      this.#session = await SecureSession.create('device', flow.result.keys, flow.result.version, this.#clock());
      const accepted = new Promise((resolve, reject) => { this.#accept = { resolve, reject }; });
      this.#chain = this.#chain.then(async () => {
        if (this.phase === 'closed') return;
        this.phase = 'session';
        for (const payload of this.#inbox.splice(0)) await this.#onInner(payload);
      }).catch((err) => this.#fatal(err));
      const info = await accepted;
      return { ...info, canChat: flow.result.canChat, passcodeRequired: flow.result.passcodeRequired };
    });
  }

  // fetch-like request. `body` may be a string, bytes or a Blob (at most 8 MiB); a Blob is streamed in
  // slices under flow control. `signal` (an AbortSignal) cancels the stream (CANCEL(cancelled)) and rejects
  // with the signal's reason. Resolves at the response head.
  async request({ method = 'GET', path, headers = [], body = null, signal = null, onUploadProgress = uploadObservers.get(body), onDownloadProgress = null } = {}) {
    if (signal?.aborted) throw abortReason(signal);
    if (this.phase !== 'session' || !this.#session?.isOpen) throw new TypeError('not connected');
    const blob = isBlob(body) ? body : null;
    const bytes = blob ? null : bodyBytes(body);
    const streamId = this.#session.openRequest(method, path, headerList(headers), blob ? blob.size : bytes ? bytes.length : 0);
    const stream = new ResponseStream({
      onDownloadProgress,
      ack: (size) => {
        try { this.#session.ack(streamId, size); } catch { return; }
        this.#flush().catch(() => {});
      },
      cancel: () => {
        this.#session?.cancel(streamId);
        this.#streams.delete(streamId);
        this.#flush().catch(() => {});
        this.#wakeProgress();
      },
    });
    this.#streams.set(streamId, stream);
    if (signal) signal.addEventListener('abort', () => stream.abort(abortReason(signal)), { once: true });
    if (bytes?.length) this.#session.sendData(streamId, bytes);
    await this.#flush();
    if (blob?.size) this.#sendBlob(streamId, stream, blob, onUploadProgress);
    return stream.response;
  }

  async #sendBlob(streamId, stream, blob, onUploadProgress) {
    const live = () => this.#session?.isOpen && this.#streams.get(streamId) === stream;
    try {
      for (let offset = 0; offset < blob.size;) {
        while (live() && this.#session.pendingBytes(streamId) >= BLOB_HIGH_WATER) await this.#nextProgress();
        if (!live()) break;
        const end = Math.min(blob.size, offset + BLOB_SLICE);
        const chunk = new Uint8Array(await blob.slice(offset, end).arrayBuffer());
        if (!live()) break;
        this.#session.sendData(streamId, chunk);
        offset = end;
        await this.#flush();
        try { onUploadProgress?.({loaded: offset, total: blob.size}); } catch {}
      }
      // The response ended before the whole body went out (e.g. an early 413): stop the request direction.
      if (stream.complete && this.#session?.isOpen) {
        this.#session.cancel(streamId);
        await this.#flush();
      }
    } catch (err) {
      stream.fail(err instanceof RelayProtocolError ? err : new RelayProtocolError(ErrorCode.CANCELLED, 'upload failed'));
      this.#streams.delete(streamId);
      if (this.#session?.isOpen) {
        this.#session.cancel(streamId);
        this.#flush().catch(() => {});
      }
    }
  }

  get needsProbe() {
    return this.#clock() - this.#lastPeerFrameAt >= HEARTBEAT_SECONDS;
  }

  // PONG and any other valid encrypted record prove the computer is reachable end to end.
  // Relay-level WebSocket traffic does not count.
  probe({timeoutMs = 4000} = {}) {
    if (this.phase !== 'session' || !this.#session?.isOpen) return Promise.resolve(false);
    if (this.#clock() - this.#lastPeerFrameAt < RECENT_PEER_FRAME_SECONDS) return Promise.resolve(true);
    if (this.#probe) return this.#probe.promise;
    let resolve;
    const promise = new Promise((done) => { resolve = done; });
    const finish = (alive) => {
      clearTimeout(timer);
      this.#probe = null;
      resolve(alive);
    };
    const timer = setTimeout(() => finish(false), timeoutMs);
    this.#probe = {promise, finish};
    this.#session.ping();
    this.#flush().catch(() => { if (this.#probe?.promise === promise) finish(false); });
    return promise;
  }

  // Drive timers; call about once a second. In a session the end-to-end heartbeat keeps the link alive; before
  // that (pairing, waiting for confirmation, handshaking) an envelope PING goes out every 20 idle seconds.
  async tick(now = this.#clock()) {
    if (this.phase === 'session' && !this.#probe) {
      const events = this.#session.tick(now);
      await this.#flush();
      this.#dispatch(events);
    } else if (this.phase !== 'session' && this.phase !== 'idle' && this.phase !== 'closed' && now - this.#lastLinkSend >= CLIENT_LINK_PING_SECONDS) {
      this.#linkPings += 1n;
      const payload = new Uint8Array(8);
      new DataView(payload.buffer).setBigUint64(0, this.#linkPings);
      this.#send(encodePing(EnvelopeType.PING, payload));
    }
  }

  async close(code = ErrorCode.SHUTDOWN) {
    if (this.#session?.isOpen) {
      this.#session.close(code);
      await this.#flush();
    }
    this.#terminate(code, false);
  }
}
