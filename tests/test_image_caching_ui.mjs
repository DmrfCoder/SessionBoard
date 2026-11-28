// Tier 1 (Per-Session DOM Node LRU Cache + attachment/lazy-loading dedupe) and
// Tier 2 (Memory Blob LRU + Persistent IndexedDB Image Store + Direct Transport ImageCache) tests.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {createRequire} from 'node:module';
import path from 'node:path';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';
import vm from 'node:vm';
import * as imagesMod from '../web/src/net/images.js';
import {createDirectTransport, createNet} from '../web/src/net/index.js';
import {rawTextElements} from '../web/tools/lib/html.mjs';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const {legacy} = require('./harness/frontend.cjs');

const SID_A = '01a13466-d540-77d1-aa45-31a91ffb6766';
const SID_B = '02b24577-e651-88e2-bb56-42b0200c7877';
const PNG_BYTES = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3, 4]);

// Standards-shaped in-memory IndexedDB fake with out-of-line keys and openCursor() pruning support.
class FakeIndexedDB {
  constructor({failOpen = false} = {}) {
    this.failOpen = failOpen;
    this.dbs = new Map();
  }

  rawRecords(dbName = 'session-board-images', storeName = 'images') {
    const stores = this.dbs.get(dbName);
    return stores?.get(storeName) ?? new Map();
  }

  open(dbName) {
    const req = {result: null, error: null, onupgradeneeded: null, onsuccess: null, onerror: null};
    queueMicrotask(() => {
      if (this.failOpen) {
        req.error = new Error('IDB blocked');
        req.onerror?.({target: req});
        return;
      }
      let stores = this.dbs.get(dbName);
      const isNew = !stores;
      if (!stores) {
        stores = new Map();
        this.dbs.set(dbName, stores);
      }
      const db = {
        name: dbName,
        objectStoreNames: {contains: (name) => stores.has(name)},
        onversionchange: null,
        close() {},
        createObjectStore(name) {
          if (!stores.has(name)) stores.set(name, new Map());
          return {};
        },
        transaction(storeName) {
          if (!stores.has(storeName)) throw new Error(`store ${storeName} missing`);
          const table = stores.get(storeName);
          const tx = {oncomplete: null, onerror: null, onabort: null};
          let pendingOps = 0;
          let failed = false;
          let completionScheduled = false;
          const maybeComplete = () => {
            if (failed || pendingOps > 0 || completionScheduled) return;
            completionScheduled = true;
            setTimeout(() => {
              if (!failed && pendingOps === 0) tx.oncomplete?.({target: tx});
              else completionScheduled = false;
            }, 0);
          };
          const scheduleOp = (opReq, fn) => {
            pendingOps++;
            queueMicrotask(() => {
              try {
                opReq.result = fn();
                opReq.onsuccess?.({target: opReq});
              } catch (err) {
                failed = true;
                opReq.error = err;
                opReq.onerror?.({target: opReq});
                tx.error = err;
                tx.onerror?.({target: tx});
              } finally {
                pendingOps--;
                maybeComplete();
              }
            });
            return opReq;
          };
          tx.objectStore = () => ({
            get(key) {
              const opReq = {result: undefined, error: null, onsuccess: null, onerror: null};
              return scheduleOp(opReq, () => table.get(key));
            },
            put(value, key) {
              const opReq = {result: undefined, error: null, onsuccess: null, onerror: null};
              return scheduleOp(opReq, () => {
                // Reject raw Blob instances to mirror Safari/VM contract checks.
                if (typeof Blob === 'function' && value instanceof Blob) throw new Error('raw Blob unsupported');
                if (value && typeof value === 'object' && typeof Blob === 'function' && value.blob instanceof Blob) {
                  throw new Error('nested Blob unsupported');
                }
                table.set(key, value);
                return key;
              });
            },
            delete(key) {
              const opReq = {result: undefined, error: null, onsuccess: null, onerror: null};
              return scheduleOp(opReq, () => {
                table.delete(key);
                return undefined;
              });
            },
            openCursor() {
              const opReq = {result: null, error: null, onsuccess: null, onerror: null};
              const entries = [...table.entries()];
              let index = 0;
              const step = () => {
                scheduleOp(opReq, () => {
                  if (index >= entries.length) return null;
                  const [key, value] = entries[index++];
                  return {key, value, continue: () => step()};
                });
              };
              step();
              return opReq;
            },
          });
          return tx;
        },
      };
      req.result = db;
      if (isNew) req.onupgradeneeded?.({target: req});
      req.onsuccess?.({target: req});
    });
    return req;
  }
}

function makeFakeUrlApi() {
  let seq = 0;
  const blobs = new Map();
  const revoked = [];
  return {
    blobs,
    revoked,
    api: {
      createObjectURL(blob) {
        const url = `blob:cache-test/${++seq}`;
        blobs.set(url, blob);
        return url;
      },
      revokeObjectURL(url) {
        revoked.push(url);
        blobs.delete(url);
      },
    },
  };
}

// ----- Tier 2 tests --------------------------------------------------------------------------------------

test('isPersistableImagePath only allows immutable session images, uploads, and host icons', () => {
  assert.equal(typeof imagesMod.isPersistableImagePath, 'function', 'isPersistableImagePath must be exported');
  const {isPersistableImagePath} = imagesMod;
  assert.equal(isPersistableImagePath(`/api/sessions/${SID_A}/images/0/0`), true);
  assert.equal(isPersistableImagePath(`/api/sessions/${SID_A}/images/42/3`), true);
  assert.equal(isPersistableImagePath(`/api/sessions/${SID_A}/uploads/Ab3_-Ab3_-Ab3_-Ab3_-Zz09.png`), true);
  assert.equal(isPersistableImagePath(`/api/sessions/${SID_A}/uploads/abc123.webp`), true);
  assert.equal(isPersistableImagePath('/api/host-icons/codex.png'), true);
  assert.equal(isPersistableImagePath('/api/host-icons/antigravity.png'), true);

  assert.equal(isPersistableImagePath(`/api/sessions/${SID_A}/file-raw?path=shot.png`), false);
  assert.equal(isPersistableImagePath(`/api/drafts/${SID_A}/uploads/abc.png`), false);
  assert.equal(isPersistableImagePath(`/api/sessions/${SID_A}/images/0/0?v=1`), false);
  assert.equal(isPersistableImagePath('https://example.com/a.png'), false);
  assert.equal(isPersistableImagePath('data:image/png;base64,AA'), false);
  assert.equal(isPersistableImagePath(null), false);
});

test('Tier 2: IndexedDB image persistence survives ImageCache reload with 0 network fetches while file-raw stays unpersisted', async () => {
  assert.equal(typeof imagesMod.createIdbImageStore, 'function', 'createIdbImageStore must be exported');
  const fakeIdb = new FakeIndexedDB();
  const urlEnv = makeFakeUrlApi();
  const fetched = [];
  const fetchImage = async (path) => {
    fetched.push(path);
    return {ok: true, status: 200, blob: async () => new Blob([PNG_BYTES], {type: 'image/png'})};
  };
  const timers = {setTimeout: () => 1, clearTimeout() {}};
  const doc = {querySelectorAll: () => []};

  const imgPath = `/api/sessions/${SID_A}/images/0/0`;
  const rawPath = `/api/sessions/${SID_A}/file-raw?path=a.png`;

  // Page session 1: fetch image & file-raw once via direct transport with ImageCache + IDB store.
  const store1 = imagesMod.createIdbImageStore({indexedDB: fakeIdb});
  const cache1 = new imagesMod.ImageCache({
    fetchImage,
    URL: urlEnv.api,
    document: doc,
    timers,
    observe: false,
    store: store1,
  });
  const net1 = createNet(createDirectTransport({base: '/board', fetch: () => { throw new Error('unused'); }, images: cache1}));

  const applied1 = [];
  const blobUrl1 = await net1.image(imgPath, (u) => applied1.push(u));
  assert.match(blobUrl1, /^blob:cache-test\//);
  assert.deepEqual(applied1, [blobUrl1]);
  assert.deepEqual(fetched, [imgPath]);

  // Synchronous hit on second call in same session
  let syncUrl = null;
  net1.image(imgPath, (u) => { syncUrl = u; });
  assert.equal(syncUrl, blobUrl1);

  // file-raw is cached in memory during session, NOT persisted to IDB
  const rawBlob1 = await net1.image(rawPath, () => {});
  assert.match(rawBlob1, /^blob:cache-test\//);
  let syncRaw = null;
  net1.image(rawPath, (u) => { syncRaw = u; });
  assert.equal(syncRaw, rawBlob1);

  // Non-/api/ URLs pass through createDirectTransport unchanged
  let extUrl = null;
  net1.image('https://example.com/pic.png', (u) => { extUrl = u; });
  assert.equal(extUrl, 'https://example.com/pic.png');

  // Allow background IDB put() transaction to complete
  await new Promise((r) => setTimeout(r, 30));

  const stored = fakeIdb.rawRecords().get(imgPath);
  assert.ok(stored, 'session image should be persisted in IndexedDB');
  assert.ok(stored.bytes instanceof Uint8Array, 'persisted bytes must be Uint8Array, not raw Blob');
  assert.equal(stored.type, 'image/png');
  assert.equal(stored.size, PNG_BYTES.byteLength);
  assert.equal(fakeIdb.rawRecords().has(rawPath), false, 'file-raw must NOT be persisted in IndexedDB');

  // Simulate full page reload: dispose old in-memory ImageCache, create brand-new store & ImageCache over same IDB
  cache1.dispose();
  const fetchedBeforeReload = fetched.length;

  const store2 = imagesMod.createIdbImageStore({indexedDB: fakeIdb});
  const cache2 = new imagesMod.ImageCache({
    fetchImage,
    URL: urlEnv.api,
    document: doc,
    timers,
    observe: false,
    store: store2,
  });
  const net2 = createNet(createDirectTransport({base: '/board', fetch: () => { throw new Error('unused'); }, images: cache2}));

  const blobUrl2 = await net2.image(imgPath, () => {});
  assert.match(blobUrl2, /^blob:cache-test\//);
  assert.equal(fetched.length, fetchedBeforeReload, 'persisted image resolved from IndexedDB with 0 network fetches');
  const hydratedBlob = urlEnv.blobs.get(blobUrl2);
  assert.deepEqual(new Uint8Array(await hydratedBlob.arrayBuffer()), PNG_BYTES);

  // Reloading file-raw DOES hit network again so disk edits stay fresh
  await net2.image(rawPath, () => {});
  assert.equal(fetched.length, fetchedBeforeReload + 1, 'file-raw re-fetches after reload');

  cache2.dispose();
});

test('Tier 2: createIdbImageStore enforces maxEntries and maxBytes pruning and handles blocked IDB gracefully', async () => {
  const fakeIdb = new FakeIndexedDB();
  let clock = 1000;
  const store = imagesMod.createIdbImageStore({
    indexedDB: fakeIdb,
    maxEntries: 2,
    maxBytes: 100,
    now: () => (clock += 10),
  });
  const mkBlob = (len) => new Blob([new Uint8Array(len).fill(7)], {type: 'image/png'});

  await store.put(`/api/sessions/${SID_A}/images/0/0`, mkBlob(20));
  await store.put(`/api/sessions/${SID_A}/images/0/1`, mkBlob(20));
  await store.put(`/api/sessions/${SID_A}/images/0/2`, mkBlob(20));
  assert.equal(fakeIdb.rawRecords().size, 2, 'maxEntries=2 evicts oldest');
  assert.equal(fakeIdb.rawRecords().has(`/api/sessions/${SID_A}/images/0/0`), false);
  assert.equal(fakeIdb.rawRecords().has(`/api/sessions/${SID_A}/images/0/2`), true);

  // Exceeding maxBytes evicts older entries
  await store.put(`/api/sessions/${SID_A}/images/0/3`, mkBlob(90));
  assert.equal(fakeIdb.rawRecords().size, 1, 'maxBytes=100 evicts older entry when combined size > 100');
  assert.equal(fakeIdb.rawRecords().has(`/api/sessions/${SID_A}/images/0/3`), true);

  // Blocked IDB returns null on get() and silently no-ops on put()
  const blocked = imagesMod.createIdbImageStore({indexedDB: new FakeIndexedDB({failOpen: true})});
  assert.equal(await blocked.get(`/api/sessions/${SID_A}/images/0/0`), null);
  await blocked.put(`/api/sessions/${SID_A}/images/0/0`, mkBlob(10));
});

// ----- Tier 1 tests --------------------------------------------------------------------------------------

class MiniElement {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.dataset = {};
    this.className = '';
    this.textContent = '';
    this.hidden = false;
    this.checked = false;
    this.value = '';
    this.title = '';
    this.scrollTop = 0;
    this._classes = new Set();
    this.classList = {
      add: (...cs) => cs.forEach((c) => this._classes.add(c)),
      remove: (...cs) => cs.forEach((c) => this._classes.delete(c)),
      toggle: (c, force) => {
        if (force === undefined) {
          if (this._classes.has(c)) { this._classes.delete(c); return false; }
          this._classes.add(c); return true;
        }
        if (force) this._classes.add(c); else this._classes.delete(c);
        return !!force;
      },
      contains: (c) => this._classes.has(c),
    };
  }
  get firstChild() { return this.children[0] || null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const idx = this.parentNode.children.indexOf(this);
    return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
  }
  append(...nodes) {
    for (const n of nodes) {
      if (n && typeof n === 'object') {
        n.remove?.();
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  insertBefore(node, ref) {
    node.remove?.();
    node.parentNode = this;
    if (!ref) {
      this.children.push(node);
      return node;
    }
    const idx = this.children.indexOf(ref);
    if (idx < 0) this.children.push(node);
    else this.children.splice(idx, 0, node);
    return node;
  }
  replaceChildren(...nodes) {
    for (const c of this.children) c.parentNode = null;
    this.children = [];
    this.append(...nodes);
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  setAttribute(k, v) {
    this.attributes.set(k, String(v));
    if (k === 'src') this._src = String(v);
    if (k === 'href') this._href = String(v);
  }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  hasAttribute(k) { return this.attributes.has(k); }
  removeAttribute(k) { this.attributes.delete(k); }
  set src(v) { this._src = String(v); this.attributes.set('src', String(v)); }
  get src() { return this._src || ''; }
  set href(v) { this._href = String(v); this.attributes.set('href', String(v)); }
  get href() { return this._href || ''; }
  addEventListener() {}
  focus() {}
  scrollIntoView() {}
  querySelectorAll(selector) {
    const out = [];
    const match = (el) => {
      if (selector === 'img') return el.tagName === 'IMG';
      if (selector === 'img[src^="blob:"]') return el.tagName === 'IMG' && el.src.startsWith('blob:');
      if (selector === 'a[href]') return el.tagName === 'A' && el.hasAttribute('href');
      if (selector === 'pre') return el.tagName === 'PRE';
      if (selector === 'code') return el.tagName === 'CODE';
      return false;
    };
    const walk = (node) => {
      for (const child of node.children || []) {
        if (match(child)) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

function createTier1Harness({syncBlob = true, hasUrl = null} = {}) {
  const els = new Map();
  const getEl = (id) => {
    if (!els.has(id)) els.set(id, new MiniElement('div'));
    return els.get(id);
  };
  const imageCalls = [];
  let blobSeq = 0;
  const urlByPath = new Map();
  const resolveImage = (path, apply) => {
    imageCalls.push(path);
    if (syncBlob) {
      let u = urlByPath.get(path);
      if (!u) { u = `blob:dom-test/${++blobSeq}`; urlByPath.set(path, u); }
      apply(u);
      return Promise.resolve(u);
    }
    return Promise.resolve().then(() => {
      const u = `/board${path}`;
      apply(u);
      return u;
    });
  };
  const liveUrls = new Set();
  const transport = {
    name: 'direct',
    images: hasUrl ? {hasUrl} : {hasUrl: (u) => liveUrls.has(u) || [...urlByPath.values()].includes(u)},
  };
  const messagesEl = getEl('messages');
  const conversationEl = getEl('conversation');
  const scope = {
    Date, Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error, Intl,
    setTimeout, clearTimeout,
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: () => {},
    URLSearchParams, encodeURIComponent,
    URL: {revokeObjectURL() {}},
    boardBase: '',
    boardPath: (p) => p,
    $: getEl,
    messages: messagesEl,
    conversation: conversationEl,
    list: getEl('list'),
    draft: null,
    endDraft() {},
    isListVisible: () => true,
    saveListScroll() {},
    listScrollFrame: 0,
    savedListScrollTop: 0,
    restoringListScroll: false,
    clearPendingPhotos() {},
    schedulePromptResize() {},
    renderQuestions() {},
    renderList() {},
    showTask() {},
    refreshMessages() {},
    refreshFollowup() {},
    refreshQuestions() {},
    refreshConfirmation() {},
    selectedProvider: () => 'codex',
    providerName: () => 'Codex',
    assistantLabel(label) { label.textContent = 'Codex'; },
    empty(text) { const d = new MiniElement('div'); d.className = 'empty'; d.textContent = text; return d; },
    createConversationScroller: () => ({reset() {}, beforeRender() {}, afterRender() {}, latest() {}}),
    createDraftStore: () => ({save() {}, load: () => ''}),
    idbConversationStore: () => null,
    localStorage: {getItem: () => null, setItem() {}},
    window: {localStorage: {getItem: () => null, setItem() {}}},
    location: {pathname: '/', search: ''},
    history: {state: null, length: 1, replaceState() {}, pushState() {}},
    document: {
      createElement: (tag) => new MiniElement(tag),
      createTextNode: (t) => ({nodeType: 3, tagName: '#TEXT', textContent: t}),
    },
    Tatai: {
      net: {
        transport,
        image: resolveImage,
      },
    },
  };
  vm.createContext(scope);
  vm.runInContext(
    legacy('message-cache.js', 'state.js', 'messages.js', 'outbox.js', 'markdown.js', 'conversation.js', 'navigation.js')
      + '\nglobalThis.__test = { get tasks(){return tasks}, set tasks(v){tasks=v}, messageCache, get sessionNodeCaches(){return typeof sessionNodeCaches!=="undefined"?sessionNodeCaches:null} };',
    scope,
  );
  return {scope, api: scope.__test, imageCalls, messagesEl, urlByPath};
}

test('Tier 1: switching A -> B -> A reuses exact DOM <section> and <img> instances and deduplicates net.image', () => {
  const {scope, api, imageCalls, messagesEl} = createTier1Harness({syncBlob: true});
  const msgA = [{
    role: 'user',
    text: 'Look at this screenshot',
    timestamp: '2026-11-24T10:00:00Z',
    images: [{url: `/api/sessions/${SID_A}/uploads/abc.png`, alt: 'shot.png'}],
  }];
  const msgB = [{
    role: 'user',
    text: 'Session B message',
    timestamp: '2026-11-24T10:05:00Z',
    images: [{url: `/api/sessions/${SID_B}/uploads/def.png`, alt: 'b.png'}],
  }];
  api.tasks = [
    {session_id: SID_A, provider: 'codex', status: 'completed'},
    {session_id: SID_B, provider: 'codex', status: 'completed'},
  ];
  api.messageCache.save(SID_A, msgA, 1, 'stamp-a');
  api.messageCache.save(SID_B, msgB, 1, 'stamp-b');

  // Open Session A
  scope.select(SID_A);
  assert.equal(messagesEl.children.length, 1);
  const sectionA = messagesEl.children[0];
  const imgA = sectionA.querySelector('img');
  assert.ok(imgA, 'Session A should render an <img>');
  assert.equal(imageCalls.filter((p) => p === `/api/sessions/${SID_A}/uploads/abc.png`).length, 1, 'Tatai.net.image called once per attachment, not twice');
  assert.equal(imgA.decoding, 'async');
  assert.notEqual(imgA.loading, 'lazy', 'synchronous blob: URL skips lazy loading for instant paint');

  // Switch to Session B
  scope.select(SID_B);
  assert.equal(messagesEl.children.length, 1);
  const sectionB = messagesEl.children[0];
  assert.notEqual(sectionB, sectionA);
  const callsAfterB = imageCalls.length;

  // Switch back to Session A -> EXACT SAME DOM <section> and <img> instances, 0 extra net.image calls!
  scope.select(SID_A);
  assert.equal(messagesEl.children.length, 1);
  assert.equal(messagesEl.children[0], sectionA, 'exact same <section> DOM node reused on return to Session A');
  assert.equal(messagesEl.children[0].querySelector('img'), imgA, 'exact same <img> DOM node reused');
  assert.equal(imageCalls.length, callsAfterB, 'no re-calling Tatai.net.image when DOM nodes are reused');
});

test('Tier 1: async non-blob images keep loading="lazy" and decoding="async"', async () => {
  const {scope, api, messagesEl} = createTier1Harness({syncBlob: false});
  const msgA = [{
    role: 'user',
    text: 'Slow image',
    timestamp: '2026-11-24T10:00:00Z',
    images: [{url: `/api/sessions/${SID_A}/uploads/slow.png`, alt: 'slow.png'}],
  }];
  api.tasks = [{session_id: SID_A, provider: 'codex', status: 'completed'}];
  api.messageCache.save(SID_A, msgA, 1, 'stamp-a');
  scope.select(SID_A);
  const img = messagesEl.children[0].querySelector('img');
  assert.equal(img.decoding, 'async');
  assert.equal(img.loading, 'lazy');
});

test('Tier 1: sessionNodeCaches evicts beyond SESSION_NODE_CACHE_LIMIT (8) and drops stale revoked blob nodes', () => {
  const revoked = new Set();
  const {scope, api, messagesEl} = createTier1Harness({
    syncBlob: true,
    hasUrl: (u) => !revoked.has(u),
  });
  const ids = Array.from({length: 10}, (_, i) => `00000000-0000-4000-8000-00000000000${i}`);
  api.tasks = ids.map((id) => ({session_id: id, provider: 'codex', status: 'completed'}));
  for (const id of ids) {
    api.messageCache.save(id, [{
      role: 'user',
      text: `msg-${id}`,
      timestamp: '2026-11-24T10:00:00Z',
      images: [{url: `/api/sessions/${id}/uploads/a.png`, alt: 'a.png'}],
    }], 1, `s-${id}`);
  }

  const sections = new Map();
  for (const id of ids) {
    scope.select(id);
    sections.set(id, messagesEl.children[0]);
  }
  assert.equal(api.sessionNodeCaches?.size, 8, 'LRU cap holds at most 8 inactive sessions');

  // Oldest session (ids[0]) was evicted -> recreated on re-select
  scope.select(ids[0]);
  assert.notEqual(messagesEl.children[0], sections.get(ids[0]), 'evicted session rebuilds DOM node');

  // Recent session (ids[8]) is still in LRU -> reused unless its blob URL was revoked
  scope.select(ids[8]);
  assert.equal(messagesEl.children[0], sections.get(ids[8]), 'recent session reuses exact DOM node');

  // Simulate ImageCache.sweep() revoking ids[8]'s blob URL while parked
  const img8Url = sections.get(ids[8]).querySelector('img').src;
  scope.select(ids[9]);
  revoked.add(img8Url);
  scope.select(ids[8]);
  assert.notEqual(messagesEl.children[0], sections.get(ids[8]), 'node with revoked blob: URL is rebuilt cleanly instead of showing broken image');
});

test('Tier 1: outbox.js deduplicates net.image and sets decoding/loading properly', () => {
  const {scope, imageCalls} = createTier1Harness({syncBlob: true});
  const node = scope.optimisticNode({
    requestId: 'req-1',
    text: 'Follow up with image',
    state: 'delivered',
    images: [{url: `/api/sessions/${SID_A}/uploads/out1.png`, alt: 'out1.png'}],
  });
  const img = node.querySelector('img');
  assert.ok(img);
  assert.equal(imageCalls.filter((p) => p === `/api/sessions/${SID_A}/uploads/out1.png`).length, 1);
  assert.equal(img.decoding, 'async');
  assert.notEqual(img.loading, 'lazy');
});

test('Tier 2 built bundle: real browser globals wire direct ImageCache + IndexedDB persistence across page reloads', async () => {
  const page = fs.readFileSync(path.join(ROOT, 'assets/dashboard.html'), 'utf8');
  const [bundle] = rawTextElements(page).filter((e) => e.kind === 'inline');
  const fakeIdb = new FakeIndexedDB();
  const urlEnv = makeFakeUrlApi();
  const fetchCalls = [];
  const runPage = () => {
    const context = {
      document: {
        querySelector: (s) => (s === 'meta[name="board-base-path"]' ? {content: '/condex'} : null),
        querySelectorAll: () => [],
      },
      fetch(url, init) {
        fetchCalls.push([url, init]);
        return Promise.resolve({ok: true, status: 200, blob: async () => new Blob([PNG_BYTES], {type: 'image/png'})});
      },
      EventSource: function EventSource() {},
      indexedDB: fakeIdb,
      URL: urlEnv.api,
      Blob,
      Uint8Array,
      ArrayBuffer,
      Promise,
      setTimeout,
      clearTimeout,
      addEventListener() {},
    };
    vm.createContext(context);
    vm.runInContext(bundle.content, context);
    return context.Tatai.net;
  };

  const imgPath = `/api/sessions/${SID_A}/images/0/0`;
  const net1 = runPage();
  const firstUrl = await net1.image(imgPath, () => {});
  assert.match(firstUrl, /^blob:cache-test\//);
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0][0], `/condex${imgPath}`);
  await new Promise((r) => setTimeout(r, 30));
  net1.transport.dispose();

  // Brand-new page load over same IndexedDB -> 0 network fetches!
  const net2 = runPage();
  const secondUrl = await net2.image(imgPath, () => {});
  assert.match(secondUrl, /^blob:cache-test\//);
  assert.equal(fetchCalls.length, 1, 'second page load serves immutable session image from IndexedDB with 0 network fetches');
  net2.transport.dispose();
});

test('Local uploaded image seeding: ImageCache.seed serves instant RAM blob, persists to IndexedDB, and attachManagedImage never flashes spinner before decode', async () => {
  const fakeIdb = new FakeIndexedDB();
  const urlEnv = makeFakeUrlApi();
  const fetched = [];
  const fetchImage = async (p) => {
    fetched.push(p);
    return {ok: true, status: 200, blob: async () => new Blob([PNG_BYTES], {type: 'image/png'})};
  };
  const timers = {setTimeout: () => 1, clearTimeout() {}};
  const doc = {querySelectorAll: () => []};

  const store1 = imagesMod.createIdbImageStore({indexedDB: fakeIdb});
  const cache1 = new imagesMod.ImageCache({
    fetchImage,
    URL: urlEnv.api,
    document: doc,
    timers,
    observe: false,
    store: store1,
  });
  const net1 = createNet(createDirectTransport({base: '', fetch: fetchImage, images: cache1}));
  const uploadPath = `/api/sessions/${SID_A}/uploads/Ab3_-Ab3_-Ab3_-Ab3_-Zz09.png`;
  const localBlob = new Blob([PNG_BYTES], {type: 'image/png'});

  // Seed directly from locally uploaded blob -> synchronous hit, 0 network requests.
  const seededUrl = net1.seedImage(uploadPath, localBlob);
  assert.match(seededUrl, /^blob:cache-test\//);
  assert.equal(net1.isSeededImage(uploadPath), true);

  let appliedSync = null;
  net1.image(uploadPath, (u) => { appliedSync = u; });
  assert.equal(appliedSync, seededUrl, 'seeded local upload resolves synchronously without Promise delay');
  assert.equal(fetched.length, 0, 'seeded local upload must never trigger a network download');

  // Wait for async IndexedDB persist, then open a brand-new cache -> still 0 network fetches!
  await new Promise((r) => setTimeout(r, 30));
  cache1.dispose();

  const store2 = imagesMod.createIdbImageStore({indexedDB: fakeIdb});
  const cache2 = new imagesMod.ImageCache({
    fetchImage,
    URL: urlEnv.api,
    document: doc,
    timers,
    observe: false,
    store: store2,
  });
  const reloadedUrl = await cache2.get(uploadPath);
  assert.match(reloadedUrl, /^blob:cache-test\//);
  assert.equal(fetched.length, 0, 'seeded local upload persists to IndexedDB and survives reload with 0 network fetches');

  // Evict seeded entry -> subsequent get() fetches from network cleanly.
  cache2.seed(`/api/sessions/${SID_A}/images/3/0`, localBlob);
  assert.equal(cache2.isSeeded(`/api/sessions/${SID_A}/images/3/0`), true);
  assert.equal(cache2.evict(`/api/sessions/${SID_A}/images/3/0`), true);
  assert.equal(cache2.isSeeded(`/api/sessions/${SID_A}/images/3/0`), false);
  await cache2.get(`/api/sessions/${SID_A}/images/3/0`);
  assert.equal(fetched.length, 1);
  cache2.dispose();

  // attachManagedImage with sync blob URL where img.complete is initially false (WebKit/WKWebView decode frame):
  // MUST NOT add .is-img-loading spinner!
  const listeners = new Map();
  const loadingClasses = new Set();
  const fakeContainer = {
    classList: {
      add(c) { loadingClasses.add(c); },
      remove(c) { loadingClasses.delete(c); },
      contains(c) { return loadingClasses.has(c); },
    },
  };
  const fakeImg = {
    src: '',
    complete: false,
    naturalWidth: 0,
    loading: '',
    decoding: 'async',
    dataset: {},
    getAttribute(k) { return k === 'src' ? this.src : null; },
    removeAttribute(k) { if (k === 'loading') this.loading = ''; },
    addEventListener(ev, fn) { listeners.set(ev, fn); },
    removeEventListener(ev) { listeners.delete(ev); },
  };
  const scope = {
    Tatai: {
      net: {
        image(_p, apply) {
          apply(seededUrl);
          return Promise.resolve(seededUrl);
        },
        isSeededImage: () => true,
        evictImage: () => true,
      },
    },
    URL: urlEnv.api,
    Map,
    Set,
    Date,
    Number,
    String,
    Array,
    RegExp,
    Promise,
    uiText: (_k, d) => d,
  };
  vm.createContext(scope);
  vm.runInContext(legacy('messages.js'), scope);
  scope.attachManagedImage(fakeImg, fakeContainer, uploadPath);
  assert.equal(fakeImg.src, seededUrl);
  assert.equal(fakeContainer.classList.contains('is-img-loading'), false, 'sync local blob URL must never show loading spinner while decoding');
  assert.equal(fakeImg.dataset.imgPending, undefined);
});
