// The relay transport: the same interface as the direct transport (transport.js), carried end-to-end
// encrypted through the relay by a RelayConnection (web/src/remote/connection.js).
//
// - request(): a fetch() look-alike. Only the protocol's request header whitelist is sent (accept,
//   content-type, last-event-id; specification 8.1); `cache`, `credentials` and the like have no meaning
//   here and are ignored. AbortSignal cancels the stream. The response body is drained in the background
//   as soon as the head arrives, so a body the page never reads still frees its stream and returns its
//   flow-control credit (the page often drops the body of a failed request).
// - upload(): POST of a Blob/File, streamed in slices under flow control by the core.
// - events(): RelayEventSource (events.js), EventSource semantics over an encrypted stream.
// - image(): bytes over the relay, handed out as blob: URLs by an ImageCache (images.js).
// Streams per session are limited to what the computer announced in ACCEPT (streams.js).

import { REQUEST_HEADERS } from '../relay/constants.js';
import { RelayEventSource } from './events.js';
import { ImageCache, createIdbImageStore } from './images.js';
import { RelayFetchResponse, abortError, networkError } from './response.js';
import { openStream } from './streams.js';

const METHODS = new Set(['GET', 'HEAD', 'POST', 'PUT']);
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
    if (!REQUEST_HEADERS.includes(name) || headers.some(([n]) => n === name)) continue;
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
  const out = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { out.set(chunk, offset); offset += chunk.length; }
  return out;
}

export async function relayFetch(connection, path, init = {}) {
  const signal = init?.signal ?? null;
  if (signal?.aborted) throw abortError(signal);
  const parts = requestParts(path, init);
  let opened;
  try {
    opened = await openStream(connection, {...parts, path, signal});
  } catch (err) {
    if (signal?.aborted) throw abortError(signal);
    throw networkError(err);
  }
  const body = drain(opened.response, opened.release).catch((err) => {
    throw signal?.aborted ? abortError(signal) : networkError(err);
  });
  body.catch(() => {});
  return new RelayFetchResponse(opened.response, {url: path, body});
}

export function createRelayTransport({connection, images = null, document = globalThis.document} = {}) {
  const cache = images ?? new ImageCache({
    fetchImage: (path) => relayFetch(connection, path, {headers: {accept: 'image/*'}}),
    document,
    store: createIdbImageStore(),
  });
  return {
    name: 'relay',
    connection,
    images: cache,
    request: (path, init) => relayFetch(connection, path, init),
    upload: (path, body, type) => relayFetch(connection, path, {method: 'POST', headers: {'Content-Type': type}, body}),
    canStream: () => !connection.status.terminal,
    events: (path) => new RelayEventSource(path, {connection}),
    image: (path) => cache.get(path),
    dispose: () => cache.dispose(),
  };
}
