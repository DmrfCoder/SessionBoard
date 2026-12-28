import {isPersistableVideoPath} from './videos.js';
// The transport: how the page reaches the board's backend. Every request, event stream, image address
// and upload of the page goes through one (web/README.md, "传输层").
//
// Two implementations are planned: direct.js talks to the board the page came from (the only one
// today); the relay transport (M3-4) will carry the same calls end-to-end encrypted through the relay.
// Paths are board paths such as '/api/sessions' or '/api/sessions/<id>/uploads'; an implementation
// maps them to wherever the board is.
//
// A transport is an object with these methods:
//
//   request(path, init) -> Promise<Response>
//     fetch() semantics: `init` as for fetch (method, headers, body, cache, signal ...); resolves with a
//     Response-like object (ok, status, headers, text(), json()) once the response head has arrived and
//     rejects on network failure or abort, as fetch does.
//
//   upload(path, body, type, opts?) -> Promise<Response>
//     POST of raw bytes (a Blob or File) with Content-Type `type`; resolves like request().
//     opts.onProgress({loaded, total}) observes upload bytes without changing the wire protocol.
//
//   canStream() -> boolean
//     Whether events() can open a stream here.
//
//   events(path) -> EventStream
//     EventSource semantics. The stream has onopen, onmessage and onerror handler properties, a
//     readyState and close(). Disconnects and reconnects are expressed as EventSource does:
//     - onerror fires when the stream breaks;
//     - readyState 0 (CONNECTING) after that means the transport is reconnecting by itself, and onopen
//       fires again once it is back; messages then continue on the same object;
//     - readyState 2 (CLOSED) means it gave up (or close() was called): no further events; open a new
//       stream with events() to try again.
//     message events carry the server's `data` string.
//
//   image(path) -> string | Promise<string>
//     An address for <img src> or <a href> that shows the image at `path`: the address itself when it
//     is known at once (the direct transport, or an image already fetched), otherwise a promise of it
//     (the relay transport fetches the bytes and makes a blob: URL). A path that is not a board path,
//     such as an https:// address in a Markdown reply, is returned unchanged.
//
// Callers do not use a transport directly but the facade made by createNet(), which is what the global
// bridge exposes to the legacy scripts as Tatai.net.

export const CONNECTING = 0, OPEN = 1, CLOSED = 2;

const isThenable = value => value !== null && typeof value === 'object' && typeof value.then === 'function';

// The facade over the current transport. `use()` swaps the transport; calls made afterwards go to the
// new one, streams and requests already opened stay with the old one.
export function createNet(initial) {
  let transport = initial;
  return {
    get transport() { return transport; },
    use(next) { transport = next; },
    request: (path, init) => transport.request(path, init),
    upload: (path, body, type, opts) => transport.upload(path, body, type, opts),
    loadVideo: (path, opts) => transport.loadVideo(path, opts),
    seedVideo: (path, blob) => transport.videos?.seed(path, blob) ?? null,
    peekVideo: path => transport.videos?.peek(path) ?? null,
    evictVideo: path => transport.videos?.evict(path) ?? false,
    canStream: () => transport.canStream(),
    events: path => transport.events(path),
    // Resolve the address of an image and hand it to `apply` (for example url => img.src = url).
    // Asynchronous in shape: callers never assume the address exists when the call returns. When the
    // transport knows it at once, `apply` runs before image() returns, so the direct transport assigns
    // addresses exactly when the page always did. Resolves with the address, or null when the transport
    // could not get the image (then `apply` is not called).
    image(path, apply) {
      const address = transport.image(path);
      if (!isThenable(address)) {
        apply(address);
        return Promise.resolve(address);
      }
      return Promise.resolve(address).then(url => { apply(url); return url; }, () => null);
    },
    seedImage(path, blob) {
      return transport.images?.seed?.(path, blob) ?? null;
    },
    evictImage(path) {
      return transport.images?.evict?.(path) ?? false;
    },
    isSeededImage(path) {
      return Boolean(transport.images?.isSeeded?.(path));
    },
    peekImage(path) {
      return transport.images?.peek?.(path) ?? null;
    },
  };
}

// Each transport owns a bounded memory LRU; remote owner pages may also persist bytes.
export function createVideoCache({urlApi = globalThis.URL, maxEntries = 3, maxBytes = 128 * 1024 * 1024, store = null} = {}) {
  const entries = new Map();
  let size = 0, disposed = false;
  const remove = path => {
    const entry = entries.get(path);
    if (!entry) return false;
    entries.delete(path);
    size -= entry.size;
    urlApi.revokeObjectURL(entry.url);
    return true;
  };
  return {
    peek(path) {
      const entry = entries.get(path);
      if (!entry) return null;
      entries.delete(path);
      entries.set(path, entry);
      return entry.url;
    },
    seed(path, blob, {persist = true} = {}) {
      if (disposed || !blob || !blob.size || blob.size > maxBytes) return null;
      const existing = entries.get(path);
      if (existing?.blob === blob) {
        entries.delete(path); entries.set(path, existing); return existing.url;
      }
      remove(path);
      const url = urlApi.createObjectURL(blob);
      entries.set(path, {url, size: blob.size, blob});
      size += blob.size;
      while (entries.size > maxEntries || size > maxBytes) remove(entries.keys().next().value);
      if (persist && store && isPersistableVideoPath(path)) {
        try { Promise.resolve(store.put(path, blob)).catch(() => {}); } catch {}
      }
      return url;
    },
    get disposed() { return disposed; },
    async loadPersisted(path) {
      if (disposed || !store || !isPersistableVideoPath(path)) return null;
      try { return await store.get(path); } catch { return null; }
    },
    evict(path) {
      const removed = remove(path);
      try { if (store?.delete) Promise.resolve(store.delete(path)).catch(() => {}); } catch {}
      return removed;
    },
    dispose() { disposed = true; for (const path of entries.keys()) remove(path); },
  };
}
