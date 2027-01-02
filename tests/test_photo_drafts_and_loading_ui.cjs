const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy} = require('./harness/frontend.cjs');

const markedSrc = fs.readFileSync('assets/vendor/marked.umd.js', 'utf8');
const baseCss = fs.readFileSync('web/src/styles/base.css', 'utf8');
const composerCss = fs.readFileSync('web/src/styles/composer.css', 'utf8');
const detailCss = fs.readFileSync('web/src/styles/detail.css', 'utf8');
const mobileCss = fs.readFileSync('web/src/styles/mobile.css', 'utf8');
const filePreviewCss = fs.readFileSync('web/src/styles/file-preview.css', 'utf8');
const zhCnSrc = fs.readFileSync('web/src/i18n/zh-CN.js', 'utf8');
const dashboardHtmlPath = 'assets/dashboard.html';

const SID_A = '11111111-1111-4111-8111-111111111111';
const SID_B = '22222222-2222-4222-8222-222222222222';
const PNG_A = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3, 4]);
const PNG_B = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 5, 6, 7, 8]);
const PNG_C = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 9, 10, 11, 12]);

function loadMarked() {
  const ctx = {};
  ctx.globalThis = ctx;
  ctx.window = ctx;
  ctx.self = ctx;
  vm.createContext(ctx);
  vm.runInContext(markedSrc, ctx);
  return ctx.marked;
}
const marked = loadMarked();

class FakeIndexedDB {
  constructor() { this.dbs = new Map(); }
  raw(dbName = 'session-board-photo-drafts', storeName = 'photo_drafts') {
    return this.dbs.get(dbName)?.get(storeName) || new Map();
  }
  open(dbName) {
    const req = {result: null, error: null, onupgradeneeded: null, onsuccess: null, onerror: null};
    queueMicrotask(() => {
      let stores = this.dbs.get(dbName);
      const isNew = !stores;
      if (!stores) { stores = new Map(); this.dbs.set(dbName, stores); }
      const db = {
        objectStoreNames: {contains: n => stores.has(n)},
        onversionchange: null,
        close() {},
        createObjectStore(n) { if (!stores.has(n)) stores.set(n, new Map()); return {}; },
        transaction(storeName) {
          const table = stores.get(storeName);
          const tx = {oncomplete: null, onerror: null, onabort: null};
          let pending = 0, failed = false, scheduled = false;
          const maybeDone = () => {
            if (failed || pending > 0 || scheduled) return;
            scheduled = true;
            setTimeout(() => { if (!failed && pending === 0) tx.oncomplete?.({target: tx}); else scheduled = false; }, 0);
          };
          const schedule = (opReq, fn) => {
            pending++;
            queueMicrotask(() => {
              try { opReq.result = fn(); opReq.onsuccess?.({target: opReq}); }
              catch (err) { failed = true; opReq.error = err; opReq.onerror?.({target: opReq}); tx.error = err; tx.onerror?.({target: tx}); }
              finally { pending--; maybeDone(); }
            });
            return opReq;
          };
          tx.objectStore = () => ({
            get: k => schedule({result: undefined, error: null, onsuccess: null, onerror: null}, () => table.get(k)),
            put: (v, k) => schedule({result: undefined, error: null, onsuccess: null, onerror: null}, () => { table.set(k, v); return k; }),
            delete: k => schedule({result: undefined, error: null, onsuccess: null, onerror: null}, () => { table.delete(k); }),
            openCursor() {
              const opReq = {result: null, error: null, onsuccess: null, onerror: null};
              const entries = [...table.entries()];
              let i = 0;
              const step = () => schedule(opReq, () => {
                if (i >= entries.length) return null;
                const [key, value] = entries[i++];
                return {key, value, continue: () => step()};
              });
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

function matchesSimple(el, part) {
  if (!el || el.tagName === '#TEXT') return false;
  let rest = part.trim();
  if (!rest) return false;
  const tagMatch = /^[a-z0-9-]+/i.exec(rest);
  if (tagMatch) {
    if (el.tagName !== tagMatch[0].toUpperCase()) return false;
    rest = rest.slice(tagMatch[0].length);
  }
  for (const m of rest.matchAll(/#([a-z0-9_-]+)/gi)) if (el.id !== m[1]) return false;
  for (const m of rest.matchAll(/\.([a-z0-9_-]+)/gi)) if (!el.classList.contains(m[1])) return false;
  for (const m of rest.matchAll(/\[([a-z0-9_-]+)(?:="([^"]*)")?\]/gi)) {
    const val = el.getAttribute(m[1]);
    if (val === null || val === undefined) return false;
    if (m[2] !== undefined && val !== m[2]) return false;
  }
  return true;
}

function matchesSelector(el, selector) {
  for (const branch of selector.split(',')) {
    const parts = branch.trim().split(/\s+/).filter(Boolean);
    if (!parts.length) continue;
    if (!matchesSimple(el, parts[parts.length - 1])) continue;
    let cur = el.parentNode;
    let i = parts.length - 2;
    while (i >= 0 && cur) {
      if (matchesSimple(cur, parts[i])) i--;
      cur = cur.parentNode;
    }
    if (i < 0) return true;
  }
  return false;
}

function unescapeHtml(str) {
  return String(str || '').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&');
}
function escapeHtml(str) {
  return String(str || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}
const VOID_TAGS = new Set(['img', 'br', 'hr', 'input', 'meta', 'link']);

function makeText(text) {
  return {
    tagName: '#TEXT', nodeType: 3, parentNode: null, _text: text,
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v || ''); },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
  };
}

function makeEl(tag, {id = '', onSetSrc = null} = {}) {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  let _src = '';
  const el = {
    tagName: tag.toUpperCase(),
    nodeType: 1,
    id,
    parentNode: null,
    children: [],
    dataset: {},
    style: {},
    value: '',
    title: '',
    href: '',
    alt: '',
    target: '',
    rel: '',
    type: '',
    loading: '',
    decoding: '',
    complete: false,
    naturalWidth: 0,
    hidden: false,
    disabled: false,
    checked: false,
    tabIndex: 0,
    listeners,
    get src() { return _src; },
    set src(v) {
      _src = String(v);
      el.currentSrc = _src;
      attrs.set('src', _src);
      onSetSrc?.(el, _src);
    },
    currentSrc: '',
    get childNodes() { return this.children; },
    get className() { return [...classes].join(' '); },
    set className(v) {
      classes.clear();
      for (const c of String(v || '').split(/\s+/).filter(Boolean)) classes.add(c);
      if (classes.size) attrs.set('class', [...classes].join(' '));
      else attrs.delete('class');
    },
    classList: {
      add(...cs) { for (const c of cs) classes.add(c); attrs.set('class', [...classes].join(' ')); },
      remove(...cs) { for (const c of cs) classes.delete(c); attrs.set('class', [...classes].join(' ')); },
      toggle(c, on) {
        const next = on === undefined ? !classes.has(c) : !!on;
        if (next) classes.add(c); else classes.delete(c);
        attrs.set('class', [...classes].join(' '));
        return next;
      },
      contains(c) { return classes.has(c); },
    },
    get textContent() {
      if (this.tagName === '#TEXT') return this._text || '';
      return this.children.map(c => c.textContent).join('');
    },
    set textContent(val) {
      for (const old of this.children) old.parentNode = null;
      this.children = [];
      if (val !== '' && val !== null && val !== undefined) {
        const t = makeText(String(val));
        t.parentNode = this;
        this.children.push(t);
      }
    },
    get innerHTML() { return this.children.map(c => serializeNode(c)).join(''); },
    set innerHTML(markup) {
      for (const old of this.children) old.parentNode = null;
      this.children = [];
      for (const child of parseHtmlFragment(String(markup || ''), onSetSrc)) this.append(child);
    },
    get protocol() {
      const m = /^([a-z][a-z0-9+.-]*:)/i.exec(this.getAttribute('href') || '');
      return m ? m[1].toLowerCase() : '';
    },
    hasAttribute(name) { return attrs.has(name); },
    setAttribute(name, value) {
      const str = String(value);
      attrs.set(name, str);
      if (name === 'id') this.id = str;
      if (name === 'class') this.className = str;
      if (name === 'href') this.href = str;
      if (name === 'src') { this.src = str; }
      if (name === 'alt') this.alt = str;
      if (name === 'title') this.title = str;
      if (name.startsWith('data-')) {
        const camel = name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        this.dataset[camel] = str;
      }
    },
    getAttribute(name) {
      if (attrs.has(name)) return attrs.get(name);
      if (name === 'href' && this.href) return this.href;
      if (name === 'src' && _src) return _src;
      if (name === 'alt' && this.alt) return this.alt;
      return null;
    },
    removeAttribute(name) {
      attrs.delete(name);
      if (name === 'src') { _src = ''; this.currentSrc = ''; }
      if (name === 'href') this.href = '';
      if (name === 'loading') this.loading = '';
    },
    append(...nodes) {
      for (const n of nodes) {
        if (n === null || n === undefined) continue;
        const item = typeof n === 'string' ? makeText(n) : n;
        if (item.parentNode) item.remove();
        item.parentNode = this;
        this.children.push(item);
      }
    },
    prepend(...nodes) {
      for (const n of [...nodes].reverse()) {
        if (n === null || n === undefined) continue;
        const item = typeof n === 'string' ? makeText(n) : n;
        if (item.parentNode) item.remove();
        item.parentNode = this;
        this.children.unshift(item);
      }
    },
    insertBefore(node, ref) {
      const item = typeof node === 'string' ? makeText(node) : node;
      if (item.parentNode) item.remove();
      item.parentNode = this;
      if (!ref) { this.children.push(item); return item; }
      const idx = this.children.indexOf(ref);
      if (idx < 0) this.children.push(item);
      else this.children.splice(idx, 0, item);
      return item;
    },
    replaceChildren(...nodes) {
      for (const old of this.children) old.parentNode = null;
      this.children = [];
      this.append(...nodes);
    },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = listeners.get(type);
      if (!arr) return;
      const i = arr.indexOf(fn);
      if (i >= 0) arr.splice(i, 1);
    },
    dispatch(type, event = {}) {
      const ev = {
        target: this, currentTarget: this,
        defaultPrevented: false, propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...event,
      };
      for (const fn of [...(listeners.get(type) || [])]) fn(ev);
      return ev;
    },
    click() { this.dispatch('click'); },
    focus() {},
    scrollIntoView() {},
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const found = [];
      const walk = node => {
        for (const child of node.children || []) {
          if (child.tagName === '#TEXT') continue;
          if (matchesSelector(child, sel)) found.push(child);
          walk(child);
        }
      };
      walk(this);
      return found;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (matchesSelector(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    _attrs: attrs,
  };
  return el;
}

function serializeNode(node) {
  if (node.tagName === '#TEXT') return escapeHtml(node._text);
  const tag = node.tagName.toLowerCase();
  const attrStr = [...node._attrs.entries()].map(([k, v]) => ` ${k}="${String(v).replace(/"/g, '&quot;')}"`).join('');
  if (VOID_TAGS.has(tag)) return `<${tag}${attrStr}>`;
  return `<${tag}${attrStr}>${node.children.map(serializeNode).join('')}</${tag}>`;
}

function parseHtmlFragment(markup, onSetSrc) {
  const root = makeEl('root');
  const stack = [root];
  const tokenRe = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9-]+)\s*>|<([a-zA-Z0-9-]+)((?:\s+[^<>]*?)?)\s*(\/?)>|([^<]+)/g;
  let m;
  while ((m = tokenRe.exec(markup))) {
    const parent = stack[stack.length - 1];
    if (m[5] !== undefined) parent.append(makeText(unescapeHtml(m[5])));
    else if (m[1]) {
      const closeTag = m[1].toUpperCase();
      for (let i = stack.length - 1; i > 0; i--) {
        if (stack[i].tagName === closeTag) { stack.length = i; break; }
      }
    } else if (m[2]) {
      const tag = m[2].toLowerCase();
      const el = makeEl(tag, {onSetSrc});
      const attrRe = /([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
      let am;
      while ((am = attrRe.exec(m[3] || ''))) el.setAttribute(am[1], unescapeHtml(am[2] ?? am[3] ?? am[4] ?? ''));
      parent.append(el);
      if (!VOID_TAGS.has(tag) && !m[4]) stack.push(el);
    }
  }
  return [...root.children];
}

function createFakeDOMPurify(onSetSrc) {
  const hooks = new Map();
  return {
    addHook(name, fn) { if (!hooks.has(name)) hooks.set(name, []); hooks.get(name).push(fn); },
    removeHook(name) { hooks.delete(name); },
    sanitize(markup) {
      const root = makeEl('root', {onSetSrc});
      root.innerHTML = markup;
      const beforeHooks = hooks.get('beforeSanitizeAttributes') || [];
      const afterHooks = hooks.get('afterSanitizeAttributes') || [];
      const walk = node => {
        for (const child of [...(node.children || [])]) {
          if (child.tagName === '#TEXT') continue;
          for (const fn of beforeHooks) fn(child);
          for (const fn of afterHooks) fn(child);
          walk(child);
        }
      };
      walk(root);
      return root.innerHTML;
    },
  };
}

function makeFakeStorage() {
  const map = new Map();
  return {
    map,
    getItem: k => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: k => map.delete(k),
  };
}

function makeFakeUrlApi() {
  let seq = 0;
  const live = new Map();
  const revoked = [];
  return {
    live, revoked,
    api: {
      createObjectURL(blob) { const u = `blob:ui-test/${++seq}`; live.set(u, blob); return u; },
      revokeObjectURL(u) { revoked.push(u); live.delete(u); },
    },
  };
}

function makePhotoFile(bytes, name, type = 'image/png') {
  const blob = new Blob([bytes], {type});
  blob.name = name;
  return blob;
}

function createComposerHarness({idb, storage, urlEnv, tasks}) {
  const els = new Map();
  const getEl = id => {
    if (!els.has(id)) {
      const tag = id === 'prompt' ? 'textarea' : id === 'form' ? 'form' : 'div';
      const el = makeEl(tag, {id});
      if (['pending-photos', 'settings-panel', 'approval', 'confirmation-review', 'quote-preview', 'reopen-question-btn'].includes(id)) el.hidden = true;
      els.set(id, el);
    }
    return els.get(id);
  };
  for (const id of [
    'shell', 'list', 'messages', 'conversation', 'prompt', 'form', 'send',
    'photo-picker', 'photo-input', 'pending-photos', 'photo-error',
    'settings-panel', 'settings-toggle', 'settings-summary', 'model-select', 'effort-select',
    'followup-state', 'relay-state', 'open-app', 'copy-screen', 'detail-id', 'detail-head',
    'detail-title', 'detail-status', 'detail-usage', 'composer-area',
    'confirmation-review', 'confirmation-review-text', 'approval', 'approval-detail',
    'approve', 'decline', 'approval-error', 'question-title', 'confirm-before',
    'quote-preview', 'quote-preview-text', 'final-only', 'final-only-btn', 'reopen-question-btn',
  ]) getEl(id);

  const sentFollowups = [];
  const bodyEl = makeEl('body');
  const scope = {
    Date, Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error, Intl, RegExp,
    Uint8Array, ArrayBuffer, Blob,
    File: typeof File === 'function' ? File : undefined,
    Option: function(t, v) { this.text = t; this.value = v; },
    AbortController, setTimeout, clearTimeout,
    requestAnimationFrame: () => 0, cancelAnimationFrame: () => {},
    URLSearchParams, encodeURIComponent,
    URL: urlEnv.api,
    indexedDB: idb,
    localStorage: storage,
    window: {localStorage: storage},
    location: {pathname: '/', search: '', hostname: '127.0.0.1'},
    history: {state: null, length: 1, replaceState() {}, pushState() {}},
    crypto: {randomUUID: () => '99999999-9999-4999-8999-999999999999'},
    boardBase: '',
    boardPath: p => p,
    $: getEl,
    messages: getEl('messages'),
    conversation: getEl('conversation'),
    list: getEl('list'),
    draft: null,
    document: {
      body: bodyEl,
      createElement: tag => makeEl(tag),
      createTextNode: t => makeText(t),
      querySelectorAll: () => [],
    },
    isListVisible: () => true,
    saveListScroll() {},
    listScrollFrame: 0,
    savedListScrollTop: 0,
    restoringListScroll: false,
    schedulePromptResize() {},
    renderQuestions() {},
    renderList() {},
    renderConversation() {},
    showCachedConversation: () => Promise.resolve(),
    refreshMessages() {},
    refreshFollowup() {},
    refreshQuestions() {},
    refreshConfirmation() {},
    syncSettingChips() {},
    renderAntigravityTransportControl() {},
    antigravityUsesCli: () => false,
    antigravitySidecarConnected: () => true,
    antigravitySidecarTitle: () => 'Bridge',
    hostIcon: () => makeEl('span'),
    empty: text => Object.assign(makeEl('div'), {textContent: text}),
    createConversationScroller: () => ({reset() {}, beforeRender() {}, afterRender() {}, latest() {}}),
    idbConversationStore: () => null,
    createMessageCache: () => ({peek: () => null, load: async () => null, save() {}}),
    newRequestId: () => 'req-' + (sentFollowups.length + 1),
    sendFollowup: item => { sentFollowups.push(item); },
    showTask() {
      if (scope.draft && !scope.selected) scope.renderDraft();
      else {
        const t = scope.__test.tasks.find(x => x.session_id === scope.__test.selected);
        if (t) scope.renderComposer(t);
      }
    },
    Tatai: {net: {transport: {name: 'direct'}, image: (u, cb) => { cb(u); return Promise.resolve(u); }}},
  };

  const {renderConversation, showCachedConversation} = scope;
  vm.createContext(scope);
  vm.runInContext(
    legacy(
      'i18n.js', 'api.js', 'state.js', 'prompt-drafts.js', 'hosts.js', 'settings.js',
      'approval.js', 'composer.js', 'outbox.js', 'photos.js', 'composer-bindings.js',
      'draft.js', 'draft-composer.js', 'conversation.js', 'navigation.js',
    ) + '\nglobalThis.__test = { get tasks(){return tasks}, set tasks(v){tasks=v}, get selected(){return selected}, get pendingPhotos(){return pendingPhotos}, get draft(){return draft}, get photoDrafts(){return typeof photoDrafts!=="undefined"?photoDrafts:null}, get optimisticBySession(){return optimisticBySession} };',
    scope,
  );
  Object.assign(scope, {renderConversation, showCachedConversation});
  scope.__test.tasks = tasks;
  return {scope, getEl, sentFollowups};
}

// ---------- Issue 2: Unsent Composer Photo Drafts Tests ----------

test('Issue 2: switching Session A -> Session B -> Session A preserves BOTH text and unsent photos with live blob URLs', () => {
  const idb = new FakeIndexedDB();
  const storage = makeFakeStorage();
  const urlEnv = makeFakeUrlApi();
  const h = createComposerHarness({
    idb, storage, urlEnv,
    tasks: [
      {session_id: SID_A, provider: 'codex', status: 'completed'},
      {session_id: SID_B, provider: 'claude', status: 'completed'},
    ],
  });

  h.scope.select(SID_A);
  h.getEl('prompt').value = '请看 A 的截图';
  h.scope.addPhotos([makePhotoFile(PNG_A, 'a.png')]);
  assert.equal(h.scope.__test.pendingPhotos.length, 1);
  const urlA = h.scope.__test.pendingPhotos[0].url;
  assert.equal(h.getEl('pending-photos').hidden, false);
  assert.equal(h.getEl('pending-photos').children.length, 1);

  // Switch to Session B -> empty composer; attach a different photo on B
  h.scope.select(SID_B);
  assert.equal(h.getEl('prompt').value, '');
  assert.equal(h.scope.__test.pendingPhotos.length, 0);
  assert.equal(h.getEl('pending-photos').hidden, true);
  assert.equal(urlEnv.revoked.length, 0, 'switching away must NOT revoke Session A blob URL');

  h.getEl('prompt').value = 'B 的追问';
  h.scope.addPhotos([makePhotoFile(PNG_B, 'b.png')]);
  assert.equal(h.scope.__test.pendingPhotos.length, 1);
  const urlB = h.scope.__test.pendingPhotos[0].url;

  // Switch back to Session A -> restores text AND exact pending photo with live unrevoked blob URL
  h.scope.select(SID_A);
  assert.equal(h.getEl('prompt').value, '请看 A 的截图');
  assert.equal(h.scope.__test.pendingPhotos.length, 1);
  assert.equal(h.scope.__test.pendingPhotos[0].url, urlA);
  assert.equal(h.scope.__test.pendingPhotos[0].file.name, 'a.png');
  assert.equal(urlEnv.live.has(urlA), true, 'Session A blob URL stays live');
  assert.equal(h.getEl('pending-photos').hidden, false);
  assert.equal(h.getEl('pending-photos').children.length, 1);

  // Switch back to Session B -> B's photo is still intact
  h.scope.select(SID_B);
  assert.equal(h.getEl('prompt').value, 'B 的追问');
  assert.equal(h.scope.__test.pendingPhotos.length, 1);
  assert.equal(h.scope.__test.pendingPhotos[0].url, urlB);
});

test('Issue 2: unsent photos survive page reload via IndexedDB and immediately enable #send on running session', async () => {
  const idb = new FakeIndexedDB();
  const storage = makeFakeStorage();
  const tasks = [{session_id: SID_A, provider: 'codex', status: 'running'}];

  // Page 1: attach photo to Session A (without typing text)
  const h1 = createComposerHarness({idb, storage, urlEnv: makeFakeUrlApi(), tasks});
  h1.scope.select(SID_A);
  assert.equal(h1.getEl('send').dataset.mode, 'interrupt', 'running session with empty composer shows 停止');
  h1.scope.addPhotos([makePhotoFile(PNG_A, 'reload-shot.png')]);
  assert.equal(h1.getEl('send').dataset.mode, 'send', 'adding a photo flips running composer button to 发送');
  assert.equal(h1.getEl('send').disabled, false);
  await new Promise(r => setTimeout(r, 30));
  assert.equal(idb.raw().has(SID_A), true, 'photo draft persisted to IndexedDB');

  // Page 2 (fresh reload over same IDB + storage): select Session A -> photo restores & flips #send to 发送
  const urlEnv2 = makeFakeUrlApi();
  const h2 = createComposerHarness({idb, storage, urlEnv: urlEnv2, tasks});
  h2.scope.select(SID_A);
  await new Promise(r => setTimeout(r, 40));
  assert.equal(h2.scope.__test.pendingPhotos.length, 1, 'restored photo from IndexedDB after reload');
  assert.equal(h2.scope.__test.pendingPhotos[0].file.name, 'reload-shot.png');
  assert.equal(h2.getEl('pending-photos').hidden, false);
  assert.equal(h2.getEl('pending-photos').children.length, 1);
  assert.equal(h2.getEl('send').dataset.mode, 'send', 'restored photo flips #send to 发送');
  assert.equal(h2.getEl('send').disabled, false);
});

test('Issue 2: clicking × removes 1 photo from memory & IDB; submitting clears Session A without revoking optimistic URL or touching Session B', async () => {
  const idb = new FakeIndexedDB();
  const storage = makeFakeStorage();
  const urlEnv = makeFakeUrlApi();
  const tasks = [
    {session_id: SID_A, provider: 'codex', status: 'completed'},
    {session_id: SID_B, provider: 'codex', status: 'completed'},
  ];
  const h = createComposerHarness({idb, storage, urlEnv, tasks});

  // Session B has 1 unsent photo
  h.scope.select(SID_B);
  h.scope.addPhotos([makePhotoFile(PNG_B, 'keep-b.png')]);
  const urlB = h.scope.__test.pendingPhotos[0].url;

  // Session A has 2 unsent photos
  h.scope.select(SID_A);
  h.scope.addPhotos([makePhotoFile(PNG_A, 'remove-me.png'), makePhotoFile(PNG_C, 'send-me.png')]);
  await new Promise(r => setTimeout(r, 30));
  const [removedPhoto, keptPhoto] = [...h.scope.__test.pendingPhotos];
  assert.equal(idb.raw().get(SID_A).items.length, 2);

  // Click × on first tile -> removes ONLY remove-me.png from memory & IDB and revokes its URL
  const firstTileRemoveBtn = h.getEl('pending-photos').children[0].querySelector('button');
  firstTileRemoveBtn.click();
  await new Promise(r => setTimeout(r, 30));
  assert.equal(h.scope.__test.pendingPhotos.length, 1);
  assert.equal(h.scope.__test.pendingPhotos[0].file.name, 'send-me.png');
  assert.equal(urlEnv.revoked.includes(removedPhoto.url), true, 'removed photo URL revoked');
  assert.equal(urlEnv.live.has(keptPhoto.url), true, 'remaining photo URL stays live');
  assert.equal(idb.raw().get(SID_A).items.length, 1);
  assert.equal(idb.raw().get(SID_A).items[0].name, 'send-me.png');

  // Submit form on Session A -> optimistic item receives keptPhoto with LIVE unrevoked URL; draft cleared from memory & IDB; Session B untouched!
  h.getEl('form').dispatch('submit');
  await new Promise(r => setTimeout(r, 30));
  assert.equal(h.sentFollowups.length, 1);
  assert.equal(h.sentFollowups[0].photos.length, 1);
  assert.equal(h.sentFollowups[0].photos[0].url, keptPhoto.url);
  assert.equal(urlEnv.live.has(keptPhoto.url), true, 'submitting must NOT revoke optimistic message photo URL');
  assert.equal(h.scope.__test.pendingPhotos.length, 0);
  assert.equal(idb.raw().has(SID_A), false, 'Session A photo draft cleared from IDB after submit');

  // Session B still has its photo in memory & IDB
  assert.equal(idb.raw().has(SID_B), true);
  h.scope.select(SID_B);
  assert.equal(h.scope.__test.pendingPhotos.length, 1);
  assert.equal(h.scope.__test.pendingPhotos[0].url, urlB);
});

test('Issue 2: switching between Session A and + 新建 draft isolates each unsent photo set', () => {
  const idb = new FakeIndexedDB();
  const storage = makeFakeStorage();
  const urlEnv = makeFakeUrlApi();
  const tasks = [{session_id: SID_A, provider: 'codex', status: 'completed'}];
  const h = createComposerHarness({idb, storage, urlEnv, tasks});

  h.scope.select(SID_A);
  h.scope.addPhotos([makePhotoFile(PNG_A, 'sess-a.png')]);
  const urlA = h.scope.__test.pendingPhotos[0].url;

  // Open + 新建 draft for /work/demo -> empty initially, attach draft photo
  h.scope.startDraft({host: 'codex', root: '/work/demo', name: 'demo'});
  assert.equal(h.scope.__test.pendingPhotos.length, 0);
  h.scope.addPhotos([makePhotoFile(PNG_B, 'draft-demo.png')]);
  const urlDraft = h.scope.__test.pendingPhotos[0].url;

  // Switch back to Session A -> restores Session A photo
  h.scope.select(SID_A);
  assert.equal(h.scope.__test.pendingPhotos.length, 1);
  assert.equal(h.scope.__test.pendingPhotos[0].url, urlA);

  // Open + 新建 draft for /work/demo again -> restores draft photo
  h.scope.startDraft({host: 'codex', root: '/work/demo', name: 'demo'});
  assert.equal(h.scope.__test.pendingPhotos.length, 1);
  assert.equal(h.scope.__test.pendingPhotos[0].url, urlDraft);

  // Back to list select(null) clears visible pendingPhotos without revoking draft photo
  h.scope.select(null);
  assert.equal(h.scope.__test.pendingPhotos.length, 0);
  assert.equal(h.getEl('pending-photos').hidden, true);
  assert.equal(urlEnv.live.has(urlDraft), true);
});

// ---------- Issue 1: Unified Image Loading State & Spinner Tests ----------

function createImageLoadingHarness({imageHandler, onSetSrc = null} = {}) {
  const els = new Map();
  const getEl = id => {
    if (!els.has(id)) els.set(id, makeEl('div', {id, onSetSrc}));
    return els.get(id);
  };
  for (const id of [
    'file-preview-modal', 'file-preview-title', 'file-preview-path', 'file-preview-body',
    'file-preview-back', 'file-preview-close', 'file-preview-copy-content', 'file-preview-download',
    'lightbox', 'lightbox-image',
  ]) getEl(id);

  const scope = {
    Date, Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error, Intl, RegExp,
    AbortController, setTimeout, clearTimeout, encodeURIComponent,
    URL: {revokeObjectURL() {}, createObjectURL: () => 'blob:x'},
    marked,
    DOMPurify: createFakeDOMPurify(onSetSrc),
    boardBase: '',
    boardPath: p => p,
    selected: SID_A,
    draft: null,
    tasks: [{session_id: SID_A, provider: 'codex', status: 'completed'}],
    hostFilter: 'all',
    listSignature: '',
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    selectedProvider: () => 'codex',
    providerName: () => 'Codex',
    assistantLabel(label) { label.textContent = 'Codex'; },
    openLightbox() {},
    $: getEl,
    document: {
      createElement: tag => makeEl(tag, {onSetSrc}),
      createTextNode: t => makeText(t),
    },
    Tatai: {
      net: {
        transport: {name: 'direct'},
        image: imageHandler,
      },
    },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('i18n.js', 'api.js', 'messages.js', 'outbox.js', 'markdown.js', 'file-preview.js'), scope);
  return {scope, getEl};
}

test('Issue 1: directory .preview-thumb, single .preview-image-wrap, .attachment, .inline-code-image-card, and markdown <img> show .is-img-loading while async pending, clear on load, and handle errors without extra child DOM nodes', async () => {
  const resolvers = new Map();
  const h = createImageLoadingHarness({
    imageHandler(url, apply) {
      return new Promise(resolve => {
        resolvers.set(url, resolvedUrl => {
          if (resolvedUrl) apply(resolvedUrl);
          resolve(resolvedUrl);
        });
      });
    },
  });

  // 1) Directory gallery .preview-thumb (matches user screenshot)
  const rawThumb1 = `/api/sessions/${SID_A}/file-raw?path=h01.png`;
  const rawThumb2 = `/api/sessions/${SID_A}/file-raw?path=h02-broken.png`;
  h.scope.renderFilePreview({
    kind: 'directory',
    name: 'shots',
    path: '/work/shots',
    entries: [
      {name: 'h01.png', path: '/work/shots/h01.png', is_dir: false, is_image: true, size: 1600000, raw_url: rawThumb1},
      {name: 'h02-broken.png', path: '/work/shots/h02-broken.png', is_dir: false, is_image: true, size: 1600000, raw_url: rawThumb2},
    ],
    total: 2,
    truncated: false,
  }, SID_A);

  const thumbs = h.getEl('file-preview-body').querySelectorAll('.preview-thumb');
  assert.equal(thumbs.length, 2);
  assert.equal(thumbs[0].children.length, 2, 'zero extra child DOM nodes inside .preview-thumb');
  assert.equal(thumbs[0].children[0].tagName, 'IMG');
  assert.equal(thumbs[0].children[0].alt, 'h01.png');
  assert.equal(thumbs[0].classList.contains('is-img-loading'), true, 'pending thumb must have .is-img-loading');
  assert.equal(thumbs[0].children[0].dataset.imgPending, '1');

  // Resolve blob URL -> still loading until browser finishes decoding (load event)
  resolvers.get(rawThumb1)('blob:loaded/h01');
  await new Promise(r => setTimeout(r, 0));
  assert.equal(thumbs[0].children[0].src, 'blob:loaded/h01');
  assert.equal(thumbs[0].classList.contains('is-img-loading'), true);

  // Fire load with naturalWidth > 0 -> clears .is-img-loading and data-img-pending
  thumbs[0].children[0].complete = true;
  thumbs[0].children[0].naturalWidth = 800;
  thumbs[0].children[0].dispatch('load');
  assert.equal(thumbs[0].classList.contains('is-img-loading'), false);
  assert.equal(thumbs[0].classList.contains('is-img-error'), false);
  assert.equal(thumbs[0].children[0].dataset.imgPending, undefined);

  // Second thumb fails -> clears .is-img-loading and sets .is-img-error
  resolvers.get(rawThumb2)('blob:broken/h02');
  await new Promise(r => setTimeout(r, 0));
  thumbs[1].children[0].dispatch('error');
  assert.equal(thumbs[1].classList.contains('is-img-loading'), false);
  assert.equal(thumbs[1].classList.contains('is-img-error'), true);
  assert.equal(thumbs[1].children[0].dataset.imgPending, undefined);

  // 2) Single image .preview-image-wrap
  const rawSingle = `/api/sessions/${SID_A}/file-raw?path=detail.png`;
  h.scope.renderFilePreview({
    kind: 'image', name: 'detail.png', path: '/work/detail.png', size: 1200000, raw_url: rawSingle,
  }, SID_A);
  const wrap = h.getEl('file-preview-body').querySelector('.preview-image-wrap');
  assert.equal(wrap.classList.contains('is-img-loading'), true);
  resolvers.get(rawSingle)('blob:loaded/detail');
  await new Promise(r => setTimeout(r, 0));
  wrap.children[0].complete = true;
  wrap.children[0].naturalWidth = 1024;
  wrap.children[0].dispatch('load');
  assert.equal(wrap.classList.contains('is-img-loading'), false);

  // 3) Message .attachment & Outbox .attachment (strict 2-child contract [img, span])
  const rawAtt = `/api/sessions/${SID_A}/uploads/att1.png`;
  const msgSection = h.scope.messageNode({
    role: 'user', text: '看图', timestamp: '2026-11-25T08:00:00Z',
    images: [{url: rawAtt, alt: 'att1.png'}],
  });
  const attLink = msgSection.querySelector('.attachment');
  assert.equal(attLink.children.length, 2, 'zero extra child nodes inside message .attachment');
  assert.equal(attLink.children[0].tagName, 'IMG');
  assert.equal(attLink.classList.contains('is-img-loading'), true);
  resolvers.get(rawAtt)('blob:loaded/att1');
  await new Promise(r => setTimeout(r, 0));
  attLink.children[0].complete = true;
  attLink.children[0].naturalWidth = 640;
  attLink.children[0].dispatch('load');
  assert.equal(attLink.classList.contains('is-img-loading'), false);

  const rawOut = `/api/sessions/${SID_A}/uploads/out1.png`;
  const outSection = h.scope.optimisticNode({
    requestId: 'req-out', text: 'outbox 图', state: 'delivered',
    images: [{url: rawOut, alt: 'out1.png'}],
  });
  const outLink = outSection.querySelector('.attachment');
  assert.equal(outLink.children.length, 2, 'zero extra child nodes inside outbox .attachment');
  assert.equal(outLink.children[0].tagName, 'IMG');
  assert.equal(outLink.classList.contains('is-img-loading'), true);
  resolvers.get(rawOut)('blob:loaded/out1');
  await new Promise(r => setTimeout(r, 0));
  outLink.children[0].complete = true;
  outLink.children[0].naturalWidth = 640;
  outLink.children[0].dispatch('load');
  assert.equal(outLink.classList.contains('is-img-loading'), false);

  // 4) Inline code image card .inline-code-image-card + regular Markdown <img>
  const mdBox = makeEl('div');
  h.scope.renderMarkdown(mdBox, '目录 `shots/` 的 `hero.png`\n\n![说明](/api/sessions/' + SID_A + '/images/0/0)', [], {sessionId: SID_A});
  const codeCard = mdBox.querySelector('.inline-code-image-card');
  assert.ok(codeCard);
  assert.equal(codeCard.children.length, 2, 'zero extra child nodes inside .inline-code-image-card');
  assert.equal(codeCard.classList.contains('is-img-loading'), true);
  const heroUrl = `/api/sessions/${SID_A}/file-raw?path=${encodeURIComponent('shots/hero.png')}`;
  resolvers.get(heroUrl)('blob:loaded/hero');
  await new Promise(r => setTimeout(r, 0));
  codeCard.children[0].complete = true;
  codeCard.children[0].naturalWidth = 500;
  codeCard.children[0].dispatch('load');
  assert.equal(codeCard.classList.contains('is-img-loading'), false);

  const mdSlot = mdBox.querySelector('.md-img-slot');
  assert.ok(mdSlot, 'async regular markdown <img> wrapped in .md-img-slot');
  assert.equal(mdSlot.classList.contains('is-img-loading'), true);
  const mdImgUrl = `/api/sessions/${SID_A}/images/0/0`;
  resolvers.get(mdImgUrl)('blob:loaded/md0');
  await new Promise(r => setTimeout(r, 0));
  const mdImg = mdSlot.querySelector('img');
  mdImg.complete = true;
  mdImg.naturalWidth = 400;
  mdImg.dispatch('load');
  assert.equal(mdSlot.classList.contains('is-img-loading'), false);
});

test('Issue 1: already-decoded synchronous cached blob: hit skips .is-img-loading with zero spinner flash', () => {
  const loadingAdds = [];
  const h = createImageLoadingHarness({
    onSetSrc(el, src) {
      if (/^blob:cached\//.test(src)) {
        el.complete = true;
        el.naturalWidth = 900;
      }
    },
    imageHandler(_url, apply) {
      const u = 'blob:cached/instant-1';
      apply(u);
      return Promise.resolve(u);
    },
  });
  const origCreate = h.scope.document.createElement;
  h.scope.document.createElement = tag => {
    const el = origCreate(tag);
    const origAdd = el.classList.add;
    el.classList.add = (...cs) => {
      if (cs.includes('is-img-loading')) loadingAdds.push(tag);
      return origAdd(...cs);
    };
    return el;
  };

  h.scope.renderFilePreview({
    kind: 'directory',
    name: 'shots',
    path: '/work/shots',
    entries: [{name: 'cached.png', path: '/work/shots/cached.png', is_dir: false, is_image: true, size: 1000, raw_url: `/api/sessions/${SID_A}/file-raw?path=cached.png`}],
    total: 1,
    truncated: false,
  }, SID_A);

  const thumb = h.getEl('file-preview-body').querySelector('.preview-thumb');
  assert.equal(thumb.classList.contains('is-img-loading'), false, 'decoded RAM blob hit must NOT enter .is-img-loading');
  assert.equal(loadingAdds.length, 0, 'is-img-loading must never even be added briefly for instant cached blob');
  assert.equal(thumb.children[0].dataset.imgPending, undefined);
});

test('Issue 1: null image promise, zero-width broken blob load, inPreview markdown image, and inline-code-image-card fallback clear .is-img-loading cleanly', async () => {
  const resolvers = new Map();
  const h = createImageLoadingHarness({
    imageHandler(url, apply) {
      return new Promise(resolve => {
        resolvers.set(url, resolvedUrl => {
          if (resolvedUrl) apply(resolvedUrl);
          resolve(resolvedUrl);
        });
      });
    },
  });

  // 1) Null promise resolution (failed transport fetch) and zero-width blob load (ImageCache.broken)
  const nullUrl = `/api/sessions/${SID_A}/file-raw?path=null-fail.png`;
  const zeroBlobUrl = `/api/sessions/${SID_A}/file-raw?path=zero-blob.png`;
  h.scope.renderFilePreview({
    kind: 'directory',
    name: 'shots',
    path: '/work/shots',
    entries: [
      {name: 'null-fail.png', path: '/work/shots/null-fail.png', is_dir: false, is_image: true, size: 100, raw_url: nullUrl},
      {name: 'zero-blob.png', path: '/work/shots/zero-blob.png', is_dir: false, is_image: true, size: 100, raw_url: zeroBlobUrl},
    ],
    total: 2,
    truncated: false,
  }, SID_A);
  const thumbs = h.getEl('file-preview-body').querySelectorAll('.preview-thumb');
  assert.equal(thumbs[0].classList.contains('is-img-loading'), true);
  assert.equal(thumbs[1].classList.contains('is-img-loading'), true);

  resolvers.get(nullUrl)(null);
  await new Promise(r => setTimeout(r, 0));
  assert.equal(thumbs[0].classList.contains('is-img-loading'), false);
  assert.equal(thumbs[0].classList.contains('is-img-error'), true);

  resolvers.get(zeroBlobUrl)('blob:empty-broken');
  await new Promise(r => setTimeout(r, 0));
  thumbs[1].children[0].complete = true;
  thumbs[1].children[0].naturalWidth = 0;
  thumbs[1].children[0].dispatch('load');
  assert.equal(thumbs[1].classList.contains('is-img-loading'), false);
  assert.equal(thumbs[1].classList.contains('is-img-error'), true);

  // 2) inline-code-image-card: primary fails -> retries bare (still .is-img-loading) -> bare fails -> .is-fallback without .is-img-loading
  const mdBox = makeEl('div');
  h.scope.renderMarkdown(mdBox, '目录 `shots/` 里的 `ghost.png`', [], {sessionId: SID_A});
  const card = mdBox.querySelector('.inline-code-image-card');
  const img = card.querySelector('img');
  assert.equal(card.classList.contains('is-img-loading'), true);
  const hintedUrl = `/api/sessions/${SID_A}/file-raw?path=${encodeURIComponent('shots/ghost.png')}`;
  const bareUrl = `/api/sessions/${SID_A}/file-raw?path=${encodeURIComponent('ghost.png')}`;
  resolvers.get(hintedUrl)('blob:404-hinted');
  await new Promise(r => setTimeout(r, 0));
  img.dispatch('error');
  assert.equal(card.classList.contains('is-fallback'), false, 'first failure retries bare ref');
  assert.equal(card.classList.contains('is-img-loading'), true, 'remains in loading state while retrying bare ref');
  resolvers.get(bareUrl)(null);
  await new Promise(r => setTimeout(r, 0));
  assert.equal(card.classList.contains('is-img-loading'), false, 'fallback clears .is-img-loading');
  assert.equal(card.classList.contains('is-fallback'), true);
  assert.equal(card.querySelector('img'), null);

  // 3) Markdown inPreview <img> wraps in .md-img-slot.is-img-loading and clears on load
  const previewBox = makeEl('div');
  h.scope.renderMarkdown(previewBox, '![预览图](shots/p1.png)', [], {inPreview: true, previewBase: '/work', sessionId: SID_A});
  const slot = previewBox.querySelector('.md-img-slot');
  assert.ok(slot);
  assert.equal(slot.classList.contains('is-img-loading'), true);
  const previewRaw = `/api/sessions/${SID_A}/file-raw?path=${encodeURIComponent('shots/p1.png')}&base=${encodeURIComponent('/work')}`;
  resolvers.get(previewRaw)('blob:preview/p1');
  await new Promise(r => setTimeout(r, 0));
  const pImg = slot.querySelector('img');
  pImg.complete = true;
  pImg.naturalWidth = 600;
  pImg.dispatch('load');
  assert.equal(slot.classList.contains('is-img-loading'), false);
});

test('Issue 1: CSS defines shimmer animation, spinner pseudo-elements, hidden pending img rule, and error caption', () => {
  assert.match(baseCss, /@keyframes img-shimmer/);
  assert.match(baseCss, /\.is-img-loading/);
  assert.match(baseCss, /\.is-img-loading::after/);
  assert.match(baseCss, /opacity:0!important;color:transparent!important/);
  assert.match(filePreviewCss, /\.preview-thumb\.is-img-loading/);
  assert.match(filePreviewCss, /\.preview-thumb\.is-img-error::after/);
  assert.match(filePreviewCss, /加载失败/);
  assert.match(filePreviewCss, /\.preview-image-wrap\.is-img-loading/);
  assert.match(detailCss, /\.attachment\.is-img-loading/);
  assert.match(detailCss, /\.inline-code-image-card\.is-img-loading/);
  assert.match(detailCss, /\.md-img-slot\.is-img-loading/);
});

// ---------- 8-Image Limit, Lightbox Carousel & Compact Thumbnail Grid Tests ----------

test('8-image limit: addPhotos accepts 8 photos cleanly, persists/restores all 8 across sessions & IDB, and stops at 8 on a 9th photo', async () => {
  const idb = new FakeIndexedDB();
  const storage = makeFakeStorage();
  const urlEnv = makeFakeUrlApi();
  const tasks = [
    {session_id: SID_A, provider: 'codex', status: 'completed'},
    {session_id: SID_B, provider: 'claude', status: 'completed'},
  ];
  const h = createComposerHarness({idb, storage, urlEnv, tasks});

  h.scope.select(SID_A);
  const eightFiles = Array.from({length: 8}, (_, i) => makePhotoFile(PNG_A, `shot-${i + 1}.png`));
  h.scope.addPhotos(eightFiles);
  assert.equal(h.scope.__test.pendingPhotos.length, 8, 'must accept 8 pending photos');
  assert.equal(h.getEl('photo-error').textContent, '', '8 photos must not trigger error');
  assert.equal(h.getEl('pending-photos').hidden, false);
  assert.equal(h.getEl('pending-photos').children.length, 8);
  await new Promise(r => setTimeout(r, 40));
  assert.equal(idb.raw().get(SID_A)?.items?.length, 8, 'all 8 photos persisted to IndexedDB');

  // Switch away to SID_B and back -> all 8 photos remain intact
  h.scope.select(SID_B);
  assert.equal(h.scope.__test.pendingPhotos.length, 0);
  h.scope.select(SID_A);
  assert.equal(h.scope.__test.pendingPhotos.length, 8);
  assert.equal(h.getEl('pending-photos').children.length, 8);
  assert.equal(h.scope.__test.pendingPhotos[7].file.name, 'shot-8.png');

  // Adding a 9th photo stops at 8 with the 8-photo copy
  h.scope.addPhotos([makePhotoFile(PNG_C, 'shot-9.png')]);
  assert.equal(h.scope.__test.pendingPhotos.length, 8, '9th photo must be rejected');
  assert.equal(h.getEl('photo-error').textContent, '每次最多选择 8 张图片');

  // Reload in a fresh harness over the same IDB -> restores all 8 photos
  const h2 = createComposerHarness({idb, storage, urlEnv: makeFakeUrlApi(), tasks});
  h2.scope.select(SID_A);
  await new Promise(r => setTimeout(r, 50));
  assert.equal(h2.scope.__test.pendingPhotos.length, 8, 'all 8 photos restored from IndexedDB after reload');
  assert.equal(h2.getEl('pending-photos').children.length, 8);
  assert.equal(h2.scope.__test.pendingPhotos[0].file.name, 'shot-1.png');
  assert.equal(h2.scope.__test.pendingPhotos[7].file.name, 'shot-8.png');

  // Adding 10 files at once into a fresh session caps cleanly at 8
  h2.scope.select(SID_B);
  h2.scope.addPhotos(Array.from({length: 10}, (_, i) => makePhotoFile(PNG_B, `batch-${i + 1}.png`)));
  assert.equal(h2.scope.__test.pendingPhotos.length, 8);
  assert.equal(h2.getEl('photo-error').textContent, '每次最多选择 8 张图片');

  // zh-CN i18n dictionary defines composer.maxPhotos
  assert.match(zhCnSrc, /maxPhotos:\s*'每次最多选择 8 张图片'/);
});

test('8-image message .attachments opens #lightbox with all 8 images (1 / 8 .. 8 / 8) step-able via #lightbox-next', () => {
  const els = new Map();
  const getEl = id => {
    if (!els.has(id)) {
      const tag = id === 'lightbox-image' ? 'img' : (id.startsWith('lightbox-') && id !== 'lightbox-caption' ? 'button' : 'div');
      const el = makeEl(tag, {id});
      if (['lightbox', 'lightbox-prev', 'lightbox-next', 'lightbox-caption', 'settings-panel', 'new-task-modal'].includes(id)) {
        el.hidden = true;
      }
      els.set(id, el);
    }
    return els.get(id);
  };
  for (const id of [
    'messages', 'lightbox', 'lightbox-image', 'lightbox-prev', 'lightbox-next', 'lightbox-caption',
    'lightbox-close', 'settings-panel', 'settings-backdrop', 'settings-toggle', 'new-task-modal',
  ]) getEl(id);

  const docListeners = new Map();
  const scope = {
    Date, Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error, Intl, RegExp,
    AbortController, setTimeout, clearTimeout, encodeURIComponent,
    URL: {revokeObjectURL() {}, createObjectURL: () => 'blob:x'},
    marked,
    DOMPurify: createFakeDOMPurify(null),
    boardBase: '',
    boardPath: p => p,
    selected: SID_A,
    draft: null,
    tasks: [{session_id: SID_A, provider: 'codex', status: 'completed'}],
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    selectedProvider: () => 'codex',
    providerName: () => 'Codex',
    assistantLabel(label) { label.textContent = 'Codex'; },
    location: {pathname: '/', search: ''},
    history: {state: null, length: 1, pushState() {}, back() {}},
    window: {innerWidth: 1280, innerHeight: 800, addEventListener() {}},
    $: getEl,
    document: {
      createElement: tag => makeEl(tag),
      createTextNode: t => makeText(t),
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    Tatai: {
      net: {
        transport: {name: 'direct'},
        image: (url, apply) => { apply(url); return Promise.resolve(url); },
      },
    },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('i18n.js', 'api.js', 'markdown.js', 'messages.js', 'overlays.js', 'overlay-bindings.js'), scope);

  const eightImages = Array.from({length: 8}, (_, i) => ({
    url: `/api/sessions/${SID_A}/uploads/img-${i + 1}.png`,
    alt: `图片 ${i + 1}`,
  }));
  const msgSection = scope.messageNode({
    role: 'user',
    text: '八张截图网格',
    timestamp: '2026-11-26T01:00:00Z',
    images: eightImages,
  });
  getEl('messages').append(msgSection);

  const attLinks = msgSection.querySelectorAll('.attachment');
  assert.equal(attLinks.length, 8, 'message must render all 8 .attachment tiles');
  for (const link of attLinks) {
    assert.equal(link.children.length, 2, 'strict [img, span] 2-child contract on .attachment');
  }

  // Click the 1st thumbnail image (triggers capture-phase handleAttachmentLightboxClick)
  const firstImg = attLinks[0].querySelector('img');
  const clickEv = {
    target: firstImg,
    metaKey: false, ctrlKey: false, shiftKey: false, altKey: false,
    defaultPrevented: false, propagationStopped: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() { this.propagationStopped = true; },
  };
  for (const fn of docListeners.get('click') || []) fn(clickEv);

  assert.equal(getEl('lightbox').hidden, false, 'clicking thumbnail opens #lightbox');
  assert.equal(getEl('lightbox-prev').hidden, false);
  assert.equal(getEl('lightbox-next').hidden, false);
  assert.equal(getEl('lightbox-caption').textContent, '1 / 8 · 图片 1');
  assert.equal(getEl('lightbox-image').src, `/api/sessions/${SID_A}/uploads/img-1.png`);

  // Step through 2 / 8 .. 8 / 8 via #lightbox-next
  for (let idx = 2; idx <= 8; idx++) {
    getEl('lightbox-next').click();
    assert.equal(getEl('lightbox-caption').textContent, `${idx} / 8 · 图片 ${idx}`);
    assert.equal(getEl('lightbox-image').src, `/api/sessions/${SID_A}/uploads/img-${idx}.png`);
  }
});

test('compact thumbnail grid & inline image sizing CSS rules compile into assets/dashboard.html without constraining preview modal markdown', () => {
  const dashboardHtml = fs.readFileSync(dashboardHtmlPath, 'utf8');
  assert.match(composerCss, /\.pending-photo\{[^}]*width:62px;height:62px/);
  assert.match(detailCss, /\.attachments\{[^}]*grid-template-columns:repeat\(auto-fill,minmax\(88px,98px\)\)/);
  assert.match(detailCss, /\.attachment img,#messages \.attachments \.attachment img\{[^}]*width:100%;height:88px;max-width:none;max-height:none;object-fit:cover;border:0/);
  assert.match(detailCss, /\.attachment span\{display:none\}/);
  assert.match(detailCss, /#messages \.markdown img:not\(\.inline-code-image-thumb\):not\(\.attachments img\),#messages \.process-content img:not\(\.inline-code-image-thumb\):not\(\.attachments img\)\{[^}]*max-width:min\(220px,100%\);max-height:172px/);
  assert.match(mobileCss, /\.attachments\{[^}]*grid-template-columns:repeat\(auto-fill,minmax\(72px,82px\)\)/);
  assert.match(mobileCss, /\.attachment img,#messages \.attachments \.attachment img\{[^}]*height:74px/);
  assert.match(mobileCss, /#messages \.markdown img:not\(\.inline-code-image-thumb\):not\(\.attachments img\),#messages \.process-content img:not\(\.inline-code-image-thumb\):not\(\.attachments img\)\{[^}]*max-width:min\(168px,100%\);max-height:144px/);
  assert.match(filePreviewCss, /\.preview-markdown img\{[^}]*max-width:100%;height:auto/);

  // Compiled dashboard.html must contain the compact grid and inline cap rules
  assert.match(dashboardHtml, /\.attachments\{[^}]*grid-template-columns:repeat\(auto-fill,minmax\(88px,98px\)\)/);
  assert.match(dashboardHtml, /\.attachment img,#messages \.attachments \.attachment img\{[^}]*width:100%;height:88px;max-width:none;max-height:none;object-fit:cover;border:0/);
  assert.match(dashboardHtml, /\.attachment span\{display:none\}/);
  assert.match(dashboardHtml, /#messages \.markdown img:not\(\.inline-code-image-thumb\):not\(\.attachments img\),#messages \.process-content img:not\(\.inline-code-image-thumb\):not\(\.attachments img\)\{[^}]*max-height:172px/);
});

// ---------- CSS Specificity & Cascade Verification against Compiled assets/dashboard.html ----------

function extractDashboardCss(html) {
  const blocks = [];
  for (const m of html.matchAll(/<style(?:\s[^>]*)?>([\s\S]*?)<\/style>/gi)) blocks.push(m[1]);
  return blocks.join('\n');
}

function splitCssTopLevel(str, delim) {
  const parts = [];
  let depthParen = 0, depthBracket = 0, quote = '', start = 0;
  for (let i = 0; i < str.length; i++) {
    const ch = str[i];
    if (quote) {
      if (ch === '\\') { i++; continue; }
      if (ch === quote) quote = '';
      continue;
    }
    if (ch === '"' || ch === "'") { quote = ch; continue; }
    if (ch === '(') depthParen++;
    else if (ch === ')') depthParen--;
    else if (ch === '[') depthBracket++;
    else if (ch === ']') depthBracket--;
    else if (ch === delim && depthParen === 0 && depthBracket === 0) {
      parts.push(str.slice(start, i));
      start = i + 1;
    }
  }
  parts.push(str.slice(start));
  return parts;
}

function mediaQueryMatches(prelude, viewportWidth) {
  const cond = prelude.replace(/^@media\s*/i, '').trim();
  if (/prefers-reduced-motion|hover\s*:/i.test(cond)) return false;
  const maxM = /\(\s*max-width\s*:\s*(\d+)px\s*\)/i.exec(cond);
  if (maxM) return viewportWidth <= Number(maxM[1]);
  const minM = /\(\s*min-width\s*:\s*(\d+)px\s*\)/i.exec(cond);
  if (minM) return viewportWidth >= Number(minM[1]);
  return false;
}

function parseStylesheetRules(cssText, viewportWidth) {
  const clean = cssText.replace(/\/\*[\s\S]*?\*\//g, '');
  const rules = [];
  let order = 0;
  function walk(src) {
    let i = 0;
    const len = src.length;
    while (i < len) {
      while (i < len && /\s/.test(src[i])) i++;
      if (i >= len) break;
      const start = i;
      let quote = '', depthParen = 0;
      while (i < len) {
        const ch = src[i];
        if (quote) { if (ch === '\\') i++; else if (ch === quote) quote = ''; i++; continue; }
        if (ch === '"' || ch === "'") { quote = ch; i++; continue; }
        if (ch === '(') depthParen++;
        else if (ch === ')') depthParen--;
        else if (depthParen === 0 && (ch === '{' || ch === ';')) break;
        i++;
      }
      if (i >= len) break;
      const prelude = src.slice(start, i).trim();
      if (src[i] === ';') { i++; continue; }
      i++;
      const bodyStart = i;
      let depthBrace = 1;
      quote = '';
      while (i < len && depthBrace > 0) {
        const ch = src[i];
        if (quote) { if (ch === '\\') i++; else if (ch === quote) quote = ''; i++; continue; }
        if (ch === '"' || ch === "'") { quote = ch; i++; continue; }
        if (ch === '{') depthBrace++;
        else if (ch === '}') depthBrace--;
        i++;
      }
      const body = src.slice(bodyStart, i - 1);
      if (prelude.startsWith('@')) {
        if (/^@media\b/i.test(prelude) && mediaQueryMatches(prelude, viewportWidth)) walk(body);
        continue;
      }
      const decls = [];
      for (const rawDecl of splitCssTopLevel(body, ';')) {
        const idx = rawDecl.indexOf(':');
        if (idx < 0) continue;
        const prop = rawDecl.slice(0, idx).trim().toLowerCase();
        let val = rawDecl.slice(idx + 1).trim();
        let important = false;
        if (/!important\s*$/i.test(val)) {
          important = true;
          val = val.replace(/!important\s*$/i, '').trim();
        }
        if (prop) decls.push({prop, val, important});
      }
      for (const sel of splitCssTopLevel(prelude, ',')) {
        const trimmed = sel.trim();
        if (trimmed) rules.push({selector: trimmed, decls, order: order++});
      }
    }
  }
  walk(clean);
  return rules;
}

function parseComplexCssSelector(sel) {
  const tokens = [];
  const s = sel.trim();
  const len = s.length;
  let i = 0;
  while (i < len) {
    const start = i;
    let depthParen = 0, depthBracket = 0, quote = '';
    while (i < len) {
      const ch = s[i];
      if (quote) { if (ch === '\\') i++; else if (ch === quote) quote = ''; i++; continue; }
      if (ch === '"' || ch === "'") { quote = ch; i++; continue; }
      if (ch === '(') depthParen++;
      else if (ch === ')') depthParen--;
      else if (ch === '[') depthBracket++;
      else if (ch === ']') depthBracket--;
      else if (depthParen === 0 && depthBracket === 0 && /[\s>+~]/.test(ch)) break;
      i++;
    }
    const compound = s.slice(start, i);
    let combinator = null;
    while (i < len && /\s/.test(s[i])) { combinator = ' '; i++; }
    if (i < len && /[>+~]/.test(s[i])) {
      combinator = s[i++];
      while (i < len && /\s/.test(s[i])) i++;
    }
    if (compound) tokens.push({compound, combinator});
  }
  return tokens;
}

function parseCompoundCssSelector(compound) {
  const parts = [];
  let i = 0;
  const len = compound.length;
  if (compound[i] === '*') { parts.push({type: 'universal'}); i++; }
  else {
    const tagM = /^[a-z][a-z0-9-]*/i.exec(compound);
    if (tagM) { parts.push({type: 'tag', value: tagM[0].toUpperCase()}); i += tagM[0].length; }
  }
  while (i < len) {
    const ch = compound[i];
    if (ch === '#') {
      const m = /^#([a-z0-9_-]+)/i.exec(compound.slice(i));
      if (!m) return null;
      parts.push({type: 'id', value: m[1]});
      i += m[0].length;
    } else if (ch === '.') {
      const m = /^\.([a-z0-9_-]+)/i.exec(compound.slice(i));
      if (!m) return null;
      parts.push({type: 'class', value: m[1]});
      i += m[0].length;
    } else if (ch === '[') {
      let j = i + 1, quote = '';
      while (j < len) {
        if (quote) { if (compound[j] === '\\') j++; else if (compound[j] === quote) quote = ''; j++; continue; }
        if (compound[j] === '"' || compound[j] === "'") { quote = compound[j]; j++; continue; }
        if (compound[j] === ']') break;
        j++;
      }
      const inner = compound.slice(i + 1, j).trim();
      const am = /^([a-z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?$/i.exec(inner);
      if (!am) return null;
      parts.push({type: 'attr', name: am[1], value: am[2] ?? am[3] ?? am[4]});
      i = j + 1;
    } else if (ch === ':') {
      if (compound[i + 1] === ':') { parts.push({type: 'pseudo-element'}); return parts; }
      const pm = /^:([a-z0-9_-]+)/i.exec(compound.slice(i));
      if (!pm) return null;
      const name = pm[1].toLowerCase();
      i += pm[0].length;
      if (['before', 'after', 'first-line', 'first-letter'].includes(name)) {
        parts.push({type: 'pseudo-element'});
        return parts;
      }
      if (compound[i] === '(') {
        let j = i + 1, depth = 1, quote = '';
        while (j < len && depth > 0) {
          if (quote) { if (compound[j] === '\\') j++; else if (compound[j] === quote) quote = ''; j++; continue; }
          if (compound[j] === '"' || compound[j] === "'") { quote = compound[j]; j++; continue; }
          if (compound[j] === '(') depth++;
          else if (compound[j] === ')') depth--;
          j++;
        }
        const arg = compound.slice(i + 1, j - 1);
        parts.push({type: 'pseudo-fn', name, arg});
        i = j;
      } else {
        parts.push({type: 'pseudo', name});
      }
    } else {
      return null;
    }
  }
  return parts;
}

function compareSpec(a, b) {
  for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] - b[i];
  return 0;
}

function addSpec(a, b) { return [a[0] + b[0], a[1] + b[1], a[2] + b[2]]; }

function maxSpecOfList(list) {
  let best = [0, 0, 0];
  for (const s of list) {
    const sp = complexCssSpecificity(s);
    if (compareSpec(sp, best) > 0) best = sp;
  }
  return best;
}

function complexCssSpecificity(sel) {
  let total = [0, 0, 0];
  for (const {compound} of parseComplexCssSelector(sel)) {
    const parts = parseCompoundCssSelector(compound);
    if (!parts) continue;
    for (const p of parts) {
      if (p.type === 'id') total = addSpec(total, [1, 0, 0]);
      else if (p.type === 'class' || p.type === 'attr' || p.type === 'pseudo') total = addSpec(total, [0, 1, 0]);
      else if (p.type === 'tag' || p.type === 'pseudo-element') total = addSpec(total, [0, 0, 1]);
      else if (p.type === 'pseudo-fn') {
        if (p.name === 'not' || p.name === 'is' || p.name === 'has') {
          total = addSpec(total, maxSpecOfList(splitCssTopLevel(p.arg, ',').map(x => x.trim()).filter(Boolean)));
        } else if (p.name !== 'where') {
          total = addSpec(total, [0, 1, 0]);
        }
      }
    }
  }
  return total;
}

function elementSiblings(el) {
  return (el.parentNode?.children || []).filter(c => c.tagName !== '#TEXT');
}

function matchesCompoundCss(el, compound) {
  if (!el || el.tagName === '#TEXT') return false;
  const parts = parseCompoundCssSelector(compound);
  if (!parts) return false;
  for (const p of parts) {
    if (p.type === 'universal') continue;
    if (p.type === 'tag') { if (el.tagName !== p.value) return false; }
    else if (p.type === 'id') { if (el.id !== p.value) return false; }
    else if (p.type === 'class') { if (!el.classList.contains(p.value)) return false; }
    else if (p.type === 'attr') {
      const val = el.getAttribute(p.name);
      if (val === null || val === undefined) return false;
      if (p.value !== undefined && val !== p.value) return false;
    } else if (p.type === 'pseudo-element') {
      return false;
    } else if (p.type === 'pseudo') {
      if (p.name === 'first-child') {
        const sibs = elementSiblings(el);
        if (sibs[0] !== el) return false;
      } else if (p.name === 'last-child') {
        const sibs = elementSiblings(el);
        if (sibs[sibs.length - 1] !== el) return false;
      } else {
        return false;
      }
    } else if (p.type === 'pseudo-fn') {
      if (p.name === 'not') {
        const list = splitCssTopLevel(p.arg, ',').map(x => x.trim()).filter(Boolean);
        for (const inner of list) if (matchesComplexCss(el, inner)) return false;
      } else if (p.name === 'is' || p.name === 'where') {
        const list = splitCssTopLevel(p.arg, ',').map(x => x.trim()).filter(Boolean);
        if (!list.some(inner => matchesComplexCss(el, inner))) return false;
      } else {
        return false;
      }
    }
  }
  return true;
}

function matchesComplexCss(el, sel) {
  const tokens = parseComplexCssSelector(sel);
  if (!tokens.length) return false;
  function matchAt(node, idx) {
    if (!node || node.tagName === '#TEXT') return false;
    if (!matchesCompoundCss(node, tokens[idx].compound)) return false;
    if (idx === 0) return true;
    const comb = tokens[idx - 1].combinator;
    if (comb === '>') return matchAt(node.parentNode, idx - 1);
    if (comb === ' ') {
      let cur = node.parentNode;
      while (cur) {
        if (matchAt(cur, idx - 1)) return true;
        cur = cur.parentNode;
      }
      return false;
    }
    if (comb === '+') {
      const sibs = elementSiblings(node);
      const pos = sibs.indexOf(node);
      return pos > 0 && matchAt(sibs[pos - 1], idx - 1);
    }
    if (comb === '~') {
      const sibs = elementSiblings(node);
      const pos = sibs.indexOf(node);
      for (let k = pos - 1; k >= 0; k--) if (matchAt(sibs[k], idx - 1)) return true;
      return false;
    }
    return false;
  }
  return matchAt(el, tokens.length - 1);
}

function computeDashboardStyles(dashboardHtml, el, viewportWidth = 1280) {
  const rules = parseStylesheetRules(extractDashboardCss(dashboardHtml), viewportWidth);
  const matched = [];
  const winners = new Map();
  for (const rule of rules) {
    if (!matchesComplexCss(el, rule.selector)) continue;
    const spec = complexCssSpecificity(rule.selector);
    matched.push({selector: rule.selector, spec, order: rule.order, decls: rule.decls});
    for (const decl of rule.decls) {
      const prev = winners.get(decl.prop);
      const beats = !prev || (
        decl.important !== prev.important
          ? decl.important
          : (compareSpec(spec, prev.spec) > 0 || (compareSpec(spec, prev.spec) === 0 && rule.order >= prev.order))
      );
      if (beats) winners.set(decl.prop, {val: decl.val, important: decl.important, spec, order: rule.order, selector: rule.selector});
    }
  }
  return {
    styles: Object.fromEntries([...winners.entries()].map(([k, v]) => [k, v.val])),
    matched,
    winners,
  };
}

test('CSS specificity: #messages .markdown img does NOT override .attachment img in compiled assets/dashboard.html (desktop & mobile)', () => {
  const dashboardHtml = fs.readFileSync(dashboardHtmlPath, 'utf8');
  const h = createImageLoadingHarness({
    imageHandler: (url, apply) => { apply(url); return Promise.resolve(url); },
  });

  // Real message DOM: #messages > section.message.user > div.bubble.markdown > div.attachments > a.attachment > img
  const messagesEl = makeEl('div', {id: 'messages'});
  const userMsg = h.scope.messageNode({
    role: 'user',
    text: '请看这几张截图',
    timestamp: '2026-11-26T02:00:00Z',
    images: [{url: `/api/sessions/${SID_A}/uploads/att-spec.png`, alt: 'att-spec.png'}],
  });
  messagesEl.append(userMsg);
  const attImg = userMsg.querySelector('.attachments .attachment img');
  assert.ok(attImg, 'messageNode must render .attachments .attachment img inside .bubble.markdown');
  assert.ok(attImg.closest('.bubble.markdown'), 'attachment img is a descendant of .bubble.markdown');

  // Desktop (1280px)
  const attDesktop = computeDashboardStyles(dashboardHtml, attImg, 1280);
  const collidingDesktop = attDesktop.matched.filter(r => /#messages\s+\.(?:markdown|process-content)\s+img/.test(r.selector));
  assert.equal(
    collidingDesktop.length, 0,
    `#messages .markdown img must NOT match .attachment img on desktop; matched: ${collidingDesktop.map(r => r.selector).join(', ')}`,
  );
  assert.equal(attDesktop.styles.width, '100%');
  assert.equal(attDesktop.styles.height, '88px');
  assert.equal(attDesktop.styles['max-width'], 'none');
  assert.equal(attDesktop.styles['max-height'], 'none');
  assert.equal(attDesktop.styles['object-fit'], 'cover');
  assert.equal(attDesktop.styles.border, '0');
  assert.equal(attDesktop.styles['border-radius'], '0');

  // Mobile (390px <= 760px)
  const attMobile = computeDashboardStyles(dashboardHtml, attImg, 390);
  const collidingMobile = attMobile.matched.filter(r => /#messages\s+\.(?:markdown|process-content)\s+img/.test(r.selector));
  assert.equal(
    collidingMobile.length, 0,
    `#messages .markdown img must NOT match .attachment img on mobile; matched: ${collidingMobile.map(r => r.selector).join(', ')}`,
  );
  assert.equal(attMobile.styles.width, '100%');
  assert.equal(attMobile.styles.height, '74px');
  assert.equal(attMobile.styles['max-width'], 'none');
  assert.equal(attMobile.styles['max-height'], 'none');
  assert.equal(attMobile.styles['object-fit'], 'cover');
  assert.equal(attMobile.styles.border, '0');
  assert.equal(attMobile.styles['border-radius'], '0');

  // Optimistic outbox attachment img inside #messages also gets identical 88px / 74px cover styling
  const optMsg = h.scope.optimisticNode({
    requestId: 'req-spec',
    text: '发送中',
    state: 'sending',
    images: [{url: `/api/sessions/${SID_A}/uploads/opt-spec.png`, alt: 'opt-spec.png'}],
  });
  messagesEl.append(optMsg);
  const optImg = optMsg.querySelector('.attachments .attachment img');
  assert.ok(optImg);
  assert.equal(computeDashboardStyles(dashboardHtml, optImg, 1280).styles.height, '88px');
  assert.equal(computeDashboardStyles(dashboardHtml, optImg, 390).styles.height, '74px');

  // Regular markdown <img> inside #messages still gets compact inline caps (desktop & mobile)
  const assistantMsg = h.scope.messageNode({
    role: 'assistant',
    phase: 'final_answer',
    text: '目录 `shots/` 的 `hero.png`\n\n![行内图](/api/sessions/' + SID_A + '/images/0/0)',
    timestamp: '2026-11-26T02:01:00Z',
  });
  messagesEl.append(assistantMsg);
  const mdImg = assistantMsg.querySelector('.md-img-slot img');
  assert.ok(mdImg, 'assistant markdown must render regular .md-img-slot img');
  const mdDesktop = computeDashboardStyles(dashboardHtml, mdImg, 1280);
  assert.equal(mdDesktop.styles['max-width'], 'min(220px,100%)');
  assert.equal(mdDesktop.styles['max-height'], '172px');
  assert.equal(mdDesktop.styles.width, 'auto');
  assert.equal(mdDesktop.styles.height, 'auto');
  assert.equal(mdDesktop.styles['object-fit'], 'contain');
  const mdMobile = computeDashboardStyles(dashboardHtml, mdImg, 390);
  assert.equal(mdMobile.styles['max-width'], 'min(168px,100%)');
  assert.equal(mdMobile.styles['max-height'], '144px');

  // Inline code image thumb inside #messages stays unaffected by #messages .markdown img
  const codeThumb = assistantMsg.querySelector('img.inline-code-image-thumb');
  assert.ok(codeThumb, 'assistant markdown must render img.inline-code-image-thumb');
  const thumbDesktop = computeDashboardStyles(dashboardHtml, codeThumb, 1280);
  assert.equal(thumbDesktop.styles['max-width'], '124px');
  assert.equal(thumbDesktop.styles['max-height'], '136px');
  const thumbMobile = computeDashboardStyles(dashboardHtml, codeThumb, 390);
  assert.equal(thumbMobile.styles['max-width'], '100px');
  assert.equal(thumbMobile.styles['max-height'], '116px');

  // Preview modal markdown <img> outside #messages stays unconstrained (100% / auto)
  const previewWrap = makeEl('div', {className: ''});
  previewWrap.className = 'preview-markdown';
  h.scope.renderMarkdown(previewWrap, '![预览图](shots/p1.png)', [], {inPreview: true, previewBase: '/work', sessionId: SID_A});
  h.getEl('file-preview-body').append(previewWrap);
  const previewImg = previewWrap.querySelector('img');
  assert.ok(previewImg);
  const previewDesktop = computeDashboardStyles(dashboardHtml, previewImg, 1280);
  assert.equal(previewDesktop.styles['max-width'], '100%');
  assert.equal(previewDesktop.styles.height, 'auto');
  assert.equal(previewDesktop.styles['max-height'], undefined);
});

test('chat markdown safely maps escaped, HTML and stripped local image sources', () => {
  const requested = [];
  const h = createImageLoadingHarness({
    imageHandler(url, apply) {
      requested.push(url);
      apply('blob:mapped-file-img');
      return Promise.resolve('blob:mapped-file-img');
    },
  });
  // Strip all non-remote sources to prove only backend-authorized mappings can restore them.
  const hooks = new Map();
  h.scope.DOMPurify = {
    addHook(name, fn) { if (!hooks.has(name)) hooks.set(name, []); hooks.get(name).push(fn); },
    removeHook(name) { hooks.delete(name); },
    sanitize(markup) {
      const root = makeEl('root');
      root.innerHTML = markup;
      const walk = node => {
        for (const child of [...(node.children || [])]) {
          if (child.tagName === '#TEXT') continue;
          for (const fn of hooks.get('beforeSanitizeAttributes') || []) fn(child);
          if (child.tagName === 'IMG' && !/^(?:https?:|data:|blob:)/i.test(child.getAttribute('src') || '')) {
            child.removeAttribute('src');
          }
          for (const fn of hooks.get('afterSanitizeAttributes') || []) fn(child);
          walk(child);
        }
      };
      walk(root);
      return root.innerHTML;
    },
  };

  const mappedWrap = makeEl('div');
  const fileUri = 'file:///Users/test/.gemini/antigravity/brain/abc/shot.png';
  const apiUrl = `/api/sessions/${SID_A}/images/5/0`;
  h.scope.renderMarkdown(
    mappedWrap,
    `![实拍](${fileUri})`,
    [{source: fileUri, url: apiUrl}],
    {sessionId: SID_A},
  );
  const mappedImg = mappedWrap.querySelector('img');
  assert.ok(mappedImg);
  assert.equal(mappedImg.getAttribute('src'), 'blob:mapped-file-img');
  assert.deepEqual(requested, [apiUrl]);

  // Unmapped file:// URI must NOT be passed through as img src.
  const unmappedWrap = makeEl('div');
  h.scope.renderMarkdown(
    unmappedWrap,
    '![未授权](file:///Users/test/secret.png)',
    [],
    {sessionId: SID_A},
  );
  const unmappedImg = unmappedWrap.querySelector('img');
  assert.ok(unmappedImg);
  assert.equal(unmappedImg.getAttribute('src'), null);
  assert.deepEqual(requested, [apiUrl]);

  const cases=[
    {markdown:String.raw`![转义](shots/shot\(1\).png)`,source:'shots/shot(1).png'},
    {markdown:'![冒号](clock:12.png)',source:'clock:12.png'},
    {markdown:'<img src="clock:13&amp;14.png" alt="HTML">',source:'clock:13&14.png'},
    {markdown:'![编码](shots/shot%281%29.png)',source:'shots/shot(1).png'},
    {markdown:'<img src="shots/shot(1).png">',source:'shots/shot%281%29.png'},
    {markdown:'<img src="shots/100%invalid.png">',source:'shots/100%invalid.png'},
    {markdown:'<img src="/tmp/local.png">',source:'/tmp/local.png'},
  ];
  for(const [index,{markdown,source}] of cases.entries()){
    const wrap=makeEl('div'),url=`/api/sessions/${SID_A}/images/6/${index}`;
    h.scope.renderMarkdown(wrap,markdown,[null,{}, {source:42}, {source,url}],{sessionId:SID_A});
    assert.equal(wrap.querySelector('img')?.getAttribute('src'),'blob:mapped-file-img',markdown);
    assert.equal(requested.at(-1),url,markdown);
    assert.equal(wrap.querySelector('img').getAttribute('data-local-src'),null);
  }
  const before=[...requested];
  for(const source of ['file:///Users/test/secret.png','clock:unmapped.png','/tmp/unauthorized.png','shots/unauthorized.png','javascript:alert(1)','vbscript:evil']){
    const wrap=makeEl('div');
    h.scope.renderMarkdown(wrap,`<img src="${source}">`,[{source:'other.png',url:apiUrl}],{sessionId:SID_A});
    assert.equal(wrap.querySelector('img')?.getAttribute('src'),null,source);
    assert.deepEqual(requested,before,source);
  }
});
