// Images for the relay transport. The page asks for an address it can put into <img src> / <a href>; over
// the relay the bytes are fetched on the encrypted session and handed out as blob: URLs.
//
// - The same path is fetched once: a cached address comes back synchronously (so re-rendered lists do not
//   flicker), a fetch in flight is shared.
// - Only /api/ paths are fetched. data: and blob: addresses are returned as they are. Anything else (an
//   https:// image in a Markdown reply, a relative path) is NOT requested -- the shell's CSP would block
//   third-party images anyway and a relative path would go to the relay's web server -- and gets the
//   "broken" address instead, as does a failed fetch: an empty image, so <img> fires `error` exactly as a
//   404 does on the direct page (the host icons fall back to their SVG on that).
// - Memory: blob: URLs stay valid while an element in the document shows them. Unreferenced ones are
//   revoked once the cache is over its limits (least recently used first) or after `idleMs` without a
//   reference. Removing nodes triggers a sweep (MutationObserver); leaving the page (dispose) revokes all.
// Failures are not cached, so the next render tries again.

const API_PATH = /^\/api\//;
const PERSISTABLE_IMAGE_PATH = /^\/api\/(?:sessions\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/(?:images\/\d+\/\d+|uploads\/[A-Za-z0-9_-]+\.(?:jpg|png|webp|gif|poster\.jpg))|host-icons\/[a-z0-9_-]+\.png)$/;
const MAX_PERSIST_BYTES = 16 * 1024 * 1024;
const IDB_STORE = 'images';

export function isPersistableImagePath(path) {
  return typeof path === 'string' && PERSISTABLE_IMAGE_PATH.test(path);
}

// Persistent IndexedDB blob store for immutable session images, uploads, and host icons.
// Stores raw Uint8Array bytes (not Blob instances) for Safari/WebKit and VM compatibility.
export function createIdbImageStore({
  indexedDB: idb = globalThis.indexedDB,
  dbName = 'session-board-images',
  maxEntries = 180,
  maxBytes = 120 * 1024 * 1024,
  now = () => Date.now(),
} = {}) {
  if (!idb || typeof idb.open !== 'function') return null;
  let opening = null;
  const openDb = () => {
    if (opening) return opening;
    opening = new Promise((resolve, reject) => {
      try {
        const req = idb.open(dbName, 1);
        req.onupgradeneeded = () => {
          const res = req.result;
          if (!res.objectStoreNames.contains(IDB_STORE)) res.createObjectStore(IDB_STORE);
        };
        req.onsuccess = () => {
          const db = req.result;
          db.onversionchange = () => {
            try { db.close(); } catch {}
            opening = null;
          };
          resolve(db);
        };
        req.onerror = () => {
          opening = null;
          reject(req.error || new Error('IndexedDB open failed'));
        };
      } catch (err) {
        opening = null;
        reject(err);
      }
    });
    return opening;
  };
  const run = (mode, work) => openDb().then((db) => new Promise((resolve, reject) => {
    let settled = false;
    let result;
    const done = (value) => { result = value; };
    const finish = () => { if (!settled) { settled = true; resolve(result); } };
    const fail = (err) => { if (!settled) { settled = true; reject(err); } };
    try {
      const tx = db.transaction(IDB_STORE, mode);
      const store = tx.objectStore(IDB_STORE);
      tx.oncomplete = finish;
      tx.onerror = () => fail(tx.error);
      tx.onabort = () => fail(tx.error || new Error('IndexedDB transaction aborted'));
      work(store, done, fail);
    } catch (err) {
      fail(err);
    }
  }));
  return {
    async get(path) {
      if (typeof path !== 'string' || !path || typeof Blob !== 'function') return null;
      try {
        const record = await run('readonly', (store, done, fail) => {
          const req = store.get(path);
          req.onsuccess = () => done(req.result ?? null);
          req.onerror = () => fail(req.error);
        });
        const raw = record?.bytes;
        const isBuffer = raw instanceof ArrayBuffer || Object.prototype.toString.call(raw) === '[object ArrayBuffer]';
        const len = isBuffer ? raw.byteLength : (ArrayBuffer.isView(raw) ? raw.byteLength : 0);
        if (!len) return null;
        return new Blob([raw], {type: record.type || 'image/png'});
      } catch {
        return null;
      }
    },
    async put(path, blob) {
      if (!isPersistableImagePath(path)) return;
      if (blob?.type?.startsWith('video/')) return;
      if (typeof Blob !== 'function' || !(blob instanceof Blob) || blob.size <= 0 || blob.size > MAX_PERSIST_BYTES) return;
      try {
        const buf = await blob.arrayBuffer();
        const bytes = new Uint8Array(buf);
        if (!bytes.byteLength || bytes.byteLength > MAX_PERSIST_BYTES) return;
        const record = {bytes, type: blob.type || 'image/png', size: bytes.byteLength, savedAt: now()};
        await run('readwrite', (store, _done, fail) => {
          const putReq = store.put(record, path);
          putReq.onerror = () => fail(putReq.error);
          if (typeof store.openCursor === 'function') {
            putReq.onsuccess = () => {
              try {
                const curReq = store.openCursor();
                const seen = [];
                curReq.onerror = () => {};
                curReq.onsuccess = () => {
                  const cursor = curReq.result;
                  if (cursor) {
                    const val = cursor.value;
                    seen.push({
                      key: cursor.key,
                      savedAt: Number(val?.savedAt || 0),
                      size: Number(val?.size || val?.bytes?.byteLength || 0),
                    });
                    cursor.continue();
                    return;
                  }
                  let count = seen.length;
                  let total = seen.reduce((sum, item) => sum + item.size, 0);
                  if (count <= maxEntries && total <= maxBytes) return;
                  seen.sort((a, b) => {
                    if (a.savedAt !== b.savedAt) return a.savedAt - b.savedAt;
                    if (a.key === path) return 1;
                    if (b.key === path) return -1;
                    return 0;
                  });
                  for (const item of seen) {
                    if (count <= maxEntries && total <= maxBytes) break;
                    if (item.key === path) continue;
                    store.delete(item.key);
                    count--;
                    total -= item.size;
                  }
                };
              } catch {}
            };
          }
        });
      } catch {}
    },
  };
}

export class ImageCache {
  #fetchImage; #URL; #now; #limits; #document; #store; #entries = new Map(); #broken = null; #observer = null;
  #sweepTimer = null; #timers; #maxConcurrentFetches; #activeFetches = 0; #fetchWaiters = [];

  constructor({
    fetchImage, URL: urlApi = globalThis.URL, now = () => Date.now(), document = globalThis.document,
    maxEntries = 240, maxBytes = 96 * 1024 * 1024, idleMs = 1800000, timers = globalThis, observe = true,
    store = null, maxConcurrentFetches = Infinity,
  }) {
    this.#fetchImage = fetchImage;
    this.#URL = urlApi;
    this.#now = now;
    this.#document = document;
    this.#store = store;
    this.#timers = timers;
    this.#limits = {maxEntries, maxBytes, idleMs};
    this.#maxConcurrentFetches = Number.isFinite(maxConcurrentFetches) ? Math.max(1, maxConcurrentFetches) : Infinity;
    if (observe && document && typeof globalThis.MutationObserver === 'function') {
      this.#observer = new globalThis.MutationObserver((records) => {
        if (records.some((r) => r.removedNodes.length)) this.scheduleSweep();
      });
      const root = document.documentElement ?? document.body;
      if (root) this.#observer.observe(root, {childList: true, subtree: true});
    }
  }

  get size() { return [...this.#entries.values()].filter((e) => e.url).length; }
  get bytes() { return [...this.#entries.values()].reduce((sum, e) => sum + (e.size || 0), 0); }

  hasUrl(url) {
    if (typeof url !== 'string' || !url) return false;
    for (const entry of this.#entries.values()) {
      if (entry.url === url) return true;
    }
    return false;
  }

  // The empty image used for every failure; one per cache, revoked on dispose().
  broken() {
    if (!this.#broken) this.#broken = this.#URL.createObjectURL(new Blob([], {type: 'image/png'}));
    return this.#broken;
  }

  // Seed the cache directly from a locally uploaded Blob/File so the transcript displays it
  // immediately without re-downloading over the network or relay, and persist to IndexedDB.
  seed(path, blob) {
    if (typeof path !== 'string' || !API_PATH.test(path)) return null;
    if (!blob || typeof blob !== 'object' || blob.type?.startsWith('video/') || /\.(?:mp4|mov|webm|m4v)(?:[?#]|$)/i.test(path)) return null;
    const size = typeof blob.size === 'number' ? blob.size : 0;
    if (size <= 0) return null;
    const existing = this.#entries.get(path);
    if (existing?.url) {
      this.#entries.delete(path);
      this.#entries.set(path, existing);
      existing.used = this.#now();
      return existing.url;
    }
    let url = null;
    try {
      url = this.#URL.createObjectURL(blob);
    } catch {
      return null;
    }
    if (!url) return null;
    const entry = {url, size, used: this.#now(), unreferencedSince: null, pending: null, seeded: true};
    this.#entries.delete(path);
    this.#entries.set(path, entry);
    if (this.#store && isPersistableImagePath(path) && size <= MAX_PERSIST_BYTES) {
      Promise.resolve(this.#store.put(path, blob)).catch(() => {});
    }
    this.scheduleSweep();
    return url;
  }

  isSeeded(path) {
    return typeof path === 'string' && Boolean(this.#entries.get(path)?.seeded);
  }

  peek(path) {
    if (typeof path !== 'string') return null;
    if (/^(?:data|blob):/i.test(path)) return path;
    return this.#entries.get(path)?.url ?? null;
  }

  evict(path) {
    if (typeof path !== 'string') return false;
    const entry = this.#entries.get(path);
    if (!entry) return false;
    this.#entries.delete(path);
    if (entry.url) {
      try { this.#URL.revokeObjectURL(entry.url); } catch {}
    }
    return true;
  }

  // An address now (string) or later (promise of a string).
  get(path) {
    if (typeof path !== 'string') return this.broken();
    if (/^(?:data|blob):/i.test(path)) return path;
    if (!API_PATH.test(path) || /\.(?:mp4|mov|webm|m4v)(?:[?#]|$)/i.test(path)) return this.broken();
    const entry = this.#entries.get(path);
    if (entry) {
      this.#entries.delete(path);
      this.#entries.set(path, entry);   // most recently used last
      entry.used = this.#now();
      return entry.url ?? entry.pending;
    }
    const fresh = {url: null, size: 0, used: this.#now(), unreferencedSince: null, pending: null};
    fresh.pending = this.#load(path, fresh);
    this.#entries.set(path, fresh);
    return fresh.pending;
  }

  async #acquireFetchSlot() {
    if (this.#activeFetches < this.#maxConcurrentFetches) {
      this.#activeFetches++;
      return;
    }
    await new Promise((resolve) => this.#fetchWaiters.push(resolve));
  }

  #releaseFetchSlot() {
    const next = this.#fetchWaiters.shift();
    if (next) next();
    else this.#activeFetches = Math.max(0, this.#activeFetches - 1);
  }

  async #load(path, entry) {
    try {
      const persistable = Boolean(this.#store) && isPersistableImagePath(path);
      if (persistable) {
        let cachedBlob = null;
        try {
          cachedBlob = await this.#store.get(path);
        } catch {
          cachedBlob = null;
        }
        if (cachedBlob && cachedBlob.size > 0) {
          if (this.#entries.get(path) !== entry) return this.broken();
          entry.url = this.#URL.createObjectURL(cachedBlob);
          entry.size = cachedBlob.size;
          entry.pending = null;
          this.scheduleSweep();
          return entry.url;
        }
      }
      let blob;
      await this.#acquireFetchSlot();
      try {
        if (this.#entries.get(path) !== entry) return this.broken();
        const response = await this.#fetchImage(path);
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        blob = await response.blob();
      } finally {
        this.#releaseFetchSlot();
      }
      if (this.#entries.get(path) !== entry) return this.broken();
      entry.url = this.#URL.createObjectURL(blob);
      entry.size = blob.size;
      entry.pending = null;
      if (persistable && blob.size > 0 && blob.size <= MAX_PERSIST_BYTES) {
        Promise.resolve(this.#store.put(path, blob)).catch(() => {});
      }
      this.scheduleSweep();
      return entry.url;
    } catch {
      if (this.#entries.get(path) === entry) this.#entries.delete(path);
      return this.broken();
    }
  }

  // Addresses the document currently shows (src/href of img, a, link and source elements).
  #referenced() {
    const found = new Set();
    const doc = this.#document;
    if (!doc?.querySelectorAll) return found;
    for (const el of doc.querySelectorAll('img[src^="blob:"],a[href^="blob:"],link[href^="blob:"],source[src^="blob:"]')) {
      found.add(el.getAttribute('src') ?? el.getAttribute('href'));
    }
    return found;
  }

  scheduleSweep(delay = 1000) {
    if (this.#sweepTimer !== null) return;
    this.#sweepTimer = this.#timers.setTimeout(() => {
      this.#sweepTimer = null;
      this.sweep();
    }, delay);
  }

  sweep() {
    const now = this.#now();
    const referenced = this.#referenced();
    const ready = [...this.#entries.entries()].filter(([, e]) => e.url);
    for (const [, entry] of ready) {
      if (referenced.has(entry.url)) entry.unreferencedSince = null;
      else entry.unreferencedSince ??= now;
    }
    let count = ready.length, bytes = ready.reduce((sum, [, e]) => sum + e.size, 0);
    for (const [path, entry] of ready) {        // least recently used first
      if (entry.unreferencedSince === null) continue;
      const over = count > this.#limits.maxEntries || bytes > this.#limits.maxBytes;
      if (!over && now - entry.unreferencedSince < this.#limits.idleMs) continue;
      this.#URL.revokeObjectURL(entry.url);
      this.#entries.delete(path);
      count--;
      bytes -= entry.size;
    }
  }

  // Leaving the page: revoke everything.
  dispose() {
    this.#observer?.disconnect();
    if (this.#sweepTimer !== null) this.#timers.clearTimeout(this.#sweepTimer);
    this.#sweepTimer = null;
    for (const entry of this.#entries.values()) if (entry.url) this.#URL.revokeObjectURL(entry.url);
    this.#entries.clear();
    if (this.#broken) this.#URL.revokeObjectURL(this.#broken);
    this.#broken = null;
  }
}
