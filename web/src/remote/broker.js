// A connection-independent plaintext mirror. Only E2EE CHANNEL_KEY grants can enable cloud reads.
import { BrokerGrantFlags, BrokerKind, BrokerScope, BrokerStatus, BrokerSubFlags, EnvelopeType,
  MAX_BROKER_CHUNK_BYTES, MAX_BROKER_DEMAND_TOPICS, MAX_BROKER_OBJECT_BYTES } from '../relay/constants.js';
import { constantTimeEqual } from '../relay/crypto.js';
import { toBytes, toHex } from '../relay/bytes.js';
import { openBrokerBlob, reassembleBrokerChunks, topicIdFor } from '../relay/broker_crypto.js';

const MAX_MIRROR_BYTES = 48 * 1024 * 1024;
const decoder = new TextDecoder('utf-8', { fatal: true });
const rowId = (row) => row?.sid ?? row?.session_id ?? row?.id;
const revision = (json) => json?.rev ?? json?.sessions_rev;
const allowedScope = (topic) => {
  if (['share:session', 'share:messages', 'share:meta'].includes(topic)) return BrokerScope.SHARE;
  if (['board:summary', 'board:sessions', 'board:approvals'].includes(topic) || /^session:[^:]+:(messages|meta)$/.test(topic)) return BrokerScope.OWNER;
  throw new TypeError('unsupported broker topic');
};
const mismatch = () => new Error('broker baseline mismatch');

function mergeJson(topic, old, incoming, kind) {
  if (kind !== BrokerKind.DELTA) return { json: incoming, changedSids: changedIds(topic, incoming) };
  if (old === undefined) throw mismatch();
  if (incoming.base_rev !== undefined && String(incoming.base_rev) !== String(revision(old))) throw mismatch();
  if (topic === 'board:sessions') {
    if (!incoming.delta || !Array.isArray(incoming.upserts) || !Array.isArray(incoming.removed)) throw mismatch();
    const rows = Array.isArray(old) ? old : old.sessions;
    if (!Array.isArray(rows)) throw mismatch();
    const next = new Map(rows.map((row) => [rowId(row), row]));
    for (const sid of incoming.removed) next.delete(sid);
    for (const row of incoming.upserts) {
      if (rowId(row) === undefined) throw mismatch();
      next.set(rowId(row), row);
    }
    // Keep the mirror and row-list identities stable for consumers of the legacy state object.
    const order = incoming.order ?? [...next.keys()];
    if (!Array.isArray(order) || new Set(order).size !== order.length || order.some((sid) => !next.has(sid))) throw mismatch();
    const seen = new Set(order);
    rows.splice(0, rows.length, ...order.map((sid) => next.get(sid)), ...[...next].filter(([sid]) => !seen.has(sid)).map(([, row]) => row));
    const json = Array.isArray(old) ? { sessions: rows } : old;
    for (const [key, value] of Object.entries(incoming)) if (!['delta', 'base_rev', 'upserts', 'removed', 'order', 'sessions'].includes(key)) json[key] = value;
    if (incoming.rev !== undefined && json.sessions_rev !== undefined) json.sessions_rev = incoming.rev;
    if (incoming.sessions_rev !== undefined && json.rev !== undefined) json.rev = incoming.sessions_rev;
    return { json, changedSids: [...new Set([...incoming.upserts.map(rowId), ...incoming.removed])] };
  }
  if (topic.endsWith(':messages')) {
    const rows = Array.isArray(old) ? old : old.messages;
    const appended = Array.isArray(incoming) ? incoming : incoming.append ?? incoming.messages;
    if (!Array.isArray(rows) || !Array.isArray(appended) || (incoming.base_count !== undefined && incoming.base_count !== rows.length)) throw mismatch();
    if (incoming.base_window_start !== undefined && incoming.base_window_start !== (old.window_start ?? old.start ?? 0)) throw mismatch();
    if (incoming.trim_head !== undefined) {
      if (!Number.isInteger(incoming.trim_head) || incoming.trim_head < 0 || incoming.trim_head > rows.length) throw mismatch();
      rows.splice(0, incoming.trim_head);
    }
    rows.push(...appended);
    if (!Array.isArray(old)) {
      for (const [key, value] of Object.entries(incoming)) if (!['messages', 'append', 'delta', 'base_rev', 'base_count', 'base_window_start', 'trim_head'].includes(key)) old[key] = value;
    }
    return { json: old, changedSids: changedIds(topic, incoming) };
  }
  if (!old || typeof old !== 'object' || Array.isArray(old) || !incoming || typeof incoming !== 'object' || Array.isArray(incoming)) throw mismatch();
  Object.assign(old, incoming);
  return { json: old, changedSids: changedIds(topic, incoming) };
}
function changedIds(topic, json) {
  const match = /^session:([^:]+):/.exec(topic);
  if (match) return [match[1]];
  if (topic === 'board:sessions') return (Array.isArray(json) ? json : json?.sessions ?? []).map(rowId).filter((id) => id !== undefined);
  return json?.changedSids ?? [];
}

export class BrokerSubscriber {
  #maxMirrorBytes; #agentId; #client = null; #generation = 0; #chain = Promise.resolve(); #grants = new Map(); #topics = new Map();
  #listeners = new Set(); #watchedSession = null; #fetches = new Map(); #revoked = new Map(); #detach = null; #counters = { received: 0, applied: 0, ignored: 0, resets: 0, resyncs: 0, errors: 0 };
  constructor({ agentId, client = null, onUpdate = null, onError = null, maxMirrorBytes = MAX_MIRROR_BYTES } = {}) {
    if (!Number.isSafeInteger(maxMirrorBytes) || maxMirrorBytes <= 0 || maxMirrorBytes > MAX_MIRROR_BYTES) throw new RangeError('invalid broker mirror budget');
    this.#maxMirrorBytes = maxMirrorBytes;
    this.#agentId = toBytes(agentId).slice();
    if (this.#agentId.length !== 32) throw new TypeError('agent id must be 32 bytes');
    this.onUpdate = onUpdate;
    this.onError = onError;
    if (client) this.reattachClient(client);
  }
  #enqueue(work) {
    const run = this.#chain.then(work);
    this.#chain = run.catch((err) => { this.#counters.errors++; try { this.onError?.(err); } catch {} });
    return run;
  }
  reattachClient(client) {
    this.#detach?.();
    this.#generation++;
    this.#client = client;
    for (const grant of this.#grants.values()) grant.channelKey.fill(0);
    this.#grants.clear();
    for (const state of this.#topics.values()) { state.grant = null; state.live = false; state.chunks = null; }
    const generation = this.#generation;
    if (!client) { this.#detach = null; return; }
    const previousKey = client.onChannelKey, previousEnvelope = client.onBrokerEnvelope;
    const keyHandler = async (event) => {
      if (generation !== this.#generation) return;
      await this.handleChannelKey(event, generation);
      if (generation === this.#generation) await previousKey?.(event);
    };
    const envelopeHandler = async (event) => {
      if (generation !== this.#generation) return;
      await this.handleEnvelope(event, generation);
      if (generation === this.#generation) await previousEnvelope?.(event);
    };
    client.onChannelKey = keyHandler;
    client.onBrokerEnvelope = envelopeHandler;
    this.#detach = () => {
      if (client.onChannelKey === keyHandler) client.onChannelKey = previousKey;
      if (client.onBrokerEnvelope === envelopeHandler) client.onBrokerEnvelope = previousEnvelope;
    };
  }
  #state(topic) {
    allowedScope(topic);
    let state = this.#topics.get(topic);
    if (state) {
      this.#topics.delete(topic);
      this.#topics.set(topic, state);
    } else {
      if (this.#topics.size >= MAX_BROKER_DEMAND_TOPICS) {
        const oldest = [...this.#topics.entries()].find(([name, item]) => !item.wanted && !this.#fetches.has(name));
        if (!oldest) throw new RangeError('too many broker topics');
        this.#reset(oldest[1]);
        this.#topics.delete(oldest[0]);
      }
      state = { topic, wanted: false, grant: null, channelHex: null, epoch: null, key: null, topicId: null,
        lastSeq: 0n, json: undefined, bytes: 0, live: false, chunks: null, resync: false, awaiting: false };
      this.#topics.set(topic, state);
    }
    return state;
  }
  async #bind(state, grant, generation) {
    const channelHex = toHex(grant.channelId);
    const rotated = state.channelHex !== null && (state.channelHex !== channelHex || state.epoch !== grant.keyEpoch);
    if (rotated) {
      if (state.grant && state.topicId && (state.wanted || this.#fetches.has(state.topic)) && this.#client) {
        // The relay cannot relate opaque old/new topics. Release the old demand before resetting it.
        try { this.#client.sendBrokerSub(state.grant.channelId, state.topicId, 0n, BrokerSubFlags.UNSUBSCRIBE); } catch {}
      }
      this.#reset(state);
    }
    if (state.key && !constantTimeEqual(state.key, grant.channelKey)) throw new Error('channel key changed without epoch rotation');
    const topicId = await topicIdFor(grant.channelKey, state.topic);
    if (generation !== this.#generation) return;
    state.grant = grant;
    state.channelHex = channelHex;
    state.epoch = grant.keyEpoch;
    state.key = grant.channelKey.slice();
    state.topicId = topicId;
    state.chunks = null;
    if (state.wanted || this.#fetches.has(state.topic)) this.#send(state);
  }
  #reset(state) {
    state.key?.fill(0);
    state.key = null; state.json = undefined; state.bytes = 0; state.lastSeq = 0n; state.live = false;
    state.chunks = null; state.resync = false; state.awaiting = false;
    this.#counters.resets++;
  }
  #send(state, flags = null) {
    if (!state.grant || !this.#client) return;
    const mode = flags ?? (state.wanted ? BrokerSubFlags.SUBSCRIBE : BrokerSubFlags.FETCH_ONCE);
    this.#client.sendBrokerSub(state.grant.channelId, state.topicId, state.resync ? 0n : state.lastSeq, mode);
    state.awaiting = mode !== BrokerSubFlags.UNSUBSCRIBE;
  }
  handleChannelKey(event, generation = this.#generation) {
    return this.#enqueue(async () => {
      if (generation !== this.#generation) return;
      const channelId = toBytes(event.channelId).slice(), channelKey = toBytes(event.channelKey).slice();
      const keyEpoch = BigInt(event.keyEpoch), scope = event.scope, flags = event.flags;
      if (channelId.length !== 16 || channelKey.length !== 32 || keyEpoch < 0n || keyEpoch > 0xffffffffffffffffn ||
        !Object.values(BrokerScope).includes(scope) || !Number.isInteger(flags) || ![BrokerGrantFlags.READ, BrokerGrantFlags.REVOKE].includes(flags)) throw new TypeError('invalid channel key grant');
      const id = toHex(channelId), previous = this.#grants.get(id), revoked = this.#revoked.get(scope);
      if (revoked && keyEpoch <= revoked.keyEpoch && !(flags & BrokerGrantFlags.REVOKE)) return;
      // Also reject old epochs after reconnect, where transport grants have deliberately been cleared.
      const known = [...this.#topics.values()].filter((state) => state.channelHex === id);
      if ((previous && keyEpoch < previous.keyEpoch) || known.some((state) => state.epoch > keyEpoch)) return;
      if (flags & BrokerGrantFlags.REVOKE) {
        this.#revoked.set(scope, { channelId: id, keyEpoch });
        this.#grants.delete(id);
        previous?.channelKey.fill(0);
        for (const state of this.#topics.values()) {
          if (state.channelHex === id || (!state.grant && allowedScope(state.topic) === scope)) {
            this.#reset(state); state.grant = null; this.#finishFetch(state.topic, new Error('broker channel revoked'));
          }
        }
        this.#notify({ type: 'grant', scope, revoked: true });
        return;
      }
      if (previous && (scope !== previous.scope || (keyEpoch === previous.keyEpoch && !constantTimeEqual(channelKey, previous.channelKey)))) throw new Error('inconsistent channel grant');
      const grant = { channelId, channelKey, keyEpoch, scope };
      this.#revoked.delete(scope);
      for (const [otherId, other] of this.#grants) {
        if (otherId !== id && other.scope === scope) { other.channelKey.fill(0); this.#grants.delete(otherId); }
      }
      this.#grants.set(id, grant);
      for (const state of this.#topics.values()) if (allowedScope(state.topic) === scope) await this.#bind(state, grant, generation);
      if (previous && previous !== grant) previous.channelKey.fill(0);
      this.#notify({ type: 'grant', scope });
    });
  }
  subscribe(topicName) {
    const state = this.#state(topicName);
    const already = state.wanted;
    state.wanted = true;
    return this.#enqueue(async () => {
      if (already && state.grant) return;
      const grant = [...this.#grants.values()].find((item) => item.scope === allowedScope(topicName));
      if (grant) await this.#bind(state, grant, this.#generation);
    });
  }
  unsubscribe(topicName) {
    const state = this.#topics.get(topicName);
    if (!state) return;
    state.wanted = false; state.live = false; state.chunks = null;
    if (state.grant) {
      this.#send(state, BrokerSubFlags.UNSUBSCRIBE);
      if (this.#fetches.has(topicName)) this.#send(state, BrokerSubFlags.FETCH_ONCE);
    }
  }
  fetchOnce(topicName, { timeoutMs = 10000 } = {}) {
    const existing = this.#fetches.get(topicName);
    if (existing) return existing.promise;
    if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) return Promise.reject(new TypeError('invalid fetch timeout'));
    const state = this.#state(topicName);
    if (this.#revoked.has(allowedScope(topicName))) return Promise.reject(new Error('broker channel revoked'));
    if (state.live && state.json !== undefined) return Promise.resolve(state.json);
    let resolve, reject;
    const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
    const timer = setTimeout(() => this.#finishFetch(topicName, Object.assign(new Error('broker fetch timeout'), { brokerCode: 'timeout' })), timeoutMs);
    this.#fetches.set(topicName, { promise, resolve, reject, timer });
    this.#enqueue(async () => {
      const grant = [...this.#grants.values()].find((item) => item.scope === allowedScope(topicName));
      if (grant && !(state.wanted && state.grant === grant && state.awaiting)) await this.#bind(state, grant, this.#generation);
    }).catch((err) => this.#finishFetch(topicName, err));
    return promise;
  }
  #finishFetch(topic, err = null) {
    const fetch = this.#fetches.get(topic);
    if (!fetch) return;
    clearTimeout(fetch.timer); this.#fetches.delete(topic);
    if (err) { const state = this.#topics.get(topic); if (state) state.awaiting = false; fetch.reject(err); } else fetch.resolve(this.#topics.get(topic)?.json);
  }
  #resync(state) {
    state.chunks = null; state.live = false;
    if (state.resync) return;
    state.resync = true; this.#counters.resyncs++;
    this.#send(state);
  }
  handleEnvelope(envelope, generation = this.#generation) {
    return this.#enqueue(async () => {
      if (generation !== this.#generation) return;
      this.#counters.received++;
      const grant = this.#grants.get(toHex(envelope.channelId));
      const state = [...this.#topics.values()].find((item) => item.grant === grant && item.topicId && constantTimeEqual(item.topicId, envelope.topicId));
      if (!grant || !state || (!state.wanted && !this.#fetches.has(state.topic))) { this.#counters.ignored++; return; }
      if (envelope.type === EnvelopeType.CLIENT_BROKER_SYNC) {
        if (envelope.status === BrokerStatus.UP_TO_DATE || envelope.status === BrokerStatus.SENT) {
          state.live = !state.resync && state.json !== undefined && BigInt(envelope.latestSeq) <= state.lastSeq;
          if (state.live) this.#finishFetch(state.topic);
        } else {
          state.live = false; state.awaiting = false;
          this.#finishFetch(state.topic, Object.assign(new Error(`broker sync failed: ${envelope.status}`), { brokerStatus: envelope.status }));
        }
        return;
      }
      if (envelope.type !== EnvelopeType.CLIENT_BROKER_DATA || BigInt(envelope.keyEpoch) !== grant.keyEpoch) { this.#counters.ignored++; return; }
      const seq = BigInt(envelope.seq), { kind, chunkIdx, chunkCnt } = envelope;
      if (seq <= state.lastSeq && !(kind === BrokerKind.SNAPSHOT && (state.resync || state.json === undefined))) { this.#counters.ignored++; return; }
      if (seq < state.lastSeq || !Object.values(BrokerKind).includes(kind)) return;
      if (state.resync && kind === BrokerKind.DELTA) return;
      if (kind === BrokerKind.DELTA && seq !== state.lastSeq + 1n) { this.#resync(state); return; }
      const payload = toBytes(envelope.payload);
      if (!Number.isInteger(chunkCnt) || chunkCnt < 1 || chunkCnt > 65535 || !Number.isInteger(chunkIdx) || chunkIdx < 0 || chunkIdx >= chunkCnt || payload.length > MAX_BROKER_CHUNK_BYTES) throw new Error('invalid broker chunk');
      let assembly = state.chunks;
      if (!assembly || assembly.seq !== seq) {
        if (assembly && seq < assembly.seq) return;
        if (assembly && assembly.kind === BrokerKind.DELTA) {
          this.#resync(state);
          if (kind === BrokerKind.DELTA) return;
        }
        assembly = { seq, kind, chunkCnt, pieces: new Map(), bytes: 0 };
        state.chunks = assembly;
      }
      if (assembly.kind !== kind || assembly.chunkCnt !== chunkCnt) throw new Error('inconsistent broker chunks');
      const previous = assembly.pieces.get(chunkIdx);
      if (previous) {
        if (!constantTimeEqual(previous.payload, payload)) throw new Error('conflicting broker chunk');
        return;
      }
      assembly.bytes += payload.length;
      if (assembly.bytes > MAX_BROKER_OBJECT_BYTES || this.#chunkBytes() > MAX_MIRROR_BYTES) { state.chunks = null; throw new RangeError('broker chunk budget exceeded'); }
      assembly.pieces.set(chunkIdx, { chunkIdx, chunkCnt, payload: payload.slice() });
      if (assembly.pieces.size !== chunkCnt) return;
      state.chunks = null;
      const blob = reassembleBrokerChunks(assembly.pieces.values());
      const plain = await openBrokerBlob(grant.channelKey, this.#agentId, grant.channelId, state.topicId, grant.keyEpoch, seq, kind, blob);
      if (generation !== this.#generation || state.grant !== grant) return;
      const json = JSON.parse(decoder.decode(plain));
      let result;
      try { result = mergeJson(state.topic, state.json, json, kind); }
      catch { this.#resync(state); return; }
      state.awaiting = false;
      state.json = result.json; state.lastSeq = seq; state.live = true; state.resync = false;
      state.bytes = new TextEncoder().encode(JSON.stringify(state.json)).length;
      if (!this.#enforceBudget(state)) return;
      this.#counters.applied++;
      this.#finishFetch(state.topic);
      const update = { topic: state.topic, kind, seq, changedSids: result.changedSids };
      try { this.onUpdate?.(update); } catch {}
      this.#notify(update);
    });
  }
  #chunkBytes() { return [...this.#topics.values()].reduce((sum, state) => sum + (state.chunks?.bytes ?? 0), 0); }
  #enforceBudget(current) {
    // A single oversized object cannot be made to fit by evicting healthy mirrors or refetching it.
    if (current.bytes > this.#maxMirrorBytes) {
      this.#reset(current);
      this.#finishFetch(current.topic, new RangeError('broker snapshot exceeds mirror budget'));
      return false;
    }
    let size = [...this.#topics.values()].reduce((sum, state) => sum + state.bytes, 0);
    for (const state of this.#topics.values()) {
      if (size <= this.#maxMirrorBytes) break;
      if (state === current) continue;
      size -= state.bytes; this.#reset(state);
    }
    return true;
  }
  #notify(event) { for (const listener of [...this.#listeners]) { try { listener(event); } catch {} } }
  addUpdateListener(listener) { this.#listeners.add(listener); return () => this.#listeners.delete(listener); }
  hasGrant(scope) { return !!this.#client && [...this.#grants.values()].some((grant) => scope === undefined || grant.scope === scope); }
  watchSession(sid) {
    if (sid != null && (typeof sid !== 'string' || !sid || sid.includes(':'))) return Promise.reject(new TypeError('invalid session id'));
    if (this.#watchedSession === sid) return Promise.resolve();
    if (this.#watchedSession) for (const leaf of ['messages', 'meta']) this.unsubscribe(`session:${this.#watchedSession}:${leaf}`);
    this.#watchedSession = sid;
    return sid ? Promise.all(['messages', 'meta'].map((leaf) => this.subscribe(`session:${sid}:${leaf}`))) : Promise.resolve();
  }
  getCachedJson(topicName) { return this.#topics.get(topicName)?.json; }
  isTopicLive(topicName) { return this.#topics.get(topicName)?.live ?? false; }
  stats() {
    return { ...this.#counters, topics: this.#topics.size, subscriptions: [...this.#topics.values()].filter((state) => state.wanted).length,
      pendingFetches: this.#fetches.size, cachedBytes: [...this.#topics.values()].reduce((sum, state) => sum + state.bytes, 0),
      chunkBytes: this.#chunkBytes(), generation: this.#generation };
  }
  close() {
    for (const state of this.#topics.values()) if (state.wanted && state.grant) this.#send(state, BrokerSubFlags.UNSUBSCRIBE);
    for (const topic of this.#fetches.keys()) this.#finishFetch(topic, new Error('broker subscriber closed'));
    this.reattachClient(null);
    this.#listeners.clear();
    this.#watchedSession = null;
    for (const state of this.#topics.values()) this.#reset(state);
  }
}
