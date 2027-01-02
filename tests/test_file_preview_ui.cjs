const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

const html = page();
const markedSrc = fs.readFileSync('assets/vendor/marked.umd.js', 'utf8');

const previewCode = legacy(
  'board-path.js',
  'api.js',
  'messages.js',
  'markdown.js',
  'overlays.js',
  'file-preview.js',
  'overlay-bindings.js',
  'file-preview-bindings.js',
  'navigation.js',
);

const staleFollowupCode = legacy('settings.js', 'hosts.js', 'composer.js', 'approval.js');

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

function matchesSimple(el, part) {
  if (!el || el.tagName === '#TEXT') return false;
  let rest = part.trim();
  if (!rest) return false;
  const tagMatch = /^[a-z0-9-]+/i.exec(rest);
  if (tagMatch) {
    if (el.tagName !== tagMatch[0].toUpperCase()) return false;
    rest = rest.slice(tagMatch[0].length);
  }
  for (const m of rest.matchAll(/#([a-z0-9_-]+)/gi)) {
    if (el.id !== m[1]) return false;
  }
  for (const m of rest.matchAll(/\.([a-z0-9_-]+)/gi)) {
    if (!el.classList.contains(m[1])) return false;
  }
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
  return String(str || '')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, '&');
}

function escapeHtml(str) {
  return String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

const VOID_TAGS = new Set(['img', 'br', 'hr', 'input', 'meta', 'link']);

function makeEl(tag, {id = ''} = {}) {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    id,
    parentNode: null,
    children: [],
    dataset: {},
    style: {},
    value: '',
    title: '',
    href: '',
    src: '',
    currentSrc: '',
    alt: '',
    target: '',
    rel: '',
    type: '',
    loading: '',
    hidden: false,
    disabled: false,
    checked: false,
    tabIndex: 0,
    scrolledIntoView: false,
    clicked: false,
    listeners,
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
    get innerHTML() {
      return this.children.map(c => serializeNode(c)).join('');
    },
    set innerHTML(markup) {
      for (const old of this.children) old.parentNode = null;
      this.children = [];
      const parsed = parseHtmlFragment(String(markup || ''));
      for (const child of parsed) this.append(child);
    },
    get protocol() {
      const m = /^([a-z][a-z0-9+.-]*:)/i.exec(this.getAttribute('href') || '');
      return m ? m[1].toLowerCase() : '';
    },
    hasAttribute(name) {
      return attrs.has(name);
    },
    setAttribute(name, value) {
      const str = String(value);
      attrs.set(name, str);
      if (name === 'id') this.id = str;
      if (name === 'class') this.className = str;
      if (name === 'href') this.href = str;
      if (name === 'src') { this.src = str; this.currentSrc = str; }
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
      if (name === 'src' && this.src) return this.src;
      if (name === 'alt' && this.alt) return this.alt;
      return null;
    },
    removeAttribute(name) {
      attrs.delete(name);
      if (name === 'src') { this.src = ''; this.currentSrc = ''; }
      if (name === 'href') this.href = '';
    },
    append(...nodes) {
      for (const n of nodes) {
        if (n === null || n === undefined) continue;
        const item = typeof n === 'string' ? makeText(n) : n;
        item.parentNode = this;
        this.children.push(item);
      }
    },
    prepend(...nodes) {
      for (const n of [...nodes].reverse()) {
        if (n === null || n === undefined) continue;
        const item = typeof n === 'string' ? makeText(n) : n;
        item.parentNode = this;
        this.children.unshift(item);
      }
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
    dispatch(type, event = {}) {
      const ev = {
        target: this,
        currentTarget: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...event,
      };
      for (const fn of listeners.get(type) || []) fn(ev);
      return ev;
    },
    click() { el.clicked = true; el.dispatch('click'); },
    focus() { el.focused = true; },
    scrollIntoView() { el.scrolledIntoView = true; },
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

function makeText(text) {
  return {
    tagName: '#TEXT',
    parentNode: null,
    _text: text,
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v || ''); },
  };
}

function serializeNode(node) {
  if (node.tagName === '#TEXT') return escapeHtml(node._text);
  const tag = node.tagName.toLowerCase();
  const attrStr = [...node._attrs.entries()]
    .map(([k, v]) => ` ${k}="${String(v).replace(/"/g, '&quot;')}"`)
    .join('');
  if (VOID_TAGS.has(tag)) return `<${tag}${attrStr}>`;
  return `<${tag}${attrStr}>${node.children.map(serializeNode).join('')}</${tag}>`;
}

function parseHtmlFragment(markup) {
  const root = makeEl('root');
  const stack = [root];
  const tokenRe = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9-]+)\s*>|<([a-zA-Z0-9-]+)((?:\s+[^<>]*?)?)\s*(\/?)>|([^<]+)/g;
  let m;
  while ((m = tokenRe.exec(markup))) {
    const parent = stack[stack.length - 1];
    if (m[5] !== undefined) {
      parent.append(makeText(unescapeHtml(m[5])));
    } else if (m[1]) {
      const closeTag = m[1].toUpperCase();
      for (let i = stack.length - 1; i > 0; i--) {
        if (stack[i].tagName === closeTag) {
          stack.length = i;
          break;
        }
      }
    } else if (m[2]) {
      const tag = m[2].toLowerCase();
      const el = makeEl(tag);
      const attrPart = m[3] || '';
      const attrRe = /([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
      let am;
      while ((am = attrRe.exec(attrPart))) {
        const val = am[2] ?? am[3] ?? am[4] ?? '';
        el.setAttribute(am[1], unescapeHtml(val));
      }
      parent.append(el);
      if (!VOID_TAGS.has(tag) && !m[4]) stack.push(el);
    }
  }
  return root.children;
}

function createFakeDOMPurify() {
  const hooks = new Map();
  return {
    addHook(name, fn) {
      if (!hooks.has(name)) hooks.set(name, []);
      hooks.get(name).push(fn);
    },
    removeHook(name) {
      hooks.delete(name);
    },
    sanitize(markup) {
      const root = makeEl('root');
      root.innerHTML = markup;
      const beforeHooks = hooks.get('beforeSanitizeAttributes') || [];
      const afterHooks = hooks.get('afterSanitizeAttributes') || [];
      const walk = node => {
        for (const child of [...(node.children || [])]) {
          if (child.tagName === '#TEXT') continue;
          if (child.tagName === 'SCRIPT') { child.remove(); continue; }
          for (const fn of beforeHooks) fn(child);
          // Mirror real DOMPurify: strip file:// from href and src
          const href = child.getAttribute('href') || '';
          if (/^(?:file:|conversation:|javascript:)/i.test(href)) child.removeAttribute('href');
          const src = child.getAttribute('src') || '';
          if (/^(?:file:|javascript:)/i.test(src)) child.removeAttribute('src');
          for (const fn of afterHooks) fn(child);
          walk(child);
        }
      };
      walk(root);
      return root.innerHTML;
    },
  };
}

function makeHistory(initialUrl, initialState = null) {
  const location = {pathname: '', search: '', hostname: '127.0.0.1'};
  function sync(url) {
    const parsed = new URL(url, 'http://127.0.0.1');
    location.pathname = parsed.pathname;
    location.search = parsed.search;
  }
  sync(initialUrl);
  const sim = {
    entries: [{state: initialState ? structuredClone(initialState) : null, url: initialUrl}],
    index: 0,
    popListeners: [],
    location,
    history: {
      get length() { return sim.entries.length; },
      get state() { return sim.entries[sim.index]?.state ?? null; },
      pushState(state, _title, url) {
        sim.entries = sim.entries.slice(0, sim.index + 1);
        sim.entries.push({state: state == null ? null : structuredClone(state), url: String(url)});
        sim.index = sim.entries.length - 1;
        sync(String(url));
      },
      replaceState(state, _title, url) {
        sim.entries[sim.index] = {state: state == null ? null : structuredClone(state), url: String(url)};
        sync(String(url));
      },
      back() {
        queueMicrotask(() => {
          if (sim.index <= 0) return;
          sim.index--;
          sync(sim.entries[sim.index].url);
          for (const fn of sim.popListeners) fn({state: sim.history.state});
        });
      },
    },
  };
  return sim;
}

const flushMicrotasks = async () => {
  for (let i = 0; i < 8; i++) await Promise.resolve();
};

const TASK_ID = '332da222-1111-4222-8333-444444444444';

function createPreviewHarness({fetchMap = {}, tatai = undefined, urlApi = URL, copyText: customCopyText = undefined} = {}) {
  const hist = makeHistory('/?task=' + TASK_ID, {sbNav: 'detail', fromList: true, taskId: TASK_ID});
  const controls = new Map();
  const docListeners = new Map();
  const fetchCalls = [];
  const copied = [];
  const createdElements = [];

  const getEl = id => {
    if (!controls.has(id)) {
      const el = makeEl('div', {id});
      if (['lightbox', 'file-preview-modal', 'new-task-modal', 'settings-panel', 'folder-trust-wrap', 'file-preview-download', 'file-preview-copy-content'].includes(id)) {
        el.hidden = true;
      }
      controls.set(id, el);
    }
    return controls.get(id);
  };

  for (const id of [
    'shell', 'list', 'messages', 'lightbox', 'lightbox-image', 'lightbox-close',
    'file-preview-modal', 'file-preview-title', 'file-preview-path', 'file-preview-body',
    'file-preview-back', 'file-preview-close', 'file-preview-copy-content', 'file-preview-copy', 'file-preview-download',
    'new-task-modal', 'settings-panel', 'settings-toggle', 'cancel-new-task', 'create-new-task',
    'project-select', 'folder-trust', 'folder-trust-wrap', 'new-task-error',
  ]) {
    getEl(id);
  }

  const scope = {
    URL: urlApi, URLSearchParams, Blob, Map, Set, Array, Object, Number, String, JSON, Date, Math, Promise, Error, RegExp,
    AbortController, setTimeout, clearTimeout,
    marked,
    DOMPurify: createFakeDOMPurify(),
    boardBase: '',
    location: hist.location,
    history: hist.history,
    selected: TASK_ID,
    draft: null,
    tasks: [{session_id: TASK_ID, native_session_id: TASK_ID, provider: 'antigravity', status: 'completed'}],
    hostFilter: 'all',
    listSignature: '',
    idPattern: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
    $: getEl,
    document: {
      createElement: tag => {
        const el = makeEl(tag);
        createdElements.push(el);
        return el;
      },
      createTextNode: text => makeText(text),
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    matchMedia: () => ({matches: true}),
    copyText: customCopyText || (async text => { copied.push(text); return true; }),
    closeSettings: () => { getEl('settings-panel').hidden = true; },
    select(id) { scope.selected = id; },
    refresh() {},
    saveListScroll() {},
    markRead() {},
    startDraft() {},
    chosenFolder: () => null,
    newTaskProjects: [],
    newTaskHost: 'codex',
    fetch: async (url) => {
      fetchCalls.push(url);
      const entry = typeof fetchMap === 'function' ? fetchMap(url) : fetchMap[url];
      if (!entry) return {ok: false, status: 404, text: async () => JSON.stringify({error: 'not found'})};
      if (entry.blob) {
        return {
          ok: entry.status === undefined || (entry.status >= 200 && entry.status < 300),
          status: entry.status ?? 200,
          blob: async () => entry.blob,
          text: async () => '',
        };
      }
      if (entry.rawText !== undefined) {
        return {
          ok: entry.status === undefined || (entry.status >= 200 && entry.status < 300),
          status: entry.status ?? 200,
          text: async () => entry.rawText,
        };
      }
      return {
        ok: entry.status === undefined || (entry.status >= 200 && entry.status < 300),
        status: entry.status ?? 200,
        text: async () => JSON.stringify(entry.body ?? entry),
      };
    },
  };
  if (tatai !== undefined) scope.Tatai = tatai;

  vm.createContext(scope);
  vm.runInContext(previewCode, scope);
  hist.popListeners.push(() => scope.handlePopState());

  return {scope, controls, hist, fetchCalls, copied, docListeners, getEl, createdElements};
}

test('CSS layers #lightbox (z-index 60) above #file-preview-modal (z-index 35)', () => {
  const lb = /\.lightbox\{[^}]*z-index:(\d+)/.exec(html);
  const fp = /\.file-preview-modal\{[^}]*z-index:(\d+)/.exec(html);
  assert.ok(lb && fp, 'both z-index rules must exist');
  assert.equal(Number(lb[1]), 60);
  assert.equal(Number(fp[1]), 35);
});

test('HTML preview fetches and caches subdirectory and file URI images, with one request per concurrent path', async () => {
  const dir = '/work/reports';
  const htmlPath = dir + '/report.html';
  const path = 'figures/示意图 01.png';
  const dataUrl = 'data:image/png;base64,cG5n';
  const h = createPreviewHarness({fetchMap: url => url.includes('/file?') ? {
    kind: 'html', name: 'report.html', path: htmlPath, dir, content: `<img src="${path}">`,
  } : null});
  const handlers = new Map();
  const messages = [];
  const frameWindow = {postMessage: payload => messages.push(payload)};
  h.scope.window = {
    addEventListener: (type, listener) => handlers.set(type, listener),
    removeEventListener: type => handlers.delete(type),
  };
  const makeElement = h.scope.document.createElement;
  h.scope.document.createElement = tag => {
    const el = makeElement(tag);
    if (tag === 'iframe') el.contentWindow = frameWindow;
    return el;
  };
  h.scope.FileReader = class {
    async readAsDataURL(blob) {
      this.result = `data:${blob.type};base64,${Buffer.from(await blob.arrayBuffer()).toString('base64')}`;
      this.onload();
    }
  };

  const fetch = h.scope.Tatai.net.request;
  const rawRequests = [];
  const completions = [];
  h.scope.Tatai.net.request = (url, options) => {
    if (!url.includes('/file-raw?')) return fetch(url, options);
    rawRequests.push({url, options});
    return new Promise(resolve => completions.push(resolve));
  };
  const okImage = {ok: true, blob: async () => new Blob(['png'], {type: 'image/png'})};
  await h.scope.openFilePreview(htmlPath);
  const frame = h.getEl('file-preview-body').querySelector('iframe');
  assert.ok(frame);
  assert.ok(!frame.getAttribute('sandbox').includes('allow-same-origin'));
  const receive = handlers.get('message');
  const request = (reqId, path, source = frameWindow) => receive({source, data: {type: 'tower-preview-asset', reqId, path}});
  const expectedBase = `&base=${encodeURIComponent(dir)}`;
  const rawPrefix = `/api/sessions/${TASK_ID}/file-raw?path=`;

  await request(0, path, {});
  assert.equal(rawRequests.length, 0);
  const first = request(1, path);
  const second = request(2, ` ${path} `);
  assert.equal(rawRequests.length, 1);
  assert.equal(rawRequests[0].url, rawPrefix + encodeURIComponent(path) + expectedBase);
  assert.ok(rawRequests[0].options.signal instanceof AbortSignal);
  assert.equal(messages.length, 0);
  completions.shift()(okImage);
  await Promise.all([first, second]);
  await request(3, path);
  assert.equal(rawRequests.length, 1);
  assert.deepEqual(messages.map(msg => [msg.type, msg.reqId, msg.dataUrl]), [1, 2, 3].map(id => ['tower-preview-asset-reply', id, dataUrl]));

  const fileUri = `file://localhost${dir}/figures/large.png`;
  const fileRequest = request(4, fileUri);
  assert.equal(rawRequests[1].url, rawPrefix + encodeURIComponent(fileUri) + expectedBase);
  completions.shift()({ok: false});
  await fileRequest;
  assert.equal(messages.at(-1).dataUrl, '');
  const retry = request(5, fileUri);
  assert.equal(rawRequests.length, 3, 'a failed request must be retryable');
  h.scope.closeFilePreview(true);
  assert.equal(rawRequests[2].options.signal.aborted, true);
  assert.equal(handlers.has('message'), false);
  completions.shift()(okImage);
  await retry;
  assert.deepEqual(messages.map(msg => msg.reqId), [1, 2, 3, 4]);
});

test('a[data-file-uri] and CLI inline code paths trigger openFilePreview while non-file code spans stay plain', () => {
  const h = createPreviewHarness();
  const opened = [];
  h.scope.openFilePreview = (ref, opts) => { opened.push([ref, opts]); };

  const container = makeEl('div');
  const md = [
    '查看 [m1-ui-verification.md](file:///Users/demo/.gemini/antigravity/brain/332da222/m1-ui-verification.md) 和 [shots](file:///Users/demo/shots)。',
    '文件：`m1-ui-verification.md`、`01-cover.png`、`scripts/server.py:42`、`~/Documents/notes.md`。',
    '非文件：`npm test`、`node.js`、`next.js`、`vue.js`、`react.js`、`three.js`、`web.dev`、`--safe-mode`、`foo()`、`@scope/pkg`、`https://example.com/a.md`。',
    '```js\nconst x = "01-cover.png";\n```',
  ].join('\n\n');

  h.scope.renderMarkdown(container, md);

  // 1) a[data-file-uri] links open preview on click
  const fileLinks = container.querySelectorAll('a[data-file-uri]');
  assert.equal(fileLinks.length, 2);
  fileLinks[0].dispatch('click');
  fileLinks[1].dispatch('keydown', {key: 'Enter'});
  assert.equal(opened[0][0], 'file:///Users/demo/.gemini/antigravity/brain/332da222/m1-ui-verification.md');
  assert.equal(opened[1][0], 'file:///Users/demo/shots');

  // 2) Only file-like inline <code> spans get .file-code-ref (NOT pre>code, NOT non-file code)
  const codeRefs = container.querySelectorAll('code.file-code-ref');
  assert.deepEqual(
    codeRefs.map(c => c.textContent),
    ['m1-ui-verification.md', '01-cover.png', 'scripts/server.py:42', '~/Documents/notes.md'],
  );
  codeRefs[0].dispatch('click');
  codeRefs[2].dispatch('keydown', {key: 'Enter'});
  assert.equal(opened[2][0], 'm1-ui-verification.md');
  assert.equal(opened[3][0], 'scripts/server.py:42');

  // Verify non-file inline <code> stayed plain without .file-code-ref
  const plainCodes = container.querySelectorAll('code').filter(c => !c.classList.contains('file-code-ref') && !c.closest('pre'));
  for (const forbidden of ['npm test', 'node.js', 'next.js', 'vue.js', 'react.js', 'three.js', 'web.dev', '--safe-mode', 'foo()', '@scope/pkg', 'https://example.com/a.md']) {
    assert.ok(plainCodes.some(c => c.textContent === forbidden), `expected plain <code> for ${forbidden}`);
  }
});

test('spaced local Worktree paths open inline previews and encode image thumbnails', () => {
  const h = createPreviewHarness();
  const opened = [];
  const images = [];
  h.scope.openFilePreview = ref => opened.push(ref);
  h.scope.Tatai = {net: {image() {}}};
  h.scope.attachManagedImage = (_img, _card, url) => images.push(url);
  const root = '/Users/demo/Library/Application Support/Tower/worktrees/My Project/.ui-audit/';
  const refs = [root + 'onboarding-ui-demo.html', root + 'screen shot.png', root + 'review notes.md', root + 'My Docs/', root + 'My Docs'];
  const container = makeEl('div');
  h.scope.renderMarkdown(container, refs.map(ref => '`' + ref + '`').join('、'));
  const codes = container.querySelectorAll('code.file-code-ref');
  assert.deepEqual(codes.map(code => code.textContent), refs);
  for (const code of codes) code.dispatch('click');
  assert.deepEqual(opened, refs);
  assert.equal(h.scope.isDirectoryCodeRef(refs[3]), true);
  assert.equal(h.scope.isDirectoryCodeRef(refs[4]), true);
  for (const ref of refs) assert.equal(h.scope.isChatLocalLinkRef(ref), true);

  const imageContainer = makeEl('div');
  const innerHTML = Object.getOwnPropertyDescriptor(imageContainer, 'innerHTML');
  Object.defineProperty(imageContainer, 'innerHTML', {
    get: innerHTML.get,
    set(markup) {
      innerHTML.set.call(this, markup);
      for (const code of this.querySelectorAll('code')) {
        code.parentNode.insertBefore = function(node, before) {
          node.parentNode = this;
          this.children.splice(this.children.indexOf(before), 0, node);
        };
        code.parentNode.append = function(...nodes) {
          for (const node of nodes) {
            node.remove?.();
            node.parentNode = this;
            this.children.push(node);
          }
        };
      }
    },
  });
  // Give only this test browser-like node moving, without changing the existing harness.
  const createElement = h.scope.document.createElement;
  h.scope.document.createElement = tag => {
    const el = createElement(tag);
    el.append = function(...nodes) {
      for (const node of nodes) {
        node.remove?.();
        node.parentNode = this;
        this.children.push(node);
      }
    };
    return el;
  };
  h.scope.renderMarkdown(imageContainer, '`' + refs[1] + '`');
  assert.equal(imageContainer.querySelectorAll('.inline-code-image-thumb').length, 1);
  assert.deepEqual(images, [`/api/sessions/${TASK_ID}/file-raw?path=${encodeURIComponent(refs[1])}`]);
  imageContainer.querySelector('code').dispatch('click');
  assert.equal(opened.at(-1), refs[1]);
});

test('only safe absolute local paths allow single spaces; commands and malformed paths stay plain', () => {
  const h = createPreviewHarness();
  const accepted = ['/tmp/My Docs/demo.html', '/private/tmp/My Docs/shot.png', '/var/folders/ab/My Docs/note.md', '~/My Docs/', '/Users/demo/My Docs/a.html:12'];
  for (const ref of accepted) assert.equal(h.scope.previewableCodeRef(ref), ref);
  const rejected = [
    'cat foo.py', 'git status', 'npm run build', 'docs/My Docs/a.md',
    '/Users/demo/app --flag', '/Users/demo/app -x.html', '/Users/demo/ordinary sentence',
    '/Users/demo/My  Docs/a.html', '/Users/demo/ My Docs/a.html', '/Users/demo/My Docs /a.html',
    '/Users/demo/My\nDocs/a.html', '/Users/demo/My\tDocs/a.html', '/Users/demo/a.html\n',
    ...Array.from('()[]{}<>;=|&$*?`"\'').map(char => `/Users/demo/My${char}Docs/a.html`),
  ];
  for (const ref of rejected) assert.equal(h.scope.previewableCodeRef(ref), null, ref);
  for (const ref of rejected.filter(ref => ref.startsWith('/Users/'))) assert.equal(h.scope.isChatLocalLinkRef(ref), false, ref);
  const container = makeEl('div');
  h.scope.renderMarkdown(container, rejected.filter(ref => !/[\n`]/.test(ref)).map(ref => '`' + ref + '`').join('、'));
  assert.equal(container.querySelectorAll('code.file-code-ref').length, 0);
});

test('Markdown preview unwraps carousels & alerts, rewrites local img src, supports previewStack back, and mobile overlay close', async () => {
  const mdDir = '/Users/demo/.gemini/antigravity/brain/332da222';
  const mdPath = mdDir + '/m1-ui-verification.md';
  const shotsPath = mdDir + '/shots';
  const mdContent = [
    '# UI 验收报告',
    '',
    '> [!IMPORTANT]',
    '> 关键验证已完成。',
    '',
    '````carousel',
    '![首页截图](shots/01-cover.png)',
    '<!-- slide -->',
    '![绝对路径截图](/Users/demo/.gemini/antigravity/brain/332da222/shots/02-detail.png)',
    '<!-- slide -->',
    '![File URI 截图](file:///Users/demo/.gemini/antigravity/brain/332da222/shots/03-modal.png)',
    '````',
    '',
    '查看目录 [shots](shots) 或源码 [server.py](file:///Users/demo/repo/scripts/server.py#L2-L3)。',
  ].join('\n');

  const h = createPreviewHarness({
    fetchMap: url => {
      if (url.includes('m1-ui-verification.md')) {
        return {
          kind: 'markdown',
          name: 'm1-ui-verification.md',
          path: mdPath,
          dir: mdDir,
          size: mdContent.length,
          content: mdContent,
          truncated: false,
          download_url: `/api/sessions/${TASK_ID}/file-raw?path=${encodeURIComponent(mdPath)}&download=1`,
        };
      }
      if (url.includes('path=shots')) {
        return {
          kind: 'directory',
          name: 'shots',
          path: shotsPath,
          dir: shotsPath,
          entries: [
            {name: '01-cover.png', path: shotsPath + '/01-cover.png', is_dir: false, size: 1200, is_image: true, raw_url: `/api/sessions/${TASK_ID}/file-raw?path=${encodeURIComponent(shotsPath + '/01-cover.png')}`},
            {name: 'notes.txt', path: shotsPath + '/notes.txt', is_dir: false, size: 40, is_image: false, raw_url: null},
          ],
          total: 2,
          truncated: false,
        };
      }
      if (url.includes('server.py')) {
        return {
          kind: 'text',
          name: 'server.py',
          path: '/Users/demo/repo/scripts/server.py',
          dir: '/Users/demo/repo/scripts',
          size: 80,
          language: 'python',
          content: 'line 1\nline 2\nline 3\nline 4',
          total_lines: 4,
          line_start: 2,
          line_end: 3,
          truncated: false,
          download_url: `/api/sessions/${TASK_ID}/file-raw?path=server.py&download=1`,
        };
      }
      return null;
    },
  });

  // 1) Open markdown preview
  await h.scope.openFilePreview('m1-ui-verification.md');
  assert.equal(h.getEl('file-preview-modal').hidden, false);
  assert.equal(h.scope.hasOpenOverlay(), true);
  assert.equal(h.hist.history.state.sbFilePreview, true);

  const body = h.getEl('file-preview-body');
  // Carousel unwrapped into .preview-carousel with 3 .preview-carousel-slide cards (not <pre><code>!)
  assert.equal(body.querySelectorAll('.preview-carousel').length, 1);
  assert.equal(body.querySelectorAll('.preview-carousel-slide').length, 3);
  assert.equal(body.querySelectorAll('pre').length, 0);

  // GitHub alert transformed
  const alerts = body.querySelectorAll('blockquote.preview-alert.preview-alert-important');
  assert.equal(alerts.length, 1);
  assert.equal(alerts[0].querySelector('.preview-alert-title').textContent, '重要');

  // All 3 local image srcs rewritten to /api/sessions/<sid>/file-raw?path=...&base=...
  const imgs = body.querySelectorAll('img');
  assert.equal(imgs.length, 3);
  assert.match(imgs[0].getAttribute('src'), new RegExp(`^/api/sessions/${TASK_ID}/file-raw\\?path=shots%2F01-cover\\.png&base=`));
  assert.match(imgs[1].getAttribute('src'), new RegExp(`^/api/sessions/${TASK_ID}/file-raw\\?path=%2FUsers%2Fdemo`));
  assert.match(imgs[2].getAttribute('src'), new RegExp(`^/api/sessions/${TASK_ID}/file-raw\\?path=file%3A%2F%2F%2FUsers`));

  // 2) Clicking a preview image opens #lightbox on top; first mobile Back closes lightbox ONLY, keeping modal open!
  imgs[0].dispatch('click');
  assert.equal(h.getEl('lightbox').hidden, false);
  assert.equal(h.hist.history.state.sbLightbox, true);
  assert.equal(h.hist.history.state.sbFilePreview, true);

  h.hist.history.back();
  await flushMicrotasks();
  assert.equal(h.getEl('lightbox').hidden, true, 'first Back closes lightbox');
  assert.equal(h.getEl('file-preview-modal').hidden, false, 'file preview stays open after lightbox Back');

  // 3) Clicking relative link [shots](shots) pushes onto previewStack and renders directory gallery
  const relLinks = body.querySelectorAll('a[data-preview-rel]');
  assert.equal(relLinks.length, 1);
  relLinks[0].dispatch('click');
  await flushMicrotasks();
  assert.equal(h.getEl('file-preview-title').textContent, '📁 shots');
  assert.equal(body.querySelectorAll('.preview-thumb').length, 1);
  assert.equal(body.querySelectorAll('.preview-dir-row').length, 2);

  // Clicking header ‹ 返回 pops previewStack back to m1-ui-verification.md!
  h.getEl('file-preview-back').dispatch('click');
  await flushMicrotasks();
  assert.equal(h.getEl('file-preview-title').textContent, 'm1-ui-verification.md');

  // 4) Clicking file:// link with #L2-L3 renders line-numbered text highlighting lines 2..3
  const codeLink = body.querySelectorAll('a[data-file-uri]')[0];
  codeLink.dispatch('click');
  await flushMicrotasks();
  const hiRows = body.querySelectorAll('.preview-code-line.is-highlighted');
  assert.deepEqual(hiRows.map(r => r.dataset.line), ['2', '3']);
  assert.equal(hiRows[0].scrolledIntoView, true);

  // 5) Mobile Back closes #file-preview-modal without leaving task detail view!
  h.hist.history.back();
  await flushMicrotasks();
  assert.equal(h.getEl('file-preview-modal').hidden, true);
  assert.equal(h.scope.selected, TASK_ID);
  assert.equal(h.scope.hasOpenOverlay(), false);
});

test('Relay transport routes image, SVG, PDF, and downloads through Tatai.net and revokes Blob URLs on close', async () => {
  const netRequests = [];
  const netImages = [];
  const createdBlobs = [];
  const revokedBlobs = [];
  let blobSeq = 0;

  const fakeURL = {
    createObjectURL(blob) {
      const u = `blob:relay-preview-${++blobSeq}`;
      createdBlobs.push({url: u, blob});
      return u;
    },
    revokeObjectURL(url) {
      revokedBlobs.push(url);
    },
  };

  const rawPdfUrl = `/api/sessions/${TASK_ID}/file-raw?path=%2Fwork%2Freport.pdf`;
  const rawPdfDl = `${rawPdfUrl}&download=1`;
  const rawSvgUrl = `/api/sessions/${TASK_ID}/file-raw?path=%2Fwork%2Fdiagram.svg`;
  const rawSvgDl = `${rawSvgUrl}&download=1`;

  const relayTatai = {
    net: {
      transport: {name: 'relay'},
      async request(path, init) {
        netRequests.push([path, init]);
        if (path.includes('/file?path=report.pdf')) {
          return {
            ok: true,
            status: 200,
            text: async () => JSON.stringify({
              kind: 'pdf',
              name: 'report.pdf',
              path: '/work/report.pdf',
              dir: '/work',
              size: 1024,
              raw_url: rawPdfUrl,
              download_url: rawPdfDl,
            }),
          };
        }
        if (path.includes('/file?path=diagram.svg')) {
          return {
            ok: true,
            status: 200,
            text: async () => JSON.stringify({
              kind: 'image',
              name: 'diagram.svg',
              path: '/work/diagram.svg',
              dir: '/work',
              size: 256,
              raw_url: rawSvgUrl,
              download_url: rawSvgDl,
            }),
          };
        }
        if (path === rawPdfUrl || path === rawPdfDl) {
          return {
            ok: true,
            status: 200,
            blob: async () => new Blob(['%PDF-1.4'], {type: 'application/pdf'}),
          };
        }
        return {ok: false, status: 404, text: async () => JSON.stringify({error: 'not found'})};
      },
      image(path, apply) {
        netImages.push(path);
        const blobUrl = `blob:image-cache-${netImages.length}`;
        apply(blobUrl);
        return Promise.resolve(blobUrl);
      },
    },
  };

  const h = createPreviewHarness({tatai: relayTatai, urlApi: fakeURL});
  const body = h.getEl('file-preview-body');

  // 1) SVG image preview routes through Tatai.net.image (never raw /api/ in img.src or dl.href)
  await h.scope.openFilePreview('diagram.svg');
  const svgImg = body.querySelector('img');
  assert.ok(svgImg);
  assert.deepEqual(netImages, [rawSvgUrl]);
  assert.equal(svgImg.src, 'blob:image-cache-1');
  assert.equal(h.getEl('file-preview-download').href, '#');
  assert.equal(h.getEl('file-preview-download').dataset.relayDownload, rawSvgDl);

  // 2) PDF preview fetches bytes through Tatai.net.request -> Blob URL (never raw /api/ in iframe.src)
  await h.scope.openFilePreview('report.pdf', {push: true});
  await flushMicrotasks();
  const frame = body.querySelector('iframe');
  const openLink = body.querySelector('a.subtle-button');
  assert.ok(frame && openLink);
  assert.ok(netRequests.some(([p]) => p === rawPdfUrl));
  assert.equal(frame.src, 'blob:relay-preview-1');
  assert.equal(openLink.href, 'blob:relay-preview-1');
  assert.equal(openLink.hidden, false);

  // Clicking header download in relay mode fetches via Tatai.net.request -> Blob URL
  h.getEl('file-preview-download').dispatch('click');
  await flushMicrotasks();
  assert.ok(netRequests.some(([p]) => p === rawPdfDl));
  assert.equal(createdBlobs.length, 2);

  // 3) Closing modal revokes all created Blob URLs
  h.scope.closeFilePreview(true);
  assert.deepEqual(revokedBlobs.sort(), ['blob:relay-preview-1', 'blob:relay-preview-2']);
});

test('file preview header markup & CSS include #file-preview-copy-content before #file-preview-copy with mobile rules', () => {
  const actionsMatch = /<div class="file-preview-actions">([\s\S]*?)<\/div>/.exec(html);
  assert.ok(actionsMatch, '.file-preview-actions must exist in markup');
  const actionsHtml = actionsMatch[1];
  const copyContentIdx = actionsHtml.indexOf('id="file-preview-copy-content"');
  const copyPathIdx = actionsHtml.indexOf('id="file-preview-copy"');
  assert.ok(copyContentIdx >= 0 && copyPathIdx > copyContentIdx, '#file-preview-copy-content must appear before #file-preview-copy');
  assert.match(actionsHtml, /<button class="subtle-button file-preview-copy-content" id="file-preview-copy-content" type="button" hidden>复制全文<\/button>/);
  assert.match(html, /\.subtle-button\.file-preview-copy-content\{/);
  assert.match(html, /\.subtle-button\.file-preview-copy-content\[data-copied-state="ok"\]\{/);
  assert.match(html, /\.subtle-button\.file-preview-copy-content\[data-copied-state="err"\]\{/);
  assert.match(html, /@media\s*\(max-width:\s*600px\)/);
});

test('copy full content button shows for text/markdown, copies exact source without line numbers, handles truncated fetch+cache+retry, and hides for non-text kinds', async () => {
  const jsonContent = '{\n  "log": {\n    "loglevel": "warning"\n  },\n  "inbounds": [\n    { "port": 8443 }\n  ]\n}\n';
  const mdContent = '# Config Guide\n\n> [!TIP]\n> Copy raw markdown directly.\n\n```json\n{"ok":true}\n```\n';
  const truncatedPreview = 'line 1\nline 2\n';
  const fullLargeText = 'line 1\nline 2\nline 3\nline 4\nfull-tail-content\n';
  const largeRawUrl = `/api/sessions/${TASK_ID}/file-raw?path=%2Fwork%2Flarge.json`;

  let failCopyOnce = false;
  const copied = [];
  const h = createPreviewHarness({
    copyText: async text => {
      if (failCopyOnce) {
        failCopyOnce = false;
        return false;
      }
      copied.push(text);
      return true;
    },
    fetchMap: url => {
      if (url.includes('v2rayN-mac-jp-antigravity-8443.json')) {
        return {
          kind: 'text',
          name: 'v2rayN-mac-jp-antigravity-8443.json',
          path: '/Users/jingang/v2rayN-jp-configs/v2rayN-mac-jp-antigravity-8443.json',
          dir: '/Users/jingang/v2rayN-jp-configs',
          size: jsonContent.length,
          language: 'json',
          content: jsonContent,
          total_lines: 8,
          truncated: false,
          raw_url: `/api/sessions/${TASK_ID}/file-raw?path=v2rayN-mac-jp-antigravity-8443.json`,
          download_url: `/api/sessions/${TASK_ID}/file-raw?path=v2rayN-mac-jp-antigravity-8443.json&download=1`,
        };
      }
      if (url.includes('guide.md')) {
        return {
          kind: 'markdown',
          name: 'guide.md',
          path: '/work/guide.md',
          dir: '/work',
          size: mdContent.length,
          content: mdContent,
          truncated: false,
          raw_url: `/api/sessions/${TASK_ID}/file-raw?path=guide.md`,
          download_url: `/api/sessions/${TASK_ID}/file-raw?path=guide.md&download=1`,
        };
      }
      if (url.includes('/file?path=large.json')) {
        return {
          kind: 'text',
          name: 'large.json',
          path: '/work/large.json',
          dir: '/work',
          size: 700000,
          language: 'json',
          content: truncatedPreview,
          total_lines: 2,
          truncated: true,
          raw_url: largeRawUrl,
          download_url: `${largeRawUrl}&download=1`,
        };
      }
      if (url === largeRawUrl) {
        return {status: 200, rawText: fullLargeText};
      }
      if (url.includes('/file?path=legacy-large.json')) {
        return {
          kind: 'text',
          name: 'legacy-large.json',
          path: '/work/legacy-large.json',
          dir: '/work',
          size: 700000,
          language: 'json',
          content: truncatedPreview,
          total_lines: 2,
          truncated: true,
          download_url: `${largeRawUrl}&download=1`,
        };
      }
      if (url === `${largeRawUrl}&download=1`) {
        return {status: 200, rawText: fullLargeText};
      }
      if (url.includes('/file?path=broken-large.txt')) {
        return {
          kind: 'text',
          name: 'broken-large.txt',
          path: '/work/broken-large.txt',
          dir: '/work',
          size: 700000,
          language: 'text',
          content: 'partial',
          truncated: true,
          raw_url: `/api/sessions/${TASK_ID}/file-raw?path=broken-large.txt`,
          download_url: `/api/sessions/${TASK_ID}/file-raw?path=broken-large.txt&download=1`,
        };
      }
      if (url === `/api/sessions/${TASK_ID}/file-raw?path=broken-large.txt`) {
        return {status: 500, rawText: 'server error'};
      }
      if (url.includes('path=shots')) {
        return {kind: 'directory', name: 'shots', path: '/work/shots', dir: '/work/shots', entries: [], total: 0, truncated: false};
      }
      if (url.includes('path=cover.png')) {
        return {kind: 'image', name: 'cover.png', path: '/work/cover.png', dir: '/work', size: 1200, raw_url: '/api/raw/cover.png', download_url: '/api/raw/cover.png?download=1'};
      }
      if (url.includes('path=doc.pdf')) {
        return {kind: 'pdf', name: 'doc.pdf', path: '/work/doc.pdf', dir: '/work', size: 2048, raw_url: '/api/raw/doc.pdf', download_url: '/api/raw/doc.pdf?download=1'};
      }
      if (url.includes('path=blob.bin')) {
        return {kind: 'binary', name: 'blob.bin', path: '/work/blob.bin', dir: '/work', size: 512, download_url: '/api/raw/blob.bin?download=1'};
      }
      return null;
    },
  });

  const copyBtn = h.getEl('file-preview-copy-content');
  assert.equal(copyBtn.hidden, true, 'hidden initially before any file opens');

  // 1) Text (.json) file shows button and copies exact multi-line content WITHOUT line numbers
  await h.scope.openFilePreview('v2rayN-mac-jp-antigravity-8443.json');
  assert.equal(copyBtn.hidden, false);
  assert.equal(copyBtn.textContent, '复制全文');
  const ev = copyBtn.dispatch('click');
  assert.equal(ev.propagationStopped, true);
  await flushMicrotasks();
  assert.equal(copied.length, 1);
  assert.equal(copied[0], jsonContent);
  assert.equal(copyBtn.textContent, '已复制全文');
  assert.equal(copyBtn.dataset.copiedState, 'ok');

  // 2) Markdown (.md) file shows button (resets prior copied state) and copies raw Markdown source
  await h.scope.openFilePreview('guide.md');
  assert.equal(copyBtn.hidden, false);
  assert.equal(copyBtn.textContent, '复制全文');
  assert.equal(copyBtn.dataset.copiedState, undefined);
  copyBtn.dispatch('click');
  await flushMicrotasks();
  assert.equal(copied.length, 2);
  assert.equal(copied[1], mdContent);
  assert.equal(copyBtn.textContent, '已复制全文');
  assert.equal(copyBtn.dataset.copiedState, 'ok');

  // 3) Truncated text file fetches raw_url on click, copies full untruncated text, and caches _fullContent
  await h.scope.openFilePreview('large.json');
  assert.equal(copyBtn.hidden, false);
  const rawFetchesBefore = h.fetchCalls.filter(u => u === largeRawUrl).length;
  assert.equal(rawFetchesBefore, 0);
  copyBtn.dispatch('click');
  await flushMicrotasks();
  assert.equal(h.fetchCalls.filter(u => u === largeRawUrl).length, 1);
  assert.equal(copied[2], fullLargeText);
  assert.equal(copyBtn.textContent, '已复制全文');
  assert.equal(copyBtn.dataset.copiedState, 'ok');
  assert.equal(copyBtn.disabled, false);

  // Second click hits cached _fullContent with ZERO extra raw_url fetches
  copyBtn.dispatch('click');
  await flushMicrotasks();
  assert.equal(h.fetchCalls.filter(u => u === largeRawUrl).length, 1, 'second click must use cached _fullContent');
  assert.equal(copied[3], fullLargeText);

  // 3b) Safari gesture-expiry fallback: async copy fails -> shows 点此完成复制 -> next tap succeeds synchronously from cache
  await h.scope.openFilePreview('large.json');
  failCopyOnce = true;
  copyBtn.dispatch('click');
  await flushMicrotasks();
  assert.equal(h.fetchCalls.filter(u => u === largeRawUrl).length, 2);
  assert.equal(copyBtn.disabled, false);
  assert.equal(copyBtn.textContent, '点此完成复制');
  assert.equal(copyBtn.dataset.copiedState, undefined);
  copyBtn.dispatch('click');
  await flushMicrotasks();
  assert.equal(h.fetchCalls.filter(u => u === largeRawUrl).length, 2, 'tap-to-finish uses cached _fullContent');
  assert.equal(copied[4], fullLargeText);
  assert.equal(copyBtn.textContent, '已复制全文');
  assert.equal(copyBtn.dataset.copiedState, 'ok');

  // 3c) Truncated payload without raw_url falls back to download_url
  await h.scope.openFilePreview('legacy-large.json');
  copyBtn.dispatch('click');
  await flushMicrotasks();
  assert.equal(h.fetchCalls.filter(u => u === `${largeRawUrl}&download=1`).length, 1);
  assert.equal(copied[5], fullLargeText);
  assert.equal(copyBtn.textContent, '已复制全文');
  assert.equal(copyBtn.dataset.copiedState, 'ok');

  // 3d) Truncated fetch failure shows error state and re-enables button
  await h.scope.openFilePreview('broken-large.txt');
  copyBtn.dispatch('click');
  await flushMicrotasks();
  assert.equal(copyBtn.disabled, false);
  assert.equal(copyBtn.textContent, '复制失败');
  assert.equal(copyBtn.dataset.copiedState, 'err');

  // 4) Non-text kinds (directory, image, pdf, binary) + error + close keep button hidden
  for (const nonTextRef of ['shots', 'cover.png', 'doc.pdf', 'blob.bin']) {
    await h.scope.openFilePreview(nonTextRef);
    assert.equal(copyBtn.hidden, true, `copy full content must be hidden for ${nonTextRef}`);
  }
  await h.scope.openFilePreview('missing-file.txt');
  assert.equal(copyBtn.hidden, true, 'copy full content must stay hidden on preview error');

  await h.scope.openFilePreview('guide.md');
  assert.equal(copyBtn.hidden, false);
  h.scope.closeFilePreview(true);
  assert.equal(copyBtn.hidden, true, 'closeFilePreview must hide and reset copy button');
  clearTimeout(copyBtn.resetTimer);
});

test('isStaleFollowup suppresses superseded old followup banners and stops never use red .error class', () => {
  const controls = new Map();
  const makeCtrl = () => {
    const classes = new Set();
    return {
      children: [], dataset: {}, className: '', textContent: '', value: '', title: '', hidden: false, disabled: false, checked: false,
      classList: {
        classes,
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        toggle(c, on) { if (on === undefined ? !classes.has(c) : on) classes.add(c); else classes.delete(c); },
        contains(c) { return classes.has(c); },
      },
      append(...cs) { this.children.push(...cs); },
      replaceChildren(...cs) { this.children = cs; },
      addEventListener() {}, setAttribute() {},
    };
  };
  const task = {
    session_id: TASK_ID,
    native_session_id: TASK_ID,
    provider: 'antigravity',
    status: 'completed',
    prompt_at: 2000,
    last_activity_at: 2100,
  };
  const scope = {
    Option: function(t, v) { this.text = t; this.value = v; },
    AbortController, setTimeout, clearTimeout, Number, Math,
    location: {hostname: '127.0.0.1'},
    boardBase: '', selected: TASK_ID, draft: null, quote: null,
    tasks: [task],
    followup: {status: 'failed', stopped: true, error: '这条追问已在看板上停止，没有执行完', updated_at: 1000},
    busy: false, interruptBusy: false, pendingPhotos: [],
    antigravityStatus: {transport_mode: 'app', sidecar_connected: true}, transportSwitching: false,
    interruptNotice: '', chosenModel: '', chosenEffort: '', settingsSignature: '', modelCatalog: [],
    confirmationBySession: new Map(), optimisticBySession: new Map(), questionGroups: [],
    document: {createElement: makeCtrl, createTextNode: text => ({textContent: text})},
    hostIcon: () => makeCtrl(),
    $: id => { if (!controls.has(id)) controls.set(id, makeCtrl()); return controls.get(id); },
  };
  vm.createContext(scope);
  vm.runInContext(staleFollowupCode, scope);

  // 1) Old failed followup (updated_at=1000) superseded by newer turn (prompt_at=2000) -> suppressed!
  assert.equal(scope.isStaleFollowup(task, scope.followup), true);
  assert.equal(scope.antigravityStateText(task), '');
  scope.renderComposer(task);
  assert.equal(controls.get('followup-state').textContent, '');
  assert.equal(controls.get('followup-state').classList.contains('error'), false);

  // 2) Fresh manually-stopped followup (updated_at=2100) shows text WITHOUT red .error class!
  scope.followup = {status: 'failed', stopped: true, error: '这条追问已在看板上停止，没有执行完', updated_at: 2100};
  assert.equal(scope.isStaleFollowup(task, scope.followup), false);
  scope.renderComposer(task);
  assert.equal(controls.get('followup-state').textContent, '上次追问：这条追问已在看板上停止，没有执行完');
  assert.equal(controls.get('followup-state').classList.contains('error'), false);

  // 3) Fresh real error (stopped: false) DOES apply red .error class!
  scope.followup = {status: 'failed', stopped: false, error: 'Antigravity 投递失败', updated_at: 2100};
  scope.renderComposer(task);
  assert.equal(controls.get('followup-state').textContent, '上次追问：Antigravity 投递失败');
  assert.equal(controls.get('followup-state').classList.contains('error'), true);

  // 4) confirmation_pending is NEVER considered stale
  scope.followup = {status: 'completed', confirmation_pending: true, updated_at: 1000};
  assert.equal(scope.isStaleFollowup(task, scope.followup), false);
});

test('inline ~/ and ~ plus config/code extensions and chat local Markdown links open preview cleanly', () => {
  const h = createPreviewHarness();
  const opened = [];
  h.scope.openFilePreview = (ref, opts) => { opened.push([ref, opts]); };

  // formatFileUri supports file://~ and file://~/...#L1-L3
  assert.equal(h.scope.formatFileUri('file://~/v2rayN-jp-configs/a.json#L1-L3'), '~/v2rayN-jp-configs/a.json:1-3');
  assert.equal(h.scope.formatFileUri('file://~/'), '~/');
  assert.equal(h.scope.formatFileUri('file://~'), '~');
  assert.equal(h.scope.formatFileUri('file://~other/a.json'), null);

  const container = makeEl('div');
  const md = [
    '目录：`~/`、`~`；配置：`nginx.conf`、`Info.plist`、`settings.ini`、`app.cfg`、`build.xcconfig`、`doc.mdx`。',
    '敏感文件保持普通行内代码：`.env`、`cert.pem`、`priv.key`、`auth.p8`。',
    '链接：[配置](~/v2rayN-jp-configs/a.json)、[主目录](~/)、[说明](/Users/demo/notes.md)、[设计](../docs/spec.md)、[本地](./README.md)、[带行号](file://~/v2rayN-jp-configs/a.json#L1)。',
    '非本地链接：[外链](https://example.com/a.md)、[锚点](#top)、[接口](/api/sessions)、[资源](/assets/app.js)。',
    '<a class="attachment" href="./photo.png">附件</a>',
  ].join('\n\n');

  h.scope.renderMarkdown(container, md);

  // 1) Inline code refs include ~/, ~, and new config/code extensions, while sensitive extensions stay plain
  const codeRefs = container.querySelectorAll('code.file-code-ref');
  assert.deepEqual(
    codeRefs.map(c => c.textContent),
    ['~/', '~', 'nginx.conf', 'Info.plist', 'settings.ini', 'app.cfg', 'build.xcconfig', 'doc.mdx'],
  );
  assert.equal(h.scope.isDirectoryCodeRef('~/'), true);
  assert.equal(h.scope.isDirectoryCodeRef('~'), true);
  codeRefs[0].dispatch('click');
  codeRefs[1].dispatch('keydown', {key: 'Enter'});
  codeRefs[2].dispatch('click');
  assert.deepEqual(opened.slice(0, 3).map(x => x[0]), ['~/', '~', 'nginx.conf']);

  const plainCodes = container.querySelectorAll('code').filter(c => !c.classList.contains('file-code-ref'));
  for (const sensitive of ['.env', 'cert.pem', 'priv.key', 'auth.p8']) {
    assert.ok(plainCodes.some(c => c.textContent === sensitive), `expected plain <code> for ${sensitive}`);
  }

  // 2) file://~/... link binds via data-file-uri
  const fileUriLinks = container.querySelectorAll('a[data-file-uri]');
  assert.equal(fileUriLinks.length, 1);
  fileUriLinks[0].dispatch('click');
  assert.equal(opened[3][0], 'file://~/v2rayN-jp-configs/a.json#L1');

  // 3) Chat local Markdown links without file:// intercept click via data-preview-rel
  const relLinks = container.querySelectorAll('a[data-preview-rel]');
  assert.deepEqual(
    relLinks.map(a => a.getAttribute('data-preview-rel')),
    ['~/v2rayN-jp-configs/a.json', '~/', '/Users/demo/notes.md', '../docs/spec.md', './README.md'],
  );
  for (const link of relLinks) {
    const ev = link.dispatch('click');
    assert.equal(ev.defaultPrevented, true, `local link ${link.getAttribute('data-preview-rel')} must preventDefault`);
  }
  assert.deepEqual(
    opened.slice(4, 9).map(x => x[0]),
    ['~/v2rayN-jp-configs/a.json', '~/', '/Users/demo/notes.md', '../docs/spec.md', './README.md'],
  );
  assert.equal(opened[4][1].push, undefined);
  assert.equal(opened[4][1].sessionId, TASK_ID);

  // 4) External https://, #anchor, /api/, /assets/, and a.attachment are NOT intercepted as data-preview-rel
  const allLinks = container.querySelectorAll('a');
  const extLink = allLinks.find(a => a.getAttribute('href') === 'https://example.com/a.md');
  assert.ok(extLink);
  assert.equal(extLink.getAttribute('data-preview-rel'), null);
  assert.equal(extLink.target, '_blank');

  for (const ignoredHref of ['#top', '/api/sessions', '/assets/app.js']) {
    const a = allLinks.find(el => el.getAttribute('href') === ignoredHref);
    assert.ok(a, `missing link ${ignoredHref}`);
    assert.equal(a.getAttribute('data-preview-rel'), null);
  }

  const attLink = allLinks.find(a => a.classList.contains('attachment'));
  assert.ok(attLink);
  assert.equal(attLink.getAttribute('data-preview-rel'), null);
  assert.equal(attLink.classList.contains('file-ref'), false);
});

test('directory preview renders upward parent_dir row (including empty subfolders) and stops cleanly at ~/', async () => {
  const h = createPreviewHarness({
    fetchMap: url => {
      if (url.includes('path=%2FUsers%2Fdemo%2Fv2rayN-jp-configs%2Fempty')) {
        return {
          kind: 'directory',
          name: 'empty',
          path: '/Users/demo/v2rayN-jp-configs/empty',
          dir: '/Users/demo/v2rayN-jp-configs/empty',
          parent_dir: '/Users/demo/v2rayN-jp-configs',
          entries: [],
          total: 0,
          truncated: false,
        };
      }
      if (url.includes('path=%2FUsers%2Fdemo%2Fv2rayN-jp-configs')) {
        return {
          kind: 'directory',
          name: 'v2rayN-jp-configs',
          path: '/Users/demo/v2rayN-jp-configs',
          dir: '/Users/demo/v2rayN-jp-configs',
          parent_dir: '/Users/demo',
          entries: [
            {name: 'v3.json', path: '/Users/demo/v2rayN-jp-configs/v3.json', is_dir: false, size: 128, is_image: false, raw_url: null},
          ],
          total: 1,
          truncated: false,
        };
      }
      if (url.includes('path=%2FUsers%2Fdemo')) {
        return {
          kind: 'directory',
          name: 'demo',
          path: '/Users/demo',
          dir: '/Users/demo',
          parent_dir: null,
          entries: [
            {name: 'v2rayN-jp-configs', path: '/Users/demo/v2rayN-jp-configs', is_dir: true, size: 0, is_image: false, raw_url: null},
          ],
          total: 1,
          truncated: false,
        };
      }
      return null;
    },
  });

  const body = h.getEl('file-preview-body');

  // 1) Empty subfolder still renders .preview-dir-parent row above empty notice
  await h.scope.openFilePreview('/Users/demo/v2rayN-jp-configs/empty');
  const emptyParentRow = body.querySelector('.preview-dir-row.preview-dir-parent');
  assert.ok(emptyParentRow, 'empty subfolder must still show parent directory row');
  assert.equal(emptyParentRow.querySelector('.preview-dir-name').textContent, '..（返回上级目录）');
  assert.equal(emptyParentRow.querySelector('.preview-dir-meta').textContent, '/Users/demo/v2rayN-jp-configs');
  assert.ok(body.querySelector('.preview-loading')?.textContent.includes('这个文件夹是空的'));

  // 2) Clicking parent row navigates up to /Users/demo/v2rayN-jp-configs with push:true
  emptyParentRow.dispatch('click');
  await flushMicrotasks();
  assert.equal(h.getEl('file-preview-title').textContent, '📁 v2rayN-jp-configs');
  const rows = body.querySelectorAll('.preview-dir-row');
  assert.equal(rows.length, 2);
  assert.equal(rows[0].classList.contains('preview-dir-parent'), true);
  assert.equal(rows[0].querySelector('.preview-dir-meta').textContent, '/Users/demo');
  assert.equal(rows[1].querySelector('.preview-dir-name').textContent, 'v3.json');

  // 3) Clicking parent row again navigates up to ~/ (/Users/demo) where parent_dir=null stops cleanly
  rows[0].dispatch('click');
  await flushMicrotasks();
  assert.equal(h.getEl('file-preview-title').textContent, '📁 demo');
  assert.equal(body.querySelector('.preview-dir-parent'), null, 'home root with parent_dir=null must not show parent row');
  assert.equal(body.querySelectorAll('.preview-dir-row').length, 1);

  // Header back button pops stack cleanly back to v2rayN-jp-configs
  h.getEl('file-preview-back').dispatch('click');
  await flushMicrotasks();
  assert.equal(h.getEl('file-preview-title').textContent, '📁 v2rayN-jp-configs');
});

test('pptx preview renders slides, navigation, notes toggle, scroll mode, and copy content', async () => {
  const pptPayload = {
    kind: 'pptx',
    name: '2027共创方案.pptx',
    path: '/Users/demo/Desktop/2027共创方案.pptx',
    dir: '/Users/demo/Desktop',
    size: 245760,
    width: 1280,
    height: 720,
    total_slides: 2,
    truncated: false,
    content: '--- Slide 1: 序章 ---\n核心标题\n\n--- Slide 2: 数据表 ---\n品牌 | 目标',
    download_url: '/api/sessions/t/file-raw?path=2027.pptx&download=1',
    media: {'ppt/media/logo.png': 'data:image/png;base64,AAAA'},
    slides: [
      {
        index: 1,
        title: '序章',
        bg: {type: 'solid', color: '#11131A'},
        notes: '第一页演讲者备注',
        items: [
          {
            k: 'shape', x: 80, y: 60, w: 600, h: 120, g: 'roundRect', rad: 16,
            fill: {type: 'solid', color: '#FD438E'},
            tx: {v: 'ctr', pad: [8, 12, 8, 12], wrap: true, p: [{a: 'ctr', r: [{t: '核心标题', sz: 32, b: 1, c: '#FFFFFF', hl: '#FFFF00'}]}]},
          },
          {k: 'image', x: 80, y: 220, w: 120, h: 80, media: 'ppt/media/logo.png'},
        ],
      },
      {
        index: 2,
        title: '数据表',
        bg: {type: 'solid', color: '#FFFFFF'},
        items: [
          {
            k: 'table', x: 60, y: 80, w: 800, h: 200, cols: [400, 400],
            rows: [{h: 60, c: [{bg: '#152CA7', tx: {v: 'ctr', pad: [4, 6, 4, 6], wrap: true, p: [{r: [{t: '品牌', sz: 16, c: '#FFFFFF'}]}]}}]}],
          },
        ],
      },
    ],
  };
  const h = createPreviewHarness({
    fetchMap: () => pptPayload,
  });

  await h.scope.openFilePreview('file:///Users/demo/Desktop/2027共创方案.pptx');
  const body = h.getEl('file-preview-body');
  assert.equal(h.getEl('file-preview-title').textContent, '2027共创方案.pptx');
  assert.equal(h.getEl('file-preview-copy-content').hidden, false);

  // Renders single-slide stage with slide 1 shape, highlight, and embedded image
  const stage = body.querySelector('.preview-ppt-stage');
  assert.ok(stage, 'expected single-slide stage');
  assert.equal(stage.querySelectorAll('.preview-ppt-shape').length, 1);
  assert.equal(stage.querySelectorAll('.preview-ppt-img').length, 1);
  assert.equal(stage.querySelector('.preview-ppt-run').textContent, '核心标题');
  assert.equal(stage.querySelector('.preview-ppt-run').style.backgroundColor, '#FFFF00');

  // Notes toggle reveals speaker notes for Slide 1
  const notesBox = body.querySelector('.preview-ppt-notes');
  assert.equal(notesBox.hidden, true);
  const notesBtn = body.querySelector('.preview-ppt-notes-toggle');
  assert.ok(notesBtn);
  notesBtn.dispatch('click');
  assert.equal(notesBox.hidden, false);
  assert.ok(notesBox.querySelector('.preview-ppt-notes-body').textContent.includes('第一页演讲者备注'));

  // Next button advances to Slide 2 (table slide)
  const navBtns = body.querySelectorAll('.preview-ppt-nav-btn');
  assert.equal(navBtns.length, 2);
  navBtns[1].dispatch('click');
  assert.equal(stage.querySelectorAll('.preview-ppt-table').length, 1);
  assert.equal(stage.querySelector('.preview-ppt-td').style.backgroundColor, '#152CA7');

  // Switching to continuous scroll mode renders both slides
  const tabs = body.querySelectorAll('.preview-html-tab');
  tabs[1].dispatch('click');
  const scrollWrap = body.querySelector('.preview-ppt-scroll');
  assert.equal(scrollWrap.hidden, false);
  assert.equal(scrollWrap.querySelectorAll('.preview-ppt-scroll-card').length, 2);
});

test('html preview bridges nested subdoc iframe switches and relative link navigation', async () => {
  const fetchedUrls = [];
  const h = createPreviewHarness({
    fetchMap: (url) => {
      fetchedUrls.push(url);
      if (url.includes('index.html')) {
        return {
          kind: 'html',
          name: 'index.html',
          path: '/Users/demo/repo/.ui-audit/holdings-demos/index.html',
          dir: '/Users/demo/repo/.ui-audit/holdings-demos',
          size: 2355,
          content: '<html><body><iframe src="demo-a.html"></iframe></body></html>',
          bundled_html: '<html><body><iframe data-tower-src="demo-a.html" srcdoc="<h1>A</h1>"></iframe></body></html>',
        };
      }
      if (url.includes('demo-b.html')) {
        return {
          kind: 'html',
          name: 'demo-b.html',
          path: '/Users/demo/repo/.ui-audit/holdings-demos/demo-b.html',
          dir: '/Users/demo/repo/.ui-audit/holdings-demos',
          size: 448,
          content: '<html><body><h1>B</h1></body></html>',
          bundled_html: '<html><body><style>body{color:red}</style><h1>B</h1></body></html>',
        };
      }
      return null;
    },
  });

  const handlers = new Map();
  const posted = [];
  const fakeWin = {postMessage(msg) { posted.push(msg); }};
  h.scope.window = {
    addEventListener: (type, listener) => handlers.set(type, listener),
    removeEventListener: type => handlers.delete(type),
  };
  const origCreate = h.scope.document.createElement;
  h.scope.document.createElement = tag => {
    const el = origCreate(tag);
    if (tag === 'iframe') el.contentWindow = fakeWin;
    return el;
  };

  await h.scope.openFilePreview('.ui-audit/holdings-demos/index.html');
  const body = h.getEl('file-preview-body');
  const frame = body.querySelector('iframe.preview-html-frame');
  assert.ok(frame, 'expected preview iframe');
  const receive = handlers.get('message');
  assert.ok(typeof receive === 'function', 'expected message handler');

  // 1) Dynamic iframe subdoc request fetches bundled_html with base dir and caches replies.
  await receive({
    source: fakeWin,
    data: {type: 'tower-preview-subdoc', reqId: 7, path: 'demo-b.html'},
  });
  await flushMicrotasks();
  const reply = posted.find(m => m.type === 'tower-preview-subdoc-reply' && m.reqId === 7);
  assert.ok(reply, 'expected tower-preview-subdoc-reply');
  assert.ok(reply.html.includes('<h1>B</h1>'));
  assert.ok(fetchedUrls.some(u => u.includes('demo-b.html') && u.includes('base=')));

  // Second request for the same subdoc hits cache (no duplicate network fetch).
  const fetchCountBefore = fetchedUrls.length;
  await receive({
    source: fakeWin,
    data: {type: 'tower-preview-subdoc', reqId: 8, path: 'demo-b.html'},
  });
  await flushMicrotasks();
  assert.equal(fetchedUrls.length, fetchCountBefore);
  assert.ok(posted.some(m => m.type === 'tower-preview-subdoc-reply' && m.reqId === 8 && m.html.includes('<h1>B</h1>')));

  // 2) Relative link click inside preview navigates inside modal with Back stack preserved.
  await receive({
    source: fakeWin,
    data: {type: 'tower-preview-navigate', path: 'demo-b.html'},
  });
  await flushMicrotasks();
  assert.equal(h.getEl('file-preview-title').textContent, 'demo-b.html');
  assert.equal(h.getEl('file-preview-back').hidden, false);
});
