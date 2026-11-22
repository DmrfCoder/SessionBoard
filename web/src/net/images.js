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

export class ImageCache {
  #fetchImage; #URL; #now; #limits; #document; #entries = new Map(); #broken = null; #observer = null;
  #sweepTimer = null; #timers;

  constructor({
    fetchImage, URL: urlApi = globalThis.URL, now = () => Date.now(), document = globalThis.document,
    maxEntries = 160, maxBytes = 48 * 1024 * 1024, idleMs = 120000, timers = globalThis, observe = true,
  }) {
    this.#fetchImage = fetchImage;
    this.#URL = urlApi;
    this.#now = now;
    this.#document = document;
    this.#timers = timers;
    this.#limits = {maxEntries, maxBytes, idleMs};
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

  // The empty image used for every failure; one per cache, revoked on dispose().
  broken() {
    if (!this.#broken) this.#broken = this.#URL.createObjectURL(new Blob([], {type: 'image/png'}));
    return this.#broken;
  }

  // An address now (string) or later (promise of a string).
  get(path) {
    if (typeof path !== 'string') return this.broken();
    if (/^(?:data|blob):/i.test(path)) return path;
    if (!API_PATH.test(path)) return this.broken();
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

  async #load(path, entry) {
    try {
      const response = await this.#fetchImage(path);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const blob = await response.blob();
      if (this.#entries.get(path) !== entry) return this.broken();
      entry.url = this.#URL.createObjectURL(blob);
      entry.size = blob.size;
      entry.pending = null;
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
