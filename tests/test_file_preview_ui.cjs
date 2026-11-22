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

function createPreviewHarness({fetchMap = {}, tatai = undefined, urlApi = URL} = {}) {
  const hist = makeHistory('/?task=' + TASK_ID, {sbNav: 'detail', fromList: true, taskId: TASK_ID});
  const controls = new Map();
  const docListeners = new Map();
  const fetchCalls = [];
  const copied = [];
  const createdElements = [];

  const getEl = id => {
    if (!controls.has(id)) {
      const el = makeEl('div', {id});
      if (['lightbox', 'file-preview-modal', 'new-task-modal', 'settings-panel', 'folder-trust-wrap', 'file-preview-download'].includes(id)) {
        el.hidden = true;
      }
      controls.set(id, el);
    }
    return controls.get(id);
  };

  for (const id of [
    'shell', 'list', 'messages', 'lightbox', 'lightbox-image', 'lightbox-close',
    'file-preview-modal', 'file-preview-title', 'file-preview-path', 'file-preview-body',
    'file-preview-back', 'file-preview-close', 'file-preview-copy', 'file-preview-download',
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
    copyText: async text => { copied.push(text); return true; },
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
