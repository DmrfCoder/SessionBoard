const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

const markedSrc = fs.readFileSync('assets/vendor/marked.umd.js', 'utf8');
const srcIndexHtml = fs.readFileSync('web/src/index.html', 'utf8');
const detailCss = fs.readFileSync('web/src/styles/detail.css', 'utf8');
const mobileCss = fs.readFileSync('web/src/styles/mobile.css', 'utf8');
const controlsCss = fs.readFileSync('web/src/styles/controls.css', 'utf8');

const bundleCode = legacy(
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

function makeText(text) {
  return {
    tagName: '#TEXT',
    nodeType: 3,
    parentNode: null,
    _text: text,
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

function makeEl(tag, {id = ''} = {}) {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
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
    src: '',
    currentSrc: '',
    alt: '',
    target: '',
    rel: '',
    type: '',
    loading: '',
    decoding: '',
    hidden: false,
    disabled: false,
    checked: false,
    tabIndex: 0,
    listeners,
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
    hasAttribute(name) { return attrs.has(name); },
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
      if (!ref) {
        this.children.push(item);
        return item;
      }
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
      for (const fn of [...(listeners.get(type) || [])]) fn(ev);
      return ev;
    },
    focus() { el.focused = true; },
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
  return [...root.children];
}

function createFakeDOMPurify() {
  const hooks = new Map();
  return {
    addHook(name, fn) {
      if (!hooks.has(name)) hooks.set(name, []);
      hooks.get(name).push(fn);
    },
    removeHook(name) { hooks.delete(name); },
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

const TASK_ID = '342fc12a-eab2-5916-8296-fc15724443f6';

function createHarness({imageHandler = null, fetchMap = {}} = {}) {
  const controls = new Map();
  const docListeners = new Map();
  const imageCalls = [];
  const histEntries = [{state: {sbNav: 'detail', fromList: true, taskId: TASK_ID}, url: '/?task=' + TASK_ID}];
  let histIndex = 0;

  const getEl = id => {
    if (!controls.has(id)) {
      const tag = id === 'lightbox-image' ? 'img' : (id === 'lightbox-prev' || id === 'lightbox-next' || id === 'lightbox-close' ? 'button' : 'div');
      const el = makeEl(tag, {id});
      if (['lightbox', 'lightbox-prev', 'lightbox-next', 'lightbox-caption', 'file-preview-modal', 'new-task-modal', 'settings-panel', 'file-preview-download'].includes(id)) {
        el.hidden = true;
      }
      controls.set(id, el);
    }
    return controls.get(id);
  };

  for (const id of [
    'shell', 'list', 'messages',
    'lightbox', 'lightbox-image', 'lightbox-close', 'lightbox-prev', 'lightbox-next', 'lightbox-caption',
    'file-preview-modal', 'file-preview-title', 'file-preview-path', 'file-preview-body',
    'file-preview-back', 'file-preview-close', 'file-preview-copy', 'file-preview-download',
    'new-task-modal', 'settings-panel', 'settings-toggle',
  ]) {
    getEl(id);
  }

  const history = {
    get length() { return histEntries.length; },
    get state() { return histEntries[histIndex]?.state ?? null; },
    pushState(state, _title, url) {
      histEntries.length = histIndex + 1;
      histEntries.push({state: state == null ? null : structuredClone(state), url: String(url)});
      histIndex = histEntries.length - 1;
    },
    replaceState(state, _title, url) {
      histEntries[histIndex] = {state: state == null ? null : structuredClone(state), url: String(url)};
    },
    back() {
      if (histIndex > 0) histIndex--;
    },
  };

  const scope = {
    URL, URLSearchParams, Blob, Map, Set, Array, Object, Number, String, JSON, Date, Math, Promise, Error, RegExp,
    AbortController, setTimeout, clearTimeout,
    marked,
    DOMPurify: createFakeDOMPurify(),
    boardBase: '',
    location: {pathname: '/', search: '?task=' + TASK_ID, hostname: '127.0.0.1'},
    history,
    selected: TASK_ID,
    draft: null,
    tasks: [{session_id: TASK_ID, native_session_id: TASK_ID, provider: 'claude', status: 'completed'}],
    hostFilter: 'all',
    listSignature: '',
    idPattern: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
    $: getEl,
    document: {
      createElement: tag => makeEl(tag),
      createTextNode: text => makeText(text),
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    matchMedia: () => ({matches: true}),
    copyText: async () => true,
    closeSettings: () => { getEl('settings-panel').hidden = true; },
    select(id) { scope.selected = id; },
    refresh() {},
    saveListScroll() {},
    markRead() {},
    startDraft() {},
    Tatai: {
      net: {
        transport: {name: imageHandler ? 'relay' : 'direct'},
        async request(url) {
          const entry = typeof fetchMap === 'function' ? fetchMap(url) : fetchMap[url];
          if (!entry) return {ok: false, status: 404, text: async () => JSON.stringify({error: 'not found'})};
          return {
            ok: true,
            status: 200,
            text: async () => JSON.stringify(entry),
          };
        },
        image(url, apply) {
          imageCalls.push(url);
          if (imageHandler) return imageHandler(url, apply);
          apply(url);
          return Promise.resolve(url);
        },
      },
    },
  };

  vm.createContext(scope);
  vm.runInContext(bundleCode, scope);

  const dispatchDoc = (type, event = {}) => {
    const ev = {
      defaultPrevented: false,
      propagationStopped: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() { this.propagationStopped = true; },
      ...event,
    };
    for (const fn of docListeners.get(type) || []) fn(ev);
    return ev;
  };

  return {scope, getEl, imageCalls, dispatchDoc};
}

test('HTML markup and CSS define multi-image lightbox controls and responsive inline code image styles', () => {
  assert.match(srcIndexHtml, /id="lightbox-prev"/);
  assert.match(srcIndexHtml, /id="lightbox-next"/);
  assert.match(srcIndexHtml, /id="lightbox-caption"/);
  assert.match(detailCss, /\.inline-code-image-card/);
  assert.match(detailCss, /\.inline-code-image-thumb/);
  assert.match(mobileCss, /\.inline-code-image-card/);
  assert.match(mobileCss, /\.inline-code-image-thumb/);
  assert.match(controlsCss, /\.lightbox-nav/);
  assert.match(controlsCss, /\.lightbox-caption/);
});

test('previewableCodeRef accepts relative directory paths ending with / while rejecting noisy dot/non-file paths', () => {
  const h = createHarness();
  for (const goodDir of [
    'research/2026-11-25/eat-me-tab-demo/shots/',
    'shots/',
    'docs/截图/',
    'a_b-1/c.2/',
  ]) {
    assert.equal(h.scope.previewableCodeRef(goodDir), goodDir, `expected directory ref accepted: ${goodDir}`);
    assert.equal(h.scope.isDirectoryCodeRef(goodDir), true, `expected isDirectoryCodeRef true: ${goodDir}`);
  }
  for (const bad of [
    './',
    '../',
    'a/',
    '/',
    '//',
    'foo/../bar/',
    'node.js/',
    'npm test',
    'node.js',
    'next.js',
    'vue.js',
    'react.js',
    'three.js',
    'web.dev',
    '--safe-mode',
    'foo()',
    '@scope/pkg',
    '@scope/pkg/',
    'https://example.com/a.md',
    'https://example.com/shots/',
  ]) {
    assert.equal(h.scope.previewableCodeRef(bad), null, `expected rejected: ${bad}`);
  }
  assert.equal(h.scope.isPreviewableImageRef('d01-chef-me.png'), true);
  assert.equal(h.scope.isPreviewableImageRef('research/shots/01.WEBP'), true);
  assert.equal(h.scope.isPreviewableImageRef('README.md'), false);
});

test('Markdown directory hint + image table renders inline thumbnails, preserves code.file-code-ref captions, retries bare fallback, and supports multi-image swipeable lightbox', () => {
  const h = createHarness();
  const opened = [];
  h.scope.openFilePreview = (ref, opts) => { opened.push([ref, opts]); };

  const messages = h.getEl('messages');
  const msg = makeEl('section');
  msg.className = 'message assistant';
  const bubble = makeEl('div');
  bubble.className = 'bubble markdown';
  msg.append(bubble);
  messages.append(msg);

  const md = [
    '图都在 `research/2026-11-25/eat-me-tab-demo/shots/`：',
    '',
    '| 图 | 内容 |',
    '|---|---|',
    '| `d01-chef-me.png` | 主厨「我」页首屏 |',
    '| `d02-chef-me-scrolled.png` | 往下滑：亲友团 |',
    '| `missing.png` | 不存在的示意文件名 |',
  ].join('\n');

  h.scope.renderMarkdown(bubble, md, [], {sessionId: TASK_ID});

  // 1) All 4 code spans keep code.file-code-ref and original textContent
  const codeRefs = bubble.querySelectorAll('code.file-code-ref');
  assert.deepEqual(
    codeRefs.map(c => c.textContent),
    [
      'research/2026-11-25/eat-me-tab-demo/shots/',
      'd01-chef-me.png',
      'd02-chef-me-scrolled.png',
      'missing.png',
    ],
  );

  // Clicking the relative directory code span opens folder preview
  codeRefs[0].dispatch('click');
  assert.equal(opened[0][0], 'research/2026-11-25/eat-me-tab-demo/shots/');
  assert.equal(opened[0][1].sessionId, TASK_ID);

  // 2) Image code spans are wrapped inside .inline-code-image-card with <img class="inline-code-image-thumb">
  const cards = bubble.querySelectorAll('span.inline-code-image-card');
  assert.equal(cards.length, 3);
  const thumbs = bubble.querySelectorAll('img.inline-code-image-thumb');
  assert.equal(thumbs.length, 3);

  const expectedD01 = `/api/sessions/${TASK_ID}/file-raw?path=${encodeURIComponent('research/2026-11-25/eat-me-tab-demo/shots/d01-chef-me.png')}`;
  const expectedD02 = `/api/sessions/${TASK_ID}/file-raw?path=${encodeURIComponent('research/2026-11-25/eat-me-tab-demo/shots/d02-chef-me-scrolled.png')}`;
  const expectedMissingHint = `/api/sessions/${TASK_ID}/file-raw?path=${encodeURIComponent('research/2026-11-25/eat-me-tab-demo/shots/missing.png')}`;
  const expectedMissingBare = `/api/sessions/${TASK_ID}/file-raw?path=${encodeURIComponent('missing.png')}`;

  assert.equal(thumbs[0].getAttribute('src'), expectedD01);
  assert.equal(thumbs[0].alt, 'd01-chef-me.png');
  assert.equal(thumbs[0].decoding, 'async');
  assert.equal(thumbs[1].getAttribute('src'), expectedD02);
  assert.equal(thumbs[2].getAttribute('src'), expectedMissingHint);

  // Clicking d01's <code> caption opens file preview using the hinted effectiveRef
  codeRefs[1].dispatch('click');
  assert.equal(opened[1][0], 'research/2026-11-25/eat-me-tab-demo/shots/d01-chef-me.png');
  assert.equal(opened[1][1].sessionId, TASK_ID);

  // 3) missing.png fails primary -> retries bare missing.png -> fails again -> removes <img> and marks .is-fallback
  thumbs[2].dispatch('error');
  assert.equal(thumbs[2].getAttribute('src'), expectedMissingBare, 'first error retries bare filename');
  assert.equal(cards[2].classList.contains('is-fallback'), false);

  thumbs[2].dispatch('error');
  assert.equal(cards[2].classList.contains('is-fallback'), true, 'second error marks card as fallback');
  assert.equal(cards[2].querySelector('img'), null, 'broken <img> removed cleanly');
  assert.equal(cards[2].querySelector('code.file-code-ref').textContent, 'missing.png');

  // Clicking missing.png's <code> caption now uses fallback bare ref
  codeRefs[3].dispatch('click');
  assert.equal(opened[2][0], 'missing.png');
  assert.equal(opened[2][1].sessionId, TASK_ID);

  // 4) Clicking d01 thumbnail opens multi-image Lightbox with ONLY the 2 loaded screenshots
  const clickEv = h.dispatchDoc('click', {target: thumbs[0]});
  assert.equal(clickEv.defaultPrevented, true);
  assert.equal(h.getEl('lightbox').hidden, false);
  assert.equal(h.getEl('lightbox-image').src, expectedD01);
  assert.equal(h.getEl('lightbox-prev').hidden, false);
  assert.equal(h.getEl('lightbox-next').hidden, false);
  assert.equal(h.getEl('lightbox-caption').hidden, false);
  assert.equal(h.getEl('lightbox-caption').textContent, '1 / 2 · d01-chef-me.png');

  // Clicking next button advances to 2 / 2
  h.getEl('lightbox-next').dispatch('click');
  assert.equal(h.getEl('lightbox-image').src, expectedD02);
  assert.equal(h.getEl('lightbox-caption').textContent, '2 / 2 · d02-chef-me-scrolled.png');

  // ArrowRight wraps back to 1 / 2; ArrowLeft wraps to 2 / 2
  h.dispatchDoc('keydown', {key: 'ArrowRight'});
  assert.equal(h.getEl('lightbox-image').src, expectedD01);
  assert.equal(h.getEl('lightbox-caption').textContent, '1 / 2 · d01-chef-me.png');

  h.dispatchDoc('keydown', {key: 'ArrowLeft'});
  assert.equal(h.getEl('lightbox-image').src, expectedD02);
  assert.equal(h.getEl('lightbox-caption').textContent, '2 / 2 · d02-chef-me-scrolled.png');

  // Mobile horizontal swipe right goes back (2 -> 1); swipe left advances (1 -> 2); edges clamp without wrapping
  h.getEl('lightbox').dispatch('touchstart', {touches: [{clientX: 120, clientY: 300}]});
  h.getEl('lightbox').dispatch('touchend', {changedTouches: [{clientX: 210, clientY: 304}]});
  assert.equal(h.getEl('lightbox-image').src, expectedD01);

  h.getEl('lightbox').dispatch('touchstart', {touches: [{clientX: 240, clientY: 300}]});
  h.getEl('lightbox').dispatch('touchend', {changedTouches: [{clientX: 150, clientY: 305}]});
  assert.equal(h.getEl('lightbox-image').src, expectedD02);

  // At last photo (2 / 2), swiping left again stays clamped at 2 / 2
  h.getEl('lightbox').dispatch('touchstart', {touches: [{clientX: 240, clientY: 300}]});
  h.getEl('lightbox').dispatch('touchend', {changedTouches: [{clientX: 140, clientY: 302}]});
  assert.equal(h.getEl('lightbox-image').src, expectedD02);

  // When zoomed (.actual), swipe must NOT step to next image
  h.getEl('lightbox').classList.add('actual');
  h.getEl('lightbox').dispatch('touchstart', {touches: [{clientX: 240, clientY: 300}]});
  h.getEl('lightbox').dispatch('touchend', {changedTouches: [{clientX: 140, clientY: 300}]});
  assert.equal(h.getEl('lightbox-image').src, expectedD02);
  h.getEl('lightbox').classList.remove('actual');

  // Closing lightbox resets controls and caption
  h.getEl('lightbox-close').dispatch('click');
  assert.equal(h.getEl('lightbox').hidden, true);
  assert.equal(h.getEl('lightbox-prev').hidden, true);
  assert.equal(h.getEl('lightbox-next').hidden, true);
  assert.equal(h.getEl('lightbox-caption').hidden, true);
});

test('Relay transport singleton broken blob URL still falls back cleanly when both primary and bare image fail', async () => {
  const brokenBlob = 'blob:relay-broken-singleton';
  const h = createHarness({
    imageHandler: (url, apply) => {
      apply(brokenBlob);
      return Promise.resolve(brokenBlob);
    },
  });

  const bubble = makeEl('div');
  h.scope.renderMarkdown(bubble, '目录 `shots/` 中的 `nope.png`', [], {sessionId: TASK_ID});

  const card = bubble.querySelector('span.inline-code-image-card');
  const img = card.querySelector('img.inline-code-image-thumb');
  assert.ok(card && img);

  // Primary fails -> retries bare -> gets identical brokenBlob -> immediately falls back without waiting for second error!
  img.dispatch('error');
  assert.equal(card.classList.contains('is-fallback'), true);
  assert.equal(card.querySelector('img'), null);
  assert.equal(card.querySelector('code.file-code-ref').textContent, 'nope.png');
});

test('Directory file preview gallery passes all folder images to swipeable Lightbox', async () => {
  const dirPath = '/Users/demo/repo/shots';
  const img1 = `/api/sessions/${TASK_ID}/file-raw?path=${encodeURIComponent(dirPath + '/01.png')}`;
  const img2 = `/api/sessions/${TASK_ID}/file-raw?path=${encodeURIComponent(dirPath + '/02.png')}`;
  const h = createHarness({
    fetchMap: url => {
      if (url.includes('shots')) {
        return {
          kind: 'directory',
          name: 'shots',
          path: dirPath,
          dir: dirPath,
          entries: [
            {name: '01.png', path: dirPath + '/01.png', is_dir: false, size: 100, is_image: true, raw_url: img1},
            {name: '02.png', path: dirPath + '/02.png', is_dir: false, size: 200, is_image: true, raw_url: img2},
          ],
          total: 2,
          truncated: false,
        };
      }
      return null;
    },
  });

  await h.scope.openFilePreview('shots/');
  const thumbs = h.getEl('file-preview-body').querySelectorAll('.preview-thumb');
  assert.equal(thumbs.length, 2);

  thumbs[1].dispatch('click');
  assert.equal(h.getEl('lightbox').hidden, false);
  assert.equal(h.getEl('lightbox-image').src, img2);
  assert.equal(h.getEl('lightbox-caption').textContent, '2 / 2 · 02.png');

  h.getEl('lightbox-prev').dispatch('click');
  assert.equal(h.getEl('lightbox-image').src, img1);
  assert.equal(h.getEl('lightbox-caption').textContent, '1 / 2 · 01.png');
});
