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

import { MAX_RESPONSE_BODY, REQUEST_HEADERS_V2 } from '../relay/constants.js';
import { RelayEventSource } from './events.js';
import { ImageCache, createIdbImageStore } from './images.js';
import { RelayFetchResponse, RelayHeaders, abortError, networkError } from './response.js';
import { openStream } from './streams.js';

const METHODS = new Set(['GET', 'HEAD', 'POST', 'PUT']);
const MAX_ETAG_BODY = 2 * 1024 * 1024;
const textEncoder = new TextEncoder();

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

async function drain(inner, release) {
  const chunks = [];
  let size = 0;
  try {
    for await (const chunk of inner.body) { chunks.push(chunk); size += chunk.length; }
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

function createEtagCache({maxEntries = 64, maxBytes = 4 * 1024 * 1024} = {}) {
  const entries = new Map();
  let size = 0;
  let disposed = false;
  let currentGen = 0;
  let lastClient;
  function remove(key) {
    const entry = entries.get(key);
    if (!entry) return;
    entries.delete(key);
    size -= entry.bytes.length;
  }
  function clear() {
    entries.clear();
    size = 0;
    lastClient = null;
    currentGen++;
  }
  return {
    clear,
    generation: () => currentGen,
    useClient(client) {
      if (!disposed && lastClient !== client) {
        clear();
        lastClient = client;
      }
    },
    get(key) {
      const entry = entries.get(key);
      if (entry) {
        entries.delete(key);
        entries.set(key, entry);
      }
      return entry;
    },
    set(key, entry, gen) {
      if (disposed || gen !== currentGen) return;
      remove(key);
      if (entry.bytes.length > maxBytes) return;
      entries.set(key, entry);
      size += entry.bytes.length;
      while (entries.size > maxEntries || size > maxBytes) remove(entries.keys().next().value);
    },
    dispose() {
      disposed = true;
      clear();
    },
  };
}

export async function relayFetch(connection, path, init = {}, etagCache = null) {
  const signal = init?.signal ?? null;
  if (signal?.aborted) throw abortError(signal);
  const parts = requestParts(path, init);
  const requestHeaders = new Map(parts.headers);
  const cacheKey = parts.method === 'GET' && etagCache
    ? JSON.stringify([path, requestHeaders.get('accept') ?? ''])
    : null;
  let cacheEntry;
  let gen;
  let version = 1;
  const prepareHeaders = (client) => {
    version = client.version ?? 1;
    // A request waiting for a stream slot can still hold a retired client.
    if (etagCache && (!('client' in connection) || connection.client === client)) {
      etagCache.useClient(client);
      gen = etagCache.generation();
    }
    if (version >= 2) {
      if (!requestHeaders.has('accept-encoding') && typeof DecompressionStream === 'function') {
        requestHeaders.set('accept-encoding', 'gzip');
      }
      if (gen !== undefined && cacheKey !== null && !requestHeaders.has('if-none-match')) {
        cacheEntry = etagCache.get(cacheKey);
        if (cacheEntry) requestHeaders.set('if-none-match', cacheEntry.etag);
      }
    }
    return [...requestHeaders];
  };
  let opened;
  try {
    opened = await openStream(connection, {...parts, path, signal, prepareHeaders, priority: init?.priority});
  } catch (err) {
    if (signal?.aborted) throw abortError(signal);
    throw networkError(err);
  }
  const {response, release} = opened;
  let {status} = response;
  const headers = new Map(new RelayHeaders(response.headers));
  const etag = headers.get('etag');
  const revalidated = status === 304 && cacheEntry && (!etag || etag === cacheEntry.etag);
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

  const store = version >= 2 && gen !== undefined && cacheKey !== null && response.status === 200 && etag
    && /^application\/json\s*(?:;|$)/i.test(headers.get('content-type') ?? '');
  const body = drain(response, release).then(async (bytes) => {
    // Pin the body whose ETag was sent, even if another request replaced it during revalidation.
    if (revalidated) return cacheEntry.bytes.slice();
    if (gzipped) bytes = await gunzipBytes(bytes);
    if (store && bytes.length <= MAX_ETAG_BODY) {
      etagCache.set(cacheKey, {etag, bytes: bytes.slice(), headers}, gen);
    }
    return bytes;
  }).catch((err) => {
    throw signal?.aborted ? abortError(signal) : networkError(err);
  });
  body.catch(() => {});
  return new RelayFetchResponse({status, headers}, {url: path, body});
}

export function createRelayTransport({connection, images = null, document = globalThis.document} = {}) {
  const etagCache = createEtagCache();
  let session = connection.status?.session;
  const unsubscribe = connection.subscribe?.((status) => {
    if (status.state !== 'connected' || status.session !== session) etagCache.clear();
    session = status.session;
  });
  const request = (path, init) => relayFetch(connection, path, init, etagCache);
  const cache = images ?? new ImageCache({
    fetchImage: (path) => request(path, {headers: {accept: 'image/*'}}),
    document,
    store: createIdbImageStore(),
  });
  return {
    name: 'relay',
    connection,
    images: cache,
    request,
    upload: (path, body, type) => request(path, {method: 'POST', headers: {'Content-Type': type}, body}),
    canStream: () => !connection.status.terminal,
    events: (path) => new RelayEventSource(path, {connection}),
    image: (path) => cache.get(path),
    dispose() {
      unsubscribe?.();
      etagCache.dispose();
      cache.dispose();
    },
  };
}
