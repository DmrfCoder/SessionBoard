import {createIdbVideoStore} from '../net/videos.js';
// One relay owner per endpoint and browser storage partition. Other tabs send board
// requests to that owner and subscribe to its event streams through BroadcastChannel.
import {dispatchRelayEvent, RelayEventSource} from '../net/events.js';
import {ImageCache, createIdbImageStore} from '../net/images.js';
import {createRelayTransport, loadRelayVideo, requestParts} from '../net/relay.js';
import {RelayFetchResponse, abortError, networkError} from '../net/response.js';
import {CLOSED, CONNECTING, OPEN, createVideoCache} from '../net/transport.js';
import {RelayConnection} from './connection.js';
import {isTransientDisconnect} from './recovery.js';

const HEARTBEAT_MS = 15000;
const PEER_TIMEOUT_MS = 120000;
const STRONG_STOPS = new Set(['revoked', 'removed', 'reset', 'unpaired', 'replaced']);
const FAST_FAIL = new Set(['unreachable', 'offline', 'busy', 'quota', 'outdated']);
const IDLE = Object.freeze({
  state: 'idle', reason: null, code: null, agentOnline: null, agentName: null,
  attempt: 0, retryAt: null, session: 0, terminal: false, recovering: false,
  recoveryUntil: null, maxStreams: 0, protocolVersion: 1,
});
const CONNECTING_STATUS = {...IDLE, state: 'connecting'};

class SharedRelayTimeout extends Error {}

async function bodyBytes(body) {
  if (body === null) return null;
  if (body instanceof ArrayBuffer) return new Uint8Array(body.slice(0));
  if (ArrayBuffer.isView(body)) return new Uint8Array(body.buffer, body.byteOffset, body.byteLength).slice();
  return new Uint8Array(await body.arrayBuffer());
}

class TabEventSource {
  static CONNECTING = CONNECTING;
  static OPEN = OPEN;
  static CLOSED = CLOSED;

  #listeners = new Map();
  #detach;
  lastEventId = '';

  constructor(url, detach) {
    this.url = url;
    this.withCredentials = false;
    this.readyState = CONNECTING;
    this.onopen = this.onmessage = this.onerror = null;
    this.#detach = detach;
  }

  get CONNECTING() { return CONNECTING; }
  get OPEN() { return OPEN; }
  get CLOSED() { return CLOSED; }

  addEventListener(type, listener) {
    if (!listener) return;
    if (!this.#listeners.has(type)) this.#listeners.set(type, new Set());
    this.#listeners.get(type).add(listener);
  }

  removeEventListener(type, listener) { this.#listeners.get(type)?.delete(listener); }

  close() {
    if (this.readyState === CLOSED) return;
    this.readyState = CLOSED;
    this.#detach();
  }

  receive({readyState, ...event}) {
    if (this.readyState === CLOSED) return;
    if (event.lastEventId !== undefined) this.lastEventId = event.lastEventId;
    if (readyState === CLOSED) this.close();
    else this.readyState = readyState;
    dispatchRelayEvent(this, this.#listeners, event);
  }
}

export function createTabRelay({
  endpoint, keys, doc = globalThis.document, win = globalThis,
  createConnection = (options) => new RelayConnection(options),
  createTransport = createRelayTransport, timers = win, rpcTimeoutMs = 30000,
  leaderWaitMs = 2500, leaderTimeoutMs = 45000,
} = {}) {
  let locks;
  let channel;
  const busName = `tatai.relay-bus.v1:${endpoint}`;
  const lockName = `tatai.relay-leader.v1:${endpoint}`;
  try {
    locks = win.navigator?.locks;
    if (typeof locks?.request !== 'function' || typeof win.BroadcastChannel !== 'function') return null;
    channel = new win.BroadcastChannel(busName);
  } catch {
    return null;
  }

  const pageId = win.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  const managed = new Set();
  const agents = new Map();
  const followers = new Map();
  const pending = new Map();
  const streams = new Map();
  const retiredLeaders = new Set();
  const pendingStops = new Map();
  let serial = 0;
  let tabId;
  let leader = null;
  let leaderSeen = 0;
  let leaderMessages = 0;
  let lease = null;
  let heartbeat = null;
  let leaderWait = null;
  let leaderPing = null;
  let direct = false;
  let disposed = false;

  const now = () => timers.now?.() ?? Date.now();
  const nextId = () => `${pageId}:${++serial}`;
  const ownsRelay = () => direct || (leader !== null && leader === tabId);
  const localHolders = (agentId) => [...managed].filter((item) => item.active && item.agentId === agentId);

  function send(type, fields = {}, to = null) {
    channel?.postMessage({type, from: tabId, to, ...fields});
  }

  function updateStatus(item, status, instance) {
    if (status.state === 'connected' && (item.instance !== instance || item.rawSession !== status.session)) {
      item.session++;
      item.instance = instance;
      item.rawSession = status.session;
    }
    const next = {...status, session: item.session};
    if (Object.keys(next).every((key) => next[key] === item.status[key])) return;
    item.status = Object.freeze(next);
    for (const fn of [...item.listeners]) {
      try { fn(item.status); } catch { /* one listener cannot interrupt delivery */ }
    }
  }

  function settle(rpc, error, result) {
    if (!pending.delete(rpc.id)) return;
    timers.clearTimeout(rpc.timer);
    rpc.signal?.removeEventListener('abort', rpc.abort);
    if (rpc.body) {
      if (error) rpc.body.reject(error);
      else rpc.body.resolve(result);
    } else if (error) rpc.reject(error);
    else rpc.resolve(result);
  }

  function rejectPending(message, matches = () => true, cancel = false) {
    for (const rpc of pending.values()) {
      if (!matches(rpc)) continue;
      if (cancel && rpc.leader && rpc.leader !== tabId) send('rpc-abort', {id: rpc.id}, rpc.leader);
      rpc.controller?.abort();
      settle(rpc, networkError(new Error(message)));
    }
  }

  function stopItem(item, reason, notify = true) {
    item.active = false;
    item.binding++;
    rejectPending(reason, (rpc) => rpc.item === item, true);
    for (const stream of [...item.streams]) stream.source.receive({type: 'error', readyState: CLOSED});
    if (notify) updateStatus(item, {...IDLE, state: 'stopped', terminal: true, reason});
  }

  function applyAgentState({agentId, status, instance}) {
    for (const item of localHolders(agentId)) {
      if (status.terminal) stopItem(item, status.reason, false);
      else if (item.status.state === 'connected' && (status.state !== 'connected'
        || status.session !== item.rawSession || instance !== item.instance)) {
        rejectPending('The relay disconnected',
          (rpc) => rpc.item === item && rpc.leader !== null && rpc.call.operation !== 'resume', true);
      }
      updateStatus(item, status, instance);
    }
  }

  function publishAgent(entry, status, to = null) {
    const snapshot = {agentId: entry.agentId, status, instance: entry.instance};
    send('agent-status', snapshot, to);
    if (!to) applyAgentState(snapshot);
  }

  function dropEntry(entry, reason) {
    if (agents.get(entry.agentId) !== entry) return;
    agents.delete(entry.agentId);
    entry.unsubscribe();
    for (const hub of entry.hubs.values()) hub.source.close();
    entry.hubs.clear();
    for (const peer of followers.values()) {
      peer.agents.delete(entry.agentId);
      for (const [id, stream] of peer.streams) {
        if (stream.entry === entry) peer.streams.delete(id);
      }
      for (const [id, rpc] of peer.rpcs) {
        if (rpc.entry === entry) {
          peer.rpcs.delete(id);
          rpc.controller?.abort();
        }
      }
    }
    entry.connection.stop(reason);
    entry.transport.dispose();
  }

  function stopAgent(agentId, reason, exclude = null) {
    const entry = agents.get(agentId);
    const status = {...IDLE, state: 'stopped', terminal: true, reason};
    for (const peer of followers.values()) {
      if (peer.id !== exclude && peer.agents.has(agentId)) peer.stopped.set(agentId, status);
    }
    rejectPending(reason, (rpc) => rpc.item.agentId === agentId, true);
    if (entry) dropEntry(entry, reason);
    const snapshot = {agentId, status};
    send('agent-status', exclude ? {...snapshot, exclude} : snapshot);
    applyAgentState(snapshot);
  }

  function ensureAgent(agentId) {
    let entry = agents.get(agentId);
    if (entry) return entry;
    const connection = createConnection({url: endpoint, store: keys});
    // The underlying transport owns the ETag cache. Image URLs belong to each page.
    const transport = createTransport({connection, videoStore: null, document: null, images: {dispose() {}}});
    entry = {agentId, connection, transport, instance: nextId(), hubs: new Map(), peers: new Set()};
    agents.set(agentId, entry);
    entry.unsubscribe = connection.subscribe((status) => {
      if (status.terminal) stopAgent(agentId, status.reason);
      else publishAgent(entry, status);
    });
    connection.start(agentId);
    return agents.get(agentId);
  }

  function pruneAgent(agentId) {
    const entry = agents.get(agentId);
    if (entry && !entry.peers.size && !localHolders(agentId).length) dropEntry(entry, 'stopped');
  }

  function subscribeHub(entry, {path, id, lastEventId}, deliver, onDetach) {
    let hub = entry.hubs.get(path);
    if (!hub) {
      hub = {sinks: new Map(), source: null};
      entry.hubs.set(path, hub);
      hub.source = new RelayEventSource(path, {
        connection: entry.connection, timers, lastEventId,
        onEvent(event) {
          if (event.readyState === CLOSED) entry.hubs.delete(path);
          for (const sink of [...hub.sinks.values()]) sink(event);
          if (event.readyState === CLOSED) hub.sinks.clear();
        },
      });
    }
    hub.sinks.set(id, deliver);
    onDetach(() => {
      if (!hub.sinks.delete(id) || hub.sinks.size) return;
      if (entry.hubs.get(path) === hub) entry.hubs.delete(path);
      hub.source.close();
    });
    if (hub.source.readyState === OPEN) deliver({type: 'open', readyState: OPEN});
  }

  function streamDetails({id, item, source}) {
    return {id, agentId: item.agentId, path: source.url, lastEventId: source.lastEventId};
  }

  function attachStream(stream) {
    if (!stream.item.active || !streams.has(stream.id) || stream.detach) return;
    if (ownsRelay()) {
      const entry = agents.get(stream.item.agentId);
      if (entry) subscribeHub(entry, streamDetails(stream), (event) => stream.source.receive(event),
        (detach) => { stream.detach = detach; });
    } else if (leader) {
      send('sse-open', {stream: streamDetails(stream)}, leader);
    }
  }

  function closeRemoteStream(peer, id) {
    const stream = peer.streams.get(id);
    if (!stream) return;
    peer.streams.delete(id);
    stream.detach();
  }

  function releasePeerAgent(peer, agentId) {
    peer.agents.delete(agentId);
    const entry = agents.get(agentId);
    if (!entry) return;
    for (const [id, stream] of peer.streams) {
      if (stream.entry === entry) closeRemoteStream(peer, id);
    }
    for (const [id, rpc] of peer.rpcs) {
      if (rpc.entry === entry) {
        peer.rpcs.delete(id);
        rpc.controller?.abort();
      }
    }
    entry.peers.delete(peer.id);
    pruneAgent(agentId);
  }

  function dropFollower(peer) {
    for (const agentId of peer.agents) releasePeerAgent(peer, agentId);
    followers.delete(peer.id);
  }

  async function runOperation(entry, {operation, path, parts, options}, signal, onHead) {
    if (operation === 'resume') return entry.connection.resume(options);
    const response = operation === 'upload'
      ? await entry.transport.upload(path, parts.body, new Map(parts.headers).get('content-type') ?? '', {signal})
      : await entry.transport.request(path, {...parts, signal});
    onHead({status: response.status, headers: [...response.headers]});
    return new Uint8Array(await response.arrayBuffer());
  }

  function receiveHead(rpc, head) {
    if (!pending.has(rpc.id) || rpc.body) return;
    const body = new Promise((resolve, reject) => { rpc.body = {resolve, reject}; });
    body.catch(() => {});
    rpc.resolve(new RelayFetchResponse(head, {url: rpc.call.path, body}));
  }

  function dispatchRpc(rpc) {
    if ((!leader && !direct) || rpc.leader !== null) return;
    rpc.leader = ownsRelay() ? tabId : leader;
    if (ownsRelay()) {
      const entry = agents.get(rpc.item.agentId);
      if (!entry) return settle(rpc, networkError());
      rpc.controller = typeof win.AbortController === 'function' ? new win.AbortController() : null;
      runOperation(entry, rpc.call, rpc.controller?.signal ?? rpc.signal, (head) => receiveHead(rpc, head)).then(
        (result) => settle(rpc, null, result), (error) => settle(rpc, error),
      );
    } else {
      try { send('rpc', {id: rpc.id, agentId: rpc.item.agentId, call: rpc.call}, leader); }
      catch (error) { settle(rpc, networkError(error)); }
    }
  }

  function rpc(item, call, signal, timeoutMs = rpcTimeoutMs) {
    if (signal?.aborted) return Promise.reject(abortError(signal));
    if ((!lease && !direct) || !item.active) return Promise.reject(networkError());
    return new Promise((resolve, reject) => {
      const request = {id: nextId(), item, call, signal, resolve, reject, leader: null};
      function cancel(error) {
        if (request.leader && request.leader !== tabId) send('rpc-abort', {id: request.id}, request.leader);
        request.controller?.abort();
        settle(request, error);
      }
      request.abort = () => cancel(abortError(signal));
      request.timer = timers.setTimeout(() => {
        cancel(networkError(new SharedRelayTimeout('Shared relay request timed out')));
      }, timeoutMs);
      pending.set(request.id, request);
      signal?.addEventListener('abort', request.abort, {once: true});
      dispatchRpc(request);
    });
  }

  async function serveRpc(peer, message) {
    const {id, agentId, call} = message;
    const entry = agents.get(agentId);
    if (!entry || !peer.agents.has(agentId)) {
      send('rpc-result', {id, error: 'Relay connection unavailable'}, peer.id);
      return;
    }
    // A live leader can take longer than the liveness deadline to probe its socket.
    if (call.operation === 'resume') send('leader-pong', {}, peer.id);
    const controller = typeof win.AbortController === 'function' ? new win.AbortController() : null;
    const rpc = {entry, controller};
    peer.rpcs.set(id, rpc);
    try {
      const result = await runOperation(entry, call, controller?.signal, (head) => {
        if (peer.rpcs.get(id) === rpc) send('rpc-head', {id, head}, peer.id);
      });
      if (peer.rpcs.get(id) === rpc) send('rpc-result', {id, result}, peer.id);
    } catch (error) {
      if (peer.rpcs.get(id) === rpc) send('rpc-result', {id, error: String(error.message || error) + (error.cause?.message ? ': ' + error.cause.message : '')}, peer.id);
    } finally {
      if (peer.rpcs.get(id) === rpc) peer.rpcs.delete(id);
    }
  }

  function leaderHello(to = null) {
    send('leader-hello', {
      agents: [...agents.values()].map(({agentId, connection, instance}) => ({agentId, status: connection.status, instance})),
    }, to);
  }

  function followerHello(to) {
    send('follower-hello', {
      agents: [...new Set([...managed].filter((item) => item.active).map((item) => item.agentId))],
      streams: [...streams.values()].filter(({item}) => item.active).map(streamDetails),
    }, to);
  }

  function retainPeerAgent(peer, agentId) {
    if (peer.agents.has(agentId)) return;
    if (peer.stopped.has(agentId)) {
      send('agent-status', {agentId, status: peer.stopped.get(agentId)}, peer.id);
      return;
    }
    const entry = ensureAgent(agentId);
    if (!entry) return;
    peer.agents.add(agentId);
    entry.peers.add(peer.id);
    publishAgent(entry, entry.connection.status, peer.id);
  }

  function addRemoteStream(peer, details) {
    const {id, agentId} = details;
    if (peer.streams.has(id)) return;
    const entry = agents.get(agentId);
    if (!entry || !peer.agents.has(agentId)) return;
    subscribeHub(entry, details, (event) => {
      send('sse-event', {id, event}, peer.id);
      if (event.readyState === CLOSED) closeRemoteStream(peer, id);
    }, (detach) => peer.streams.set(id, {entry, detach}));
  }

  function receiveFollower(message) {
    const {type, from, id, agentId} = message;
    let peer = followers.get(from);
    if (type === 'follower-hello') {
      if (!peer) {
        peer = {id: from, agents: new Set(), stopped: new Map(), streams: new Map(), rpcs: new Map(), seen: now()};
        followers.set(from, peer);
      }
      peer.seen = now();
      if (!message.to) return leaderHello(from);
      const wantedAgents = new Set(message.agents);
      const wantedStreams = new Set(message.streams.map((stream) => stream.id));
      for (const current of peer.agents) if (!wantedAgents.has(current)) releasePeerAgent(peer, current);
      for (const streamId of peer.streams.keys()) if (!wantedStreams.has(streamId)) closeRemoteStream(peer, streamId);
      for (const wanted of wantedAgents) retainPeerAgent(peer, wanted);
      for (const stream of message.streams) addRemoteStream(peer, stream);
      return;
    }
    if (type === 'leader-ping') send('leader-pong', {}, from);
    if (!peer) {
      if (type === 'heartbeat') send('resync', {}, from);
      return;
    }
    peer.seen = now();
    switch (type) {
      case 'follower-bye': dropFollower(peer); break;
      case 'agent-start':
        peer.stopped.delete(agentId);
        retainPeerAgent(peer, agentId);
        break;
      case 'agent-stop':
        if (STRONG_STOPS.has(message.reason)) stopAgent(agentId, message.reason, from);
        else releasePeerAgent(peer, agentId);
        break;
      case 'agent-nudge':
        if (peer.agents.has(agentId)) agents.get(agentId)?.connection.nudge();
        break;
      case 'rpc': void serveRpc(peer, message); break;
      case 'rpc-abort': {
        const operation = peer.rpcs.get(id);
        peer.rpcs.delete(id);
        operation?.controller?.abort();
        break;
      }
      case 'sse-open': addRemoteStream(peer, message.stream); break;
      case 'sse-close': closeRemoteStream(peer, id); break;
    }
  }

  function changeLeader(next) {
    if (leader === next) return;
    clearLeaderPing();
    const previous = leader;
    leader = next;
    if (!previous) return;
    rejectPending('The shared relay leader changed', (rpc) => rpc.leader === previous);
    reconnectStreams();
  }

  function reconnectStreams() {
    for (const item of managed) if (item.active) updateStatus(item, CONNECTING_STATUS);
    for (const {source} of [...streams.values()]) {
      if (source.readyState === OPEN) source.receive({type: 'error', readyState: CONNECTING});
    }
  }

  function retireLeader(id) {
    retiredLeaders.add(id);
    if (retiredLeaders.size > 64) retiredLeaders.delete(retiredLeaders.values().next().value);
  }

  function clearLeaderWait() {
    if (leaderWait !== null) timers.clearTimeout(leaderWait);
    leaderWait = null;
  }

  function waitForLeader(current) {
    clearLeaderWait();
    leaderWait = timers.setTimeout(() => useDirect(current), leaderWaitMs);
  }

  function findNewLeader() {
    const current = lease;
    changeLeader(null);
    if (lease !== current) return;
    waitForLeader(current);
    followerHello(null);
  }

  function clearLeaderPing() {
    if (leaderPing !== null) timers.clearTimeout(leaderPing);
    leaderPing = null;
  }

  function markLeaderSeen() {
    leaderSeen = now();
    leaderMessages++;
    clearLeaderPing();
  }

  function pingLeader() {
    if (leaderPing !== null) return;
    const current = lease;
    const target = leader;
    leaderPing = timers.setTimeout(() => {
      retireLeader(target);
      useDirect(current);
    }, leaderWaitMs);
    send('leader-ping', {}, target);
  }

  function flushStops() {
    if (!leader && !direct) return;
    for (const [agentId, reason] of pendingStops) {
      if (ownsRelay()) stopAgent(agentId, reason);
      else send('agent-stop', {agentId, reason}, leader);
    }
    pendingStops.clear();
  }

  function receive({data: message}) {
    if (!message || message.from === tabId || (message.to && message.to !== tabId)) return;
    if (message.exclude === tabId) return;
    if (ownsRelay()) {
      receiveFollower(message);
      return;
    }
    const {type, from} = message;
    if (!lease?.waiting) return;
    if (type === 'leader-bye') {
      retireLeader(from);
      if (leader === from) findNewLeader();
      return;
    }
    if (type === 'leader-hello') {
      if (retiredLeaders.has(from)) return;
      const changed = leader !== from;
      if (changed && leader) retireLeader(leader);
      changeLeader(from);
      clearLeaderWait();
      markLeaderSeen();
      if (changed) {
        followerHello(from);
        flushStops();
      }
      for (const snapshot of message.agents) applyAgentState(snapshot);
      for (const rpc of pending.values()) dispatchRpc(rpc);
      return;
    }
    if (leader !== from) return;
    markLeaderSeen();
    switch (type) {
      case 'resync':
        rejectPending('The shared relay registration expired', (rpc) => rpc.leader === from);
        reconnectStreams();
        followerHello(from);
        break;
      case 'agent-status':
        applyAgentState(message);
        break;
      case 'rpc-head':
      case 'rpc-result': {
        const rpc = pending.get(message.id);
        if (!rpc || rpc.leader !== from) break;
        if (message.error) settle(rpc, networkError(new Error(message.error)));
        else if (type === 'rpc-head') receiveHead(rpc, message.head);
        else settle(rpc, null, message.result);
        break;
      }
      case 'sse-event':
        streams.get(message.id)?.source.receive(message.event);
        break;
    }
  }

  function tick() {
    if (ownsRelay()) {
      for (const peer of followers.values()) if (now() - peer.seen >= PEER_TIMEOUT_MS) dropFollower(peer);
      send('heartbeat');
    } else {
      if (leader && now() - leaderSeen >= leaderTimeoutMs) findNewLeader();
      else if (leader) send('heartbeat', {}, leader);
      else followerHello(null);
    }
  }

  function activateLocal() {
    for (const item of managed) if (item.active) ensureAgent(item.agentId);
    for (const stream of streams.values()) attachStream(stream);
    for (const rpc of pending.values()) dispatchRpc(rpc);
  }

  function clearHeartbeat() {
    if (heartbeat !== null) timers.clearTimeout(heartbeat);
    heartbeat = null;
  }

  function scheduleHeartbeat(delay) {
    clearHeartbeat();
    heartbeat = timers.setTimeout(() => {
      tick();
      if (lease && !direct) scheduleHeartbeat(HEARTBEAT_MS);
    }, delay);
  }

  function releaseLease(current) {
    clearHeartbeat();
    clearLeaderWait();
    clearLeaderPing();
    channel?.close();
    channel = null;
    current?.queue?.abort();
    current?.release?.();
  }

  function useDirect(current) {
    if (!current || lease !== current) return;
    if (leader && !ownsRelay()) send('follower-bye', {}, leader);
    lease = null;
    releaseLease(current);
    changeLeader(null);
    direct = true;
    flushStops();
    activateLocal();
  }

  function join() {
    tabId = nextId();
    const current = {release: null, waiting: false,
      queue: typeof win.AbortController === 'function' ? new win.AbortController() : null};
    lease = current;
    channel.onmessage = receive;
    waitForLeader(current);
    async function holdUntilRelease(lock) {
      if (lease !== current) return;
      if (!lock) {
        current.waiting = true;
        followerHello(null);
        scheduleHeartbeat(250);
        const queued = current.queue
          ? locks.request(lockName, {signal: current.queue.signal}, holdUntilRelease)
          : locks.request(lockName, holdUntilRelease);
        Promise.resolve(queued).catch(() => useDirect(current));
        return;
      }
      await new Promise((release) => {
        current.release = release;
        current.waiting = false;
        clearLeaderWait();
        changeLeader(tabId);
        activateLocal();
        leaderHello();
        flushStops();
        scheduleHeartbeat(HEARTBEAT_MS);
      });
    }
    function requestLock() {
      if (lease !== current) return;
      if (keys?.persistent === false) return useDirect(current);
      return locks.request(lockName, {ifAvailable: true}, holdUntilRelease);
    }
    // Check storage before requesting a lock: memory-only records are local to this page.
    const initial = typeof keys?.ready === 'function' ? Promise.resolve(keys.ready()).then(requestLock) : requestLock();
    Promise.resolve(initial).catch(() => useDirect(current));
  }

  function leave() {
    if (!lease) return;
    const current = lease;
    const wasLeader = ownsRelay();
    send(wasLeader ? 'leader-bye' : 'follower-bye', {}, wasLeader ? null : leader);
    lease = null;
    changeLeader(null);
    rejectPending('The tab left the shared relay');
    for (const stream of streams.values()) { stream.detach?.(); stream.detach = null; }
    for (const peer of followers.values()) dropFollower(peer);
    for (const entry of agents.values()) dropEntry(entry, 'disposed');
    releaseLease(current);
  }

  function createManagedRelay() {
    const videos = createVideoCache({store: createIdbVideoStore()});
    const mediaTimeoutMs = rpcTimeoutMs >= 30000 ? 180000 : rpcTimeoutMs;
    const item = {
      agentId: null, active: false, status: IDLE, session: 0, binding: 0,
      instance: null, rawSession: null, listeners: new Set(), streams: new Set(),
    };
    managed.add(item);

    const connection = {
      get agentId() { return item.agentId; },
      get status() { return item.status; },
      get client() { return item.active && ownsRelay() ? agents.get(item.agentId)?.connection.client ?? null : null; },
      subscribe(fn) {
        item.listeners.add(fn);
        return () => item.listeners.delete(fn);
      },
      start(agentId) {
        if (disposed || item.status.terminal || !agentId || (item.active && item.agentId === agentId)) return;
        if (item.active) {
          const previous = item.agentId;
          stopItem(item, 'switched', false);
          releaseLocal(previous);
        }
        item.agentId = agentId;
        pendingStops.delete(agentId);
        item.active = true;
        updateStatus(item, CONNECTING_STATUS);
        if (ownsRelay()) {
          const entry = ensureAgent(agentId);
          if (entry) publishAgent(entry, entry.connection.status);
        } else if (leader) {
          send('agent-start', {agentId}, leader);
        }
        for (const stream of item.streams) attachStream(stream);
      },
      stop(reason = 'stopped', agentId = item.agentId) {
        stopItem(item, reason);
        if (!agentId) return;
        if (STRONG_STOPS.has(reason)) {
          if (reason !== 'replaced' || leader || direct) pendingStops.set(agentId, reason);
          flushStops();
        } else releaseLocal(agentId);
      },
      nudge() {
        if (!item.active) return;
        if (ownsRelay()) agents.get(item.agentId)?.connection.nudge();
        else if (leader) {
          send('agent-nudge', {agentId: item.agentId}, leader);
          pingLeader();
        } else if (lease) useDirect(lease);
      },
      async resume(options) {
        if (!item.active) return false;
        if (!ownsRelay() && !leader && lease) useDirect(lease);
        if (ownsRelay()) return agents.get(item.agentId)?.connection.resume(options) ?? false;
        if (!leader) return false;

        const current = lease;
        const target = leader;
        const messagesBefore = leaderMessages;
        const binding = item.binding;
        const timeoutMs = Math.min(rpcTimeoutMs, Math.max(leaderWaitMs, 4000));
        try {
          return await rpc(item, {operation: 'resume', options}, null, timeoutMs);
        } catch (error) {
          if (item.binding !== binding) return false;
          if (error.cause instanceof SharedRelayTimeout && lease === current
              && leader === target && leaderMessages === messagesBefore) {
            retireLeader(target);
            useDirect(current);
          }
          return direct ? agents.get(item.agentId)?.connection.resume(options) ?? false : false;
        }
      },
      // A follower can await readiness, but only the owner can expose its RelayClient.
      whenConnected({signal, timeoutMs = 15000, wait = false} = {}) {
        return new Promise((resolve, reject) => {
          let timer;
          function finish(fn, value) {
            unsubscribe();
            timers.clearTimeout(timer);
            signal?.removeEventListener('abort', onAbort);
            fn(value);
          }
          function onAbort() { finish(reject, abortError(signal)); }
          function check(status) {
            if (status.state === 'connected' && !status.recovering) finish(resolve, connection.client);
            else if (status.terminal) finish(reject, new Error(`relay connection stopped: ${status.reason}`));
            else if (!wait && FAST_FAIL.has(status.reason)
              && !(status.recovering && isTransientDisconnect(status.reason))) {
              finish(reject, new Error(`relay connection unavailable: ${status.reason}`));
            }
          }
          const unsubscribe = connection.subscribe(check);
          if (signal?.aborted) return onAbort();
          signal?.addEventListener('abort', onAbort, {once: true});
          if (!wait) timer = timers.setTimeout(() => finish(reject, new Error('relay connection timed out')), timeoutMs);
          check(item.status);
        });
      },
    };

    function releaseLocal(agentId) {
      if (localHolders(agentId).length) return;
      if (ownsRelay()) pruneAgent(agentId);
      else if (leader) send('agent-stop', {agentId}, leader);
    }

    async function request(path, init) {
      if (init?.signal?.aborted) throw abortError(init.signal);
      if (!item.active) throw networkError();
      const entry = ownsRelay() && agents.get(item.agentId);
      if (entry) return entry.transport.request(path, init);
      const parts = requestParts(path, init);
      const binding = item.binding;
      parts.body = await bodyBytes(parts.body);
      if (binding !== item.binding) throw networkError();
      return rpc(item, {operation: 'request', path, parts}, init?.signal, init?.timeoutMs);
    }

    const images = new ImageCache({
      fetchImage: (path) => request(path, {headers: {accept: 'image/*'}}),
      document: doc, store: createIdbImageStore(),
    });
    const transport = {
      name: 'relay', connection, images, videos, request,
      loadVideo: (path, opts) => loadRelayVideo({
        request: (p, init) => request(p, {...init, timeoutMs: mediaTimeoutMs}), videos, path, opts,
      }),
      async upload(path, body, type, opts) {
        if (opts?.signal?.aborted) throw abortError(opts.signal);
        if (!item.active) throw networkError();
        const entry = ownsRelay() && agents.get(item.agentId);
        if (entry) return entry.transport.upload(path, body, type, opts);
        const parts = requestParts(path, {method: 'POST', headers: {'content-type': type}, body});
        const binding = item.binding;
        parts.body = await bodyBytes(parts.body);
        if (binding !== item.binding) throw networkError();
        return rpc(item, {operation: 'upload', path, parts}, opts?.signal, mediaTimeoutMs);
      },
      canStream: () => !connection.status.terminal,
      events(path) {
        const id = nextId();
        const source = new TabEventSource(path, () => {
          stream.detach?.();
          streams.delete(id);
          item.streams.delete(stream);
          if (!ownsRelay() && leader) send('sse-close', {id}, leader);
        });
        const stream = {id, item, source, detach: null};
        item.streams.add(stream);
        streams.set(id, stream);
        queueMicrotask(() => {
          if (item.active) attachStream(stream);
          else if (item.status.terminal) source.receive({type: 'error', readyState: CLOSED});
        });
        return source;
      },
      image: (path) => images.get(path),
      dispose() {
        if (!managed.delete(item)) return;
        if (!item.status.terminal) connection.stop('disposed');
        item.listeners.clear();
        images.dispose();
        videos.dispose();
      },
    };
    item.dispose = transport.dispose;
    return {connection, transport};
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    leave();
    for (const item of managed) item.dispose();
    for (const entry of agents.values()) dropEntry(entry, 'disposed');
    win.removeEventListener?.('pagehide', hide);
    win.removeEventListener?.('pageshow', show);
    win.removeEventListener?.('beforeunload', dispose);
    doc?.removeEventListener?.('freeze', leave);
    doc?.removeEventListener?.('resume', rejoin);
  }

  function hide(event) {
    if (!event.persisted) dispose();
    else leave();
  }

  function show(event) {
    if (event.persisted) rejoin();
  }

  function rejoin() {
    if (disposed || direct || lease) return;
    try {
      channel = new win.BroadcastChannel(busName);
      join();
    } catch {
      if (channel && lease) useDirect(lease);
      else {
        direct = true;
        activateLocal();
      }
    }
  }

  try {
    join();
  } catch {
    const current = lease;
    lease = null;
    releaseLease(current);
    return null;
  }
  win.addEventListener?.('pagehide', hide);
  win.addEventListener?.('pageshow', show);
  win.addEventListener?.('beforeunload', dispose);
  doc?.addEventListener?.('freeze', leave);
  doc?.addEventListener?.('resume', rejoin);
  return {createManagedRelay, dispose};
}
