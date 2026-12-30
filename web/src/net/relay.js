import {createIdbVideoStore} from './videos.js';
import {createVideoCache} from './transport.js';
import {observeBlobUpload} from '../relay/client.js';
// The relay transport: the same interface as the direct transport (transport.js), carried end-to-end
// encrypted through the relay by a RelayConnection (web/src/remote/connection.js).
//
// - request(): a fetch() look-alike. Only headers allowed by the negotiated protocol are sent;
//   `cache`, `credentials` and the like have no meaning
//   here and are ignored. AbortSignal cancels the stream. The response body is drained in the background
//   as soon as the head arrives, so a body the page never reads still frees its stream and returns its
//   flow-control credit (the page often drops the body of a failed request).
// - upload(): POST of a Blob/File, streamed in slices under flow control by the core.
// - events(): RelayEventSource (events.js), EventSource semantics over an encrypted stream.
// - image(): bytes over the relay, handed out as blob: URLs by an ImageCache (images.js).
// Streams per session are limited to what the computer announced in ACCEPT (streams.js).

import { BrokerScope, BrokerStatus, MAX_RESPONSE_BODY, REQUEST_HEADERS_V2 } from '../relay/constants.js';
import { RelayEventSource, dispatchRelayEvent } from './events.js';
import { ImageCache, createIdbImageStore } from './images.js';
import { RelayFetchResponse, RelayHeaders, abortError, networkError } from './response.js';
import { openStream } from './streams.js';

const METHODS = new Set(['GET', 'HEAD', 'POST', 'PUT']);
const MAX_ETAG_BODY = 4 * 1024 * 1024;
const RELAY_IMAGE_CONCURRENCY = 2;
const HIGH_PRIORITY_PATHS = new Set(['/api/sessions', '/api/sessions/search', '/api/summary', '/api/share/session', '/api/events']);
const HIGH_PRIORITY_SESSION_LEAVES = new Set(['messages', 'followup', 'questions', 'confirmation', 'team']);
const LOW_PRIORITY_SESSION_LEAVES = new Set(['images', 'uploads', 'file-raw', 'file']);
const textEncoder = new TextEncoder();

export function inferRelayPriority(method, path) {
  if (method === 'POST' || method === 'PUT') return 'high';
  const clean = String(path || '').split('?', 1)[0];
  if (HIGH_PRIORITY_PATHS.has(clean) || clean === '/api/approvals' || clean.startsWith('/api/approvals/')) {
    return 'high';
  }
  const parts = clean.split('/');
  if (parts[1] === 'api' && parts[2] === 'sessions' && parts[3] && parts[4]) {
    if (LOW_PRIORITY_SESSION_LEAVES.has(parts[4])) return 'low';
    if (HIGH_PRIORITY_SESSION_LEAVES.has(parts[4])) return 'high';
    if (parts[4] === 'worktree' && parts[5] === 'status') return 'high';
  }
  return 'normal';
}

function headerEntries(headers) {
  if (!headers) return [];
  if (headers instanceof Map || Array.isArray(headers)) return [...headers];
  if (typeof headers.forEach === 'function') {
    const out = [];
    headers.forEach((value, name) => out.push([name, value]));
    return out;
  }
  return Object.entries(headers);
}

// fetch init -> what the core sends. Throws TypeError where fetch() would reject the arguments.
export function requestParts(path, init = {}) {
  if (typeof path !== 'string' || !/^\/[\x21-\x7e]*$/.test(path) || path.includes('#')) {
    throw new TypeError('the relay transport only carries board paths such as /api/...');
  }
  const method = String(init?.method ?? 'GET').toUpperCase();
  if (!METHODS.has(method)) throw new TypeError(`method ${method} is not carried by the relay`);
  const headers = [];
  for (const [rawName, rawValue] of headerEntries(init?.headers)) {
    const name = String(rawName).toLowerCase();
    if (!REQUEST_HEADERS_V2.includes(name) || headers.some(([n]) => n === name)) continue;
    headers.push([name, String(rawValue)]);
  }
  let body = init?.body ?? null;
  if (body !== null && (method === 'GET' || method === 'HEAD')) throw new TypeError('GET/HEAD requests cannot have a body');
  const hasType = headers.some(([n]) => n === 'content-type');
  if (typeof body === 'string') {
    if (!hasType) headers.push(['content-type', 'text/plain;charset=UTF-8']);
    body = textEncoder.encode(body);
  } else if (typeof Blob !== 'undefined' && body instanceof Blob) {
    if (!hasType && body.type) headers.push(['content-type', body.type]);
  } else if (body !== null && !(body instanceof ArrayBuffer) && !ArrayBuffer.isView(body)) {
    throw new TypeError('the relay transport sends strings, Blobs and bytes only');
  }
  return {method, headers, body};
}

async function drain(inner, release, onDownloadProgress) {
  const chunks = [];
  let size = 0;
  try {
    const total = Number(new RelayHeaders(inner.headers).get('content-length')) || 0;
    for await (const chunk of inner.body) {
      chunks.push(chunk); size += chunk.length;
      try { onDownloadProgress?.({loaded: size, total}); } catch {}
    }
  } finally {
    release();
  }
  return joinChunks(chunks, size);
}

function joinChunks(chunks, size) {
  const out = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { out.set(chunk, offset); offset += chunk.length; }
  return out;
}

async function gunzipBytes(bytes, maxBytes = MAX_RESPONSE_BODY) {
  const reader = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip')).getReader();
  const chunks = [];
  let size = 0;
  try {
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      size += value.length;
      if (size > maxBytes) {
        await reader.cancel();
        throw new RangeError('Decompressed relay response exceeds the size limit');
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  return joinChunks(chunks, size);
}

function createEtagCache(connection, {maxEntries = 64, maxBytes = 8 * 1024 * 1024} = {}) {
  const entries = new Map();
  let size = 0;
  let disposed = false;
  let clearGen = 0;
  let clientGen = 0;
  let activeClient = null;
  let activeSession;
  let activeVersion;
  let agentId;
  let canChat;
  let terminal = false;
  function remove(key) {
    const entry = entries.get(key);
    if (!entry) return;
    entries.delete(key);
    size -= entry.bytes.length;
  }
  function clear() {
    entries.clear();
    size = 0;
    clearGen++;
  }
  function useClient(client, session) {
    if (client === activeClient && session === activeSession) return;
    activeClient = client;
    activeSession = session;
    clientGen++;
  }
  function sync(status = connection.status, resolvedClient = activeClient) {
    if (disposed) return;
    const nextAgentId = connection.agentId ?? status?.agentId;
    const nextCanChat = status?.canChat;
    const nextTerminal = Boolean(status?.terminal);
    const connected = !status?.state || status.state === 'connected';
    const client = connected && !nextTerminal
      ? ('client' in connection ? connection.client : resolvedClient) ?? null
      : null;
    const version = client ? client.version ?? 1 : null;
    const downgraded = version !== null && version < 2
      && (client !== activeClient || version !== activeVersion);
    if ((nextTerminal && !terminal) || nextAgentId !== agentId || nextCanChat !== canChat || downgraded) clear();
    agentId = nextAgentId;
    canChat = nextCanChat;
    terminal = nextTerminal;
    activeVersion = version;
    useClient(client, status?.session);
  }
  function isCurrent(lease) {
    if (disposed || !lease) return false;
    sync();
    return lease.client === activeClient
      && lease.clientGen === clientGen && lease.clearGen === clearGen;
  }
  sync();
  return {
    sync,
    isCurrent,
    bind(client) {
      sync(connection.status, client);
      if (!disposed && client === activeClient && activeVersion >= 2) return {client, clientGen, clearGen};
    },
    get(key, lease) {
      if (!isCurrent(lease)) return undefined;
      const entry = entries.get(key);
      if (entry) {
        entries.delete(key);
        entries.set(key, entry);
      }
      return entry;
    },
    set(key, entry, lease) {
      if (!isCurrent(lease)) return;
      remove(key);
      if (entry.bytes.length > maxBytes) return;
      entries.set(key, entry);
      size += entry.bytes.length;
      while (entries.size > maxEntries || size > maxBytes) remove(entries.keys().next().value);
    },
    dispose() {
      disposed = true;
      activeClient = null;
      clear();
    },
  };
}

// Only canonical JSON reads can use the mirror; writes, searches and historical windows stay E2EE.
function brokerRoute(path, broker) {
  const url = new URL(path, 'https://board.invalid');
  const params = url.searchParams, clean = url.pathname;
  const only = (keys) => [...params.keys()].every((key) => keys.includes(key));
  if (broker.hasGrant(BrokerScope.OWNER)) {
    if (clean === '/api/summary' && only([])) return {topic: 'board:summary'};
    if (clean === '/api/sessions' && only(['detail', 'include_archived', 'since_rev'])
      && (!params.has('detail') || params.get('detail') === 'slim')
      && (!params.has('include_archived') || params.get('include_archived') === '0')) return {topic: 'board:sessions'};
    if (clean === '/api/approvals' && only(['state']) && (!params.has('state') || params.get('state') === 'pending')) return {topic: 'board:approvals'};
  }
  if (broker.hasGrant(BrokerScope.SHARE)) {
    const direct = /^\/api\/share\/(session|messages|meta|questions|followup|confirmation)$/.exec(clean);
    if (direct && (direct[1] !== 'messages' || params.get('include_meta') !== '1')
      && only(direct[1] === 'messages' ? ['include_meta', 'tail', 'since', 'rev', 'stamp', 'pv', 'ws', 'max_delta', 'tail_fallback'] : [])) {
      const leaf = direct[1];
      return {topic: `share:${['questions', 'followup', 'confirmation'].includes(leaf) ? 'meta' : leaf}`,
        field: ['questions', 'followup', 'confirmation'].includes(leaf) ? leaf : null, messages: leaf === 'messages', params};
    }
  }
  const match = /^\/api\/sessions\/([^/]+)\/(messages|questions|followup|confirmation|team)$/.exec(clean);
  if (!match) return null;
  let sid;
  try { sid = decodeURIComponent(match[1]); } catch { return null; }
  if (!sid || sid.includes(':') || sid.includes('/')) return null;
  const leaf = match[2];
  if (leaf === 'messages' && params.get('include_meta') === '1') return null;
  if (!only(leaf === 'messages' ? ['include_meta', 'tail', 'since', 'rev', 'stamp', 'pv', 'ws', 'max_delta', 'tail_fallback'] : [])) return null;
  if (broker.hasGrant(BrokerScope.OWNER)) return {topic: `session:${sid}:${leaf === 'messages' ? 'messages' : 'meta'}`,
    sid, field: leaf === 'messages' ? null : leaf, messages: leaf === 'messages', params};
  if (leaf !== 'team' && broker.hasGrant(BrokerScope.SHARE)) return {topic: leaf === 'messages' ? 'share:messages' : 'share:meta',
    shareSid: sid, field: leaf === 'messages' ? null : leaf, messages: leaf === 'messages', params};
  return null;
}

function abortable(promise, signal) {
  if (!signal) return promise;
  if (signal.aborted) return Promise.reject(abortError(signal));
  return new Promise((resolve, reject) => {
    const aborted = () => { cleanup(); reject(abortError(signal)); };
    const cleanup = () => signal.removeEventListener('abort', aborted);
    signal.addEventListener('abort', aborted, {once: true});
    promise.then((value) => { cleanup(); resolve(value); }, (err) => { cleanup(); reject(err); });
  });
}
async function brokerRead(connection, path, signal, init = {}) {
  const broker = connection.broker;
  if (!broker?.hasGrant() || connection.status?.terminal) return null;
  const route = brokerRoute(path, broker);
  if (!route) return null;
  const isBackground = init?.brokerWatch === false || init?.background === true || init?.priority === 'low';
  const read = async (topic) => broker.isTopicLive(topic) && broker.getCachedJson(topic) !== undefined
    ? broker.getCachedJson(topic) : broker.fetchOnce(topic, {timeoutMs: init?.brokerTimeoutMs ?? 9000});
  if (route.shareSid) {
    const data = await abortable(read('share:session'), signal);
    const sid = data?.session?.session_id ?? data?.session_id;
    if (sid !== route.shareSid) return null; // Never map a different session onto a shared plaintext mirror.
  }
  const checkQuestionIds = route.field === 'questions' && Array.isArray(init?.expectedQuestionIds);
  const expectedQuestionIds = new Set(checkQuestionIds
    ? init.expectedQuestionIds.filter((qid) => typeof qid === 'string' && qid) : []);
  const questionsMatchExpected = (value) => {
    if (!checkQuestionIds) return true;
    if (!Array.isArray(value?.pending) || value.pending.some((item) => typeof item?.id !== 'string' || !item.id)) return false;
    const seen = new Set(value.pending.map((item) => item.id));
    return seen.size === expectedQuestionIds.size && [...expectedQuestionIds].every((qid) => seen.has(qid));
  };
  if (checkQuestionIds && broker.isTopicLive(route.topic) && broker.getCachedJson(route.topic) !== undefined
    && !questionsMatchExpected(broker.getCachedJson(route.topic)?.questions)) return null;
  if (route.sid && route.messages && !isBackground) await abortable(broker.watchSession(route.sid), signal);
  const data = await abortable(read(route.topic), signal);
  if (signal?.aborted) throw abortError(signal);
  // A revoke/reconnect while waiting must not return stale plaintext.
  const scope = route.topic.startsWith('share:') ? BrokerScope.SHARE : BrokerScope.OWNER;
  if (connection.broker !== broker || !broker.hasGrant(scope) || !broker.isTopicLive(route.topic)) return null;
  let json = route.field ? data?.[route.field] : data;
  if (json === undefined || json === null) return null;
  if (checkQuestionIds && !questionsMatchExpected(json)) return null;
  if (route.messages && !Array.isArray(json)) {
    const params = route.params, cachedWs = json.window_start ?? json.start ?? 0;
    const cachedTotal = json.total ?? cachedWs + json.messages.length;
    const reqWs = Number(params.get('ws')), reqSince = Number(params.get('since'));
    // Preserve loaded history when the cloud tail still overlaps its local window.
    if (params.has('ws') && params.has('since') && reqWs < cachedWs) {
      if (params.get('stamp') === json.stamp && params.get('rev') === String(json.revision) && reqSince === cachedTotal) {
        json = {...json, messages: [], start: cachedTotal, total: cachedTotal, window_start: reqWs,
          has_more: reqWs > 0, delta: false, unchanged: true, window_reset: false};
      } else if (Number.isInteger(reqWs) && Number.isInteger(reqSince) && cachedWs < reqSince
        && Array.isArray(json.messages) && json.messages.length > 0) {
        json = {...json, start: cachedWs, total: cachedTotal, window_start: reqWs,
          has_more: reqWs > 0, delta: false, unchanged: false, window_reset: false, broker_tail_splice: true};
        delete json.window_sig;
        delete json.prefix_sig_v2;
        delete json.prefix_sig;
      } else return null;
    } else json = {...json, delta: false, unchanged: false, window_reset: true};
  }
  return new RelayFetchResponse({status: 200, headers: [['content-type', 'application/json;charset=utf-8']]},
    {url: path, body: Promise.resolve(textEncoder.encode(JSON.stringify(json)))});
}

// An EventSource-compatible adapter that can switch after a late CHANNEL_KEY and across reconnects.
// A v3 ACCEPT alone is not capability: old relays/sources still fall back after a short grant grace.
class BrokerEventSource {
  CONNECTING = 0; OPEN = 1; CLOSED = 2; readyState = 0;
  onopen = null; onmessage = null; onerror = null; withCredentials = false;
  #connection; #listeners = new Map(); #detach = null; #unsubscribe = null; #broker = null;
  #fallback = null; #timer = null; #seq = 0; #generation = 0;
  constructor(path, connection) {
    this.url = path; this.#connection = connection;
    this.#unsubscribe = connection.subscribe?.(() => this.#refresh());
    this.#refresh();
  }
  addEventListener(type, fn) {
    if (!this.#listeners.has(type)) this.#listeners.set(type, new Set());
    this.#listeners.get(type).add(fn);
  }
  removeEventListener(type, fn) { this.#listeners.get(type)?.delete(fn); }
  #emit(type, fields = {}) { dispatchRelayEvent(this, this.#listeners, {type, ...fields}); }
  #refresh() {
    if (this.readyState === 2) return;
    const connection = this.#connection, broker = connection.broker;
    if (broker !== this.#broker) {
      this.#detach?.(); this.#broker = broker;
      this.#detach = broker?.addUpdateListener((event) => {
        if (event.type === 'grant') { this.#refresh(); return; }
        if (!broker.hasGrant() || connection.status?.state !== 'connected') return;
        this.#activate();
        const seq = ++this.#seq;
        // Emit the legacy hint before its matching notification token; distinct topics need one sequence.
        this.#emit('delta', {data: JSON.stringify({seq, sids: event.changedSids?.length || event.topic === 'board:sessions' ? event.changedSids : null})});
        this.#emit('message', {data: `broker.${connection.status?.session ?? 0}.${seq}`, lastEventId: String(seq)});
      });
    }
    if (connection.status?.terminal) {
      this.#fallback?.close(); this.#fallback = null;
      clearTimeout(this.#timer); this.#timer = null;
      this.readyState = 2; this.#detach?.(); this.#unsubscribe?.(); this.#emit('error'); return;
    }
    if (connection.status?.state === 'connected' && broker?.hasGrant()) { this.#activate(); return; }
    if (this.#fallback) return;
    if (this.readyState === 1) { this.readyState = 0; this.#emit('error'); }
    if (connection.status?.state === 'connected' && (connection.status.protocolVersion ?? connection.client?.version ?? 1) >= 3) {
      if (!this.#timer) this.#timer = setTimeout(() => { this.#timer = null; if (this.readyState !== 2 && !this.#broker?.hasGrant()) this.#useFallback(); }, 250);
    } else if (connection.status?.state === 'connected' || !connection.subscribe) this.#useFallback();
  }
  #activate() {
    clearTimeout(this.#timer); this.#timer = null;
    this.#fallback?.close(); this.#fallback = null;
    if (this.readyState === 1) return;
    this.readyState = 1;
    const generation = this.#generation;
    queueMicrotask(() => { if (generation === this.#generation && this.readyState === 1) this.#emit('open'); });
  }
  #useFallback() {
    if (this.#fallback || this.readyState === 2) return;
    const source = this.#fallback = new RelayEventSource(this.url, {connection: this.#connection});
    for (const type of ['open', 'error', 'message', 'delta', 'ping']) source.addEventListener(type, (event) => {
      if (this.#fallback !== source || this.readyState === 2) return;
      this.readyState = source.readyState;
      this.#emit(type, {data: event.data, lastEventId: event.lastEventId});
    });
  }
  close() {
    if (this.readyState === 2) return;
    this.readyState = 2; this.#generation++;
    clearTimeout(this.#timer); this.#fallback?.close(); this.#detach?.(); this.#unsubscribe?.();
  }
}

export async function relayFetch(connection, path, init = {}, etagCache = null) {
  const signal = init?.signal ?? null;
  if (signal?.aborted) throw abortError(signal);
  const parts = requestParts(path, init);
  if (parts.method === 'GET' && init?.bypassBroker !== true) {
    try { const cached = await brokerRead(connection, path, signal, init); if (cached) return cached; }
    catch (err) {
      if (signal?.aborted) throw abortError(signal);
      if (connection.broker?.hasGrant()) {
        // An online cloud timeout must not double the source's work with a direct retry.
        if (err?.brokerCode === 'timeout' || err?.brokerStatus === BrokerStatus.MISS_TIMEOUT) throw networkError(err);
        if (err?.brokerStatus !== BrokerStatus.NOT_FOUND && err?.brokerStatus !== BrokerStatus.FORBIDDEN
          && !(err instanceof RangeError)) throw networkError(err);
      }
    }
  }
  // Separate observer identity for concurrent uploads of the same local File (slice is zero-copy).
  if (typeof init?.onUploadProgress === 'function' && parts.body instanceof Blob) parts.body = parts.body.slice(0, parts.body.size, parts.body.type);
  const requestHeaders = new Map(parts.headers);
  const cacheKey = parts.method === 'GET' && etagCache
    ? JSON.stringify([path, requestHeaders.get('accept') ?? ''])
    : null;
  let cacheEntry;
  let lease;
  // Capture the cache generations before openStream can queue for a slot on this client.
  const streamConnection = cacheKey === null ? connection : {
    get status() { return connection.status; },
    async whenConnected(options) {
      const client = await connection.whenConnected(options);
      lease = etagCache.bind(client);
      return client;
    },
  };
  const prepareHeaders = (client) => {
    const version = client.version ?? 1;
    if (version >= 2) {
      if (!requestHeaders.has('accept-encoding') && typeof DecompressionStream === 'function') {
        requestHeaders.set('accept-encoding', 'gzip');
      }
      if (lease && !requestHeaders.has('if-none-match')) {
        cacheEntry = etagCache.get(cacheKey, lease);
        if (cacheEntry) requestHeaders.set('if-none-match', cacheEntry.etag);
      }
    }
    return [...requestHeaders];
  };
  const priority = init?.priority ?? inferRelayPriority(parts.method, path);
  let opened;
  const stopObserving = observeBlobUpload(parts.body, init?.onUploadProgress);
  try {
    opened = await openStream(streamConnection, {...parts, path, signal, prepareHeaders, priority});
  } catch (err) {
    stopObserving();
    if (signal?.aborted) throw abortError(signal);
    throw networkError(err);
  }
  const {response, release} = opened;
  let {status} = response;
  const headers = new Map(new RelayHeaders(response.headers));
  const etag = headers.get('etag');
  const revalidated = status === 304 && cacheEntry && (!etag || etag === cacheEntry.etag)
    && etagCache.isCurrent(lease);
  const gzipped = parts.method !== 'HEAD' && status !== 304
    && headers.get('content-encoding')?.trim().toLowerCase() === 'gzip';
  if (gzipped || revalidated) {
    headers.delete('content-encoding');
    headers.delete('content-length');
  }
  if (revalidated) {
    status = 200;
    for (const [name, value] of cacheEntry.headers) {
      if (!headers.has(name)) headers.set(name, value);
    }
  }

  const store = lease && response.status === 200 && etag
    && /^application\/json\s*(?:;|$)/i.test(headers.get('content-type') ?? '');
  const body = drain(response, () => { release(); stopObserving(); }, init?.onDownloadProgress).then(async (bytes) => {
    // Pin the body whose ETag was sent, even if another request replaced it during revalidation.
    if (revalidated) return cacheEntry.bytes.slice();
    if (gzipped) bytes = await gunzipBytes(bytes);
    if (store && bytes.length <= MAX_ETAG_BODY) {
      etagCache.set(cacheKey, {etag, bytes: bytes.slice(), headers}, lease);
    }
    return bytes;
  }).catch((err) => {
    throw signal?.aborted ? abortError(signal) : networkError(err);
  });
  body.catch(() => {});
  return new RelayFetchResponse({status, headers}, {url: path, body});
}

export async function loadRelayVideo({request, videos, path, opts}) {
  if (opts?.signal?.aborted) throw abortError(opts.signal);
  const hit = videos.peek(path);
  if (hit) return hit;
  if (videos.disposed) throw new Error('视频缓存已释放');
  if (videos.loadPersisted) {
    const cached = await videos.loadPersisted(path);
    if (opts?.signal?.aborted) throw abortError(opts.signal);
    if (videos.disposed) throw new Error('视频缓存已释放');
    if (cached?.size > 0 && cached.size <= 64 * 1024 * 1024) {
      const url = videos.seed(path, cached, {persist: false});
      if (!url) throw new Error('视频缓存已释放');
      return url;
    }
  }
  let response;
  try {
    response = await request(path, {headers: {accept: 'video/*'}, priority: 'normal',
      signal: opts?.signal, onDownloadProgress: opts?.onProgress});
  } catch (err) {
    if (/MESSAGE_TOO_LARGE|size limit|body too large/i.test(String(err?.message || '') + ' ' + String(err?.cause?.message || ''))) {
      throw new Error('远程电脑端暂不支持此视频大小，请升级电脑端 Tower 后重试');
    }
    throw err;
  }
  if (!response.ok) throw new Error(response.status === 413
    ? '视频过大，请升级远程电脑端 Tower 后重试（413）' : '视频加载失败（HTTP ' + response.status + '）');
  let blob;
  try { blob = await response.blob(); } catch (err) {
    if (/MESSAGE_TOO_LARGE|size limit|body too large/i.test(String(err?.message || '') + ' ' + String(err?.cause?.message || ''))) {
      throw new Error('远程电脑端暂不支持此视频大小，请升级电脑端 Tower 后重试');
    }
    throw err;
  }
  if (opts?.signal?.aborted) throw abortError(opts.signal);
  if (blob.size > 64 * 1024 * 1024) throw new RangeError('视频不能超过 64 MB');
  const url = videos.seed(path, blob);
  if (!url) throw new Error('视频缓存已释放');
  return url;
}

export function createRelayTransport({connection, images = null, videoStore = undefined, videos = null, document = globalThis.document} = {}) {
  const videoCache = videos ?? createVideoCache({store: videoStore === undefined ? createIdbVideoStore() : videoStore});
  const etagCache = createEtagCache(connection);
  const unsubscribe = connection.subscribe?.(etagCache.sync);
  const request = (path, init) => relayFetch(connection, path, init, etagCache);
  const cache = images ?? new ImageCache({
    fetchImage: (path) => request(path, {headers: {accept: 'image/*'}, priority: 'low'}),
    document,
    store: createIdbImageStore(),
    maxConcurrentFetches: RELAY_IMAGE_CONCURRENCY,
  });
  return {
    name: 'relay',
    connection,
    images: cache,
    videos: videoCache,
    loadVideo: (path, opts) => loadRelayVideo({request, videos: videoCache, path, opts}),
    request,
    upload: (path, body, type, opts) => request(path, {method: 'POST', headers: {'Content-Type': type}, body,
      signal: opts?.signal, onUploadProgress: opts?.onProgress}),
    canStream: () => !connection.status.terminal,
    events: (path) => path === '/api/events' ? new BrokerEventSource(path, connection) : new RelayEventSource(path, {connection}),
    image: (path) => cache.get(path),
    dispose() {
      unsubscribe?.();
      etagCache.dispose();
      cache.dispose();
      videoCache.dispose();
    },
  };
}
