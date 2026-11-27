const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

const markedSrc = fs.readFileSync('assets/vendor/marked.umd.js', 'utf8');
const visualizeCode = legacy(
  'board-path.js',
  'api.js',
  'messages.js',
  'markdown.js',
  'overlays.js',
  'file-preview.js',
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
  if (!el || el.tagName === '#TEXT' || el.tagName === '#SHADOW-ROOT') return false;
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
  const node = {
    nodeType: 3,
    tagName: '#TEXT',
    parentNode: null,
    _text: String(text ?? ''),
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v ?? ''); },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode._nodes.indexOf(this);
      if (idx >= 0) this.parentNode._nodes.splice(idx, 1);
      this.parentNode = null;
    },
    replaceWith(...nodes) {
      if (!this.parentNode) return;
      const parent = this.parentNode;
      const idx = parent._nodes.indexOf(this);
      if (idx < 0) return;
      const items = nodes.filter(n => n !== null && n !== undefined).map(n => {
        const item = typeof n === 'string' ? makeText(n) : n;
        item.parentNode = parent;
        return item;
      });
      parent._nodes.splice(idx, 1, ...items);
      this.parentNode = null;
    },
  };
  return node;
}

function makeEl(tag, {id = '', allowShadow = true} = {}) {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const nodes = [];
  const el = {
    nodeType: tag === '#SHADOW-ROOT' ? 11 : 1,
    tagName: tag.toUpperCase(),
    id,
    parentNode: null,
    _nodes: nodes,
    get childNodes() { return nodes; },
    get children() { return nodes.filter(n => n.tagName !== '#TEXT'); },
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
    srcdoc: '',
    sandbox: '',
    referrerPolicy: '',
    hidden: false,
    disabled: false,
    checked: false,
    tabIndex: 0,
    isConnected: true,
    shadowRoot: null,
    contentWindow: tag.toLowerCase() === 'iframe' ? {__frame: true} : null,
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
      return nodes.map(c => c.textContent).join('');
    },
    set textContent(val) {
      for (const old of nodes) old.parentNode = null;
      nodes.length = 0;
      if (val !== '' && val !== null && val !== undefined) {
        const t = makeText(String(val));
        t.parentNode = this;
        nodes.push(t);
      }
    },
    get innerHTML() {
      return nodes.map(c => serializeNode(c)).join('');
    },
    set innerHTML(markup) {
      for (const old of nodes) old.parentNode = null;
      nodes.length = 0;
      const parsed = parseHtmlFragment(String(markup || ''), {allowShadow});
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
      if (name === 'sandbox') this.sandbox = str;
      if (name === 'referrerpolicy') this.referrerPolicy = str;
      if (name === 'srcdoc') this.srcdoc = str;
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
      if (name === 'sandbox' && this.sandbox) return this.sandbox;
      if (name === 'referrerpolicy' && this.referrerPolicy) return this.referrerPolicy;
      if (name === 'srcdoc' && this.srcdoc) return this.srcdoc;
      return null;
    },
    removeAttribute(name) {
      attrs.delete(name);
      if (name === 'src') { this.src = ''; this.currentSrc = ''; }
      if (name === 'href') this.href = '';
    },
    append(...items) {
      for (const n of items) {
        if (n === null || n === undefined) continue;
        const item = typeof n === 'string' ? makeText(n) : n;
        if (item.parentNode) item.remove?.();
        item.parentNode = this;
        nodes.push(item);
      }
    },
    prepend(...items) {
      for (const n of [...items].reverse()) {
        if (n === null || n === undefined) continue;
        const item = typeof n === 'string' ? makeText(n) : n;
        if (item.parentNode) item.remove?.();
        item.parentNode = this;
        nodes.unshift(item);
      }
    },
    insertBefore(newNode, refNode) {
      if (newNode.parentNode) newNode.remove?.();
      newNode.parentNode = this;
      if (!refNode) {
        nodes.push(newNode);
        return newNode;
      }
      const idx = nodes.indexOf(refNode);
      if (idx < 0) nodes.push(newNode);
      else nodes.splice(idx, 0, newNode);
      return newNode;
    },
    replaceChild(newNode, oldNode) {
      const idx = nodes.indexOf(oldNode);
      if (idx < 0) return oldNode;
      if (newNode.parentNode) newNode.remove?.();
      newNode.parentNode = this;
      oldNode.parentNode = null;
      nodes.splice(idx, 1, newNode);
      return oldNode;
    },
    replaceChildren(...items) {
      for (const old of nodes) old.parentNode = null;
      nodes.length = 0;
      this.append(...items);
    },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode._nodes.indexOf(this);
      if (idx >= 0) this.parentNode._nodes.splice(idx, 1);
      this.parentNode = null;
    },
    replaceWith(...items) {
      if (!this.parentNode) return;
      const parent = this.parentNode;
      const idx = parent._nodes.indexOf(this);
      if (idx < 0) return;
      const prepared = items.filter(n => n !== null && n !== undefined).map(n => {
        const item = typeof n === 'string' ? makeText(n) : n;
        if (item.parentNode) item.remove?.();
        item.parentNode = parent;
        return item;
      });
      parent._nodes.splice(idx, 1, ...prepared);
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
    click() { el.dispatch('click'); },
    focus() { el.focused = true; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const found = [];
      const walk = node => {
        for (const child of node._nodes || []) {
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
  if (allowShadow && tag !== '#SHADOW-ROOT') {
    el.attachShadow = ({mode}) => {
      const shadow = makeEl('#SHADOW-ROOT', {allowShadow: false});
      shadow.mode = mode;
      shadow.host = el;
      el.shadowRoot = shadow;
      return shadow;
    };
  }
  return el;
}

function serializeNode(node) {
  if (node.tagName === '#TEXT') return escapeHtml(node._text);
  const tag = node.tagName.toLowerCase();
  const attrStr = [...node._attrs.entries()]
    .map(([k, v]) => ` ${k}="${String(v).replace(/"/g, '&quot;')}"`)
    .join('');
  if (VOID_TAGS.has(tag)) return `<${tag}${attrStr}>`;
  return `<${tag}${attrStr}>${node._nodes.map(serializeNode).join('')}</${tag}>`;
}

function parseHtmlFragment(markup, {allowShadow = true} = {}) {
  const root = makeEl('root', {allowShadow});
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
      const el = makeEl(tag, {allowShadow});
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
  return [...root._nodes];
}

function createFakeDOMPurify({allowShadow = true} = {}) {
  const hooks = new Map();
  const sanitizeCalls = [];
  return {
    sanitizeCalls,
    addHook(name, fn) {
      if (!hooks.has(name)) hooks.set(name, []);
      hooks.get(name).push(fn);
    },
    removeHook(name) {
      hooks.delete(name);
    },
    sanitize(markup, config = {}) {
      sanitizeCalls.push({markup, config, activeHooks: [...hooks.keys()]});
      const forbid = new Set((config.FORBID_TAGS || []).map(t => String(t).toUpperCase()));
      forbid.add('SCRIPT');
      const root = makeEl('root', {allowShadow});
      root.innerHTML = markup;
      const beforeHooks = hooks.get('beforeSanitizeAttributes') || [];
      const afterHooks = hooks.get('afterSanitizeAttributes') || [];
      const walk = node => {
        for (const child of [...node._nodes]) {
          if (child.tagName === '#TEXT') continue;
          if (forbid.has(child.tagName)) { child.remove(); continue; }
          for (const fn of beforeHooks) fn(child);
          for (const attr of [...child._attrs.keys()]) {
            if (/^on/i.test(attr)) child.removeAttribute(attr);
          }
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

const flushMicrotasks = async () => {
  for (let i = 0; i < 12; i++) await Promise.resolve();
};

const SID = '01a1f2a9-6aa5-7902-bb70-677d87bff29d';

function createHarness({fetchHandler, allowShadow = true, isRelay = false} = {}) {
  const controls = new Map();
  const winListeners = new Map();
  const fetchCalls = [];
  const imageCalls = [];
  const lightboxCalls = [];
  const previewCalls = [];

  const getEl = id => {
    if (!controls.has(id)) {
      const el = makeEl('div', {id, allowShadow});
      if (['lightbox', 'file-preview-modal', 'new-task-modal', 'settings-panel'].includes(id)) el.hidden = true;
      controls.set(id, el);
    }
    return controls.get(id);
  };

  for (const id of ['lightbox', 'lightbox-image', 'lightbox-close', 'file-preview-modal', 'file-preview-body']) {
    getEl(id);
  }

  const domPurify = createFakeDOMPurify({allowShadow});
  const requestFn = async (url, init) => {
    fetchCalls.push({url, init});
    if (fetchHandler) return fetchHandler(url, init);
    return {ok: false, status: 404, text: async () => ''};
  };

  const scope = {
    URL, URLSearchParams, Blob, Map, Set, Array, Object, Number, String, JSON, Date, Math, Promise, Error, RegExp,
    AbortController, setTimeout, clearTimeout,
    marked,
    DOMPurify: domPurify,
    boardBase: '',
    location: {pathname: '/', search: '', hostname: '127.0.0.1'},
    history: {length: 1, state: null, pushState() {}, back() {}},
    selected: SID,
    draft: null,
    tasks: [{session_id: SID, native_session_id: SID, provider: 'codex', status: 'completed'}],
    hostFilter: 'all',
    listSignature: '',
    $: getEl,
    document: {
      createElement: tag => makeEl(tag, {allowShadow}),
      createTextNode: text => makeText(text),
      addEventListener() {},
    },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = winListeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    Tatai: {
      shell: isRelay,
      net: {
        isRelay,
        transport: {name: isRelay ? 'relay' : 'direct'},
        request: requestFn,
        image(url, apply) {
          imageCalls.push(url);
          const resolved = isRelay ? 'blob:relay/' + encodeURIComponent(url) : url;
          apply(resolved);
          return Promise.resolve(resolved);
        },
      },
    },
    fetch: requestFn,
  };
  scope.window = scope;
  scope.globalThis = scope;

  vm.createContext(scope);
  vm.runInContext(visualizeCode, scope);

  const origOpenLightbox = scope.openLightbox;
  scope.openLightbox = (src, alt) => {
    lightboxCalls.push({src, alt});
    return origOpenLightbox(src, alt);
  };
  scope.openFilePreview = (ref, opts) => {
    previewCalls.push({ref, opts});
  };

  return {
    scope,
    domPurify,
    fetchCalls,
    imageCalls,
    lightboxCalls,
    previewCalls,
    getEl,
    dispatchWindowMessage(event) {
      for (const fn of winListeners.get('message') || []) fn(event);
    },
  };
}

test('visualize PUA renders inline comparison card in Shadow DOM, strips external CSS, and opens lightbox on img click', async () => {
  const visPath = '/Users/test/.codex/visualizations/2026/11/19/demo/recipe-cover-comparison.html';
  const imgA = 'data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/';
  const imgB = 'data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAE/';
  const widgetHtml = [
    '<section id="jofun-cover-comparison">',
    '  <h3>周末小聚 · 家常 4 菜 1 汤</h3>',
    '  <div class="cover-pair">',
    '    <figure><figcaption>当前封面</figcaption><img src="' + imgA + '" alt="当前封面图" onerror="alert(1)"></figure>',
    '    <figure><figcaption>新生成</figcaption><img src="' + imgB + '" alt="新版封面图"></figure>',
    '  </div>',
    '</section>',
    '<style>',
    '  @import url("https://evil.example/a.css");',
    '  #jofun-cover-comparison { display: grid; background-image: url(https://evil.example/leak.png); }',
    '  #jofun-cover-comparison .cover-pair { display: grid; grid-template-columns: repeat(2, 1fr); }',
    '</style>',
  ].join('\n');

  const h = createHarness({
    fetchHandler: async () => ({ok: true, status: 200, text: async () => widgetHtml}),
  });

  const md = [
    '下面是新旧封面对比：',
    '\ue200visualize\ue202' + JSON.stringify({path: visPath, mode: 'wide'}) + '\ue201',
    '请告诉我更喜欢哪一版。',
  ].join('\n');

  const container = makeEl('div');
  h.scope.renderMarkdown(container, md, [], {sessionId: SID});

  // No raw PUA characters should leak into the rendered container
  assert.doesNotMatch(container.innerHTML, /[\ue200\ue201\ue202]/);
  assert.doesNotMatch(container.textContent, /[\ue200\ue201\ue202]/);

  const cards = container.querySelectorAll('.codex-visualize-card');
  assert.equal(cards.length, 1);
  assert.equal(cards[0].getAttribute('data-mode'), 'wide');

  // Verify exact file-raw request URL
  assert.equal(h.fetchCalls.length, 1);
  assert.equal(
    h.fetchCalls[0].url,
    '/api/sessions/' + encodeURIComponent(SID) + '/file-raw?path=' + encodeURIComponent(visPath),
  );

  await flushMicrotasks();

  // Rendered inside Shadow DOM
  const host = cards[0].querySelector('.codex-visualize-host') || cards[0];
  const shadow = host.shadowRoot || cards[0].shadowRoot;
  assert.ok(shadow, 'expected Shadow DOM root for static visualization');

  const styleEl = shadow.querySelector('style');
  assert.ok(styleEl, 'expected scoped <style> in Shadow DOM');
  assert.match(styleEl.textContent, /:host\s*\{[^}]*--font-size-base:\s*14px/);
  assert.match(styleEl.textContent, /--foreground:\s*#18181B/i);
  assert.match(styleEl.textContent, /grid-template-columns:\s*repeat\(2,\s*1fr\)/);
  assert.doesNotMatch(styleEl.textContent, /@import/i);
  assert.doesNotMatch(styleEl.textContent, /https:\/\/evil\.example/i);

  const figures = shadow.querySelectorAll('figure');
  assert.equal(figures.length, 2);
  const imgs = shadow.querySelectorAll('img');
  assert.equal(imgs.length, 2);
  assert.equal(imgs[0].getAttribute('src'), imgA);
  assert.equal(imgs[0].getAttribute('onerror'), null);
  assert.equal(imgs[1].getAttribute('src'), imgB);

  // Clicking a comparison image triggers openLightbox
  imgs[1].dispatch('click');
  assert.equal(h.lightboxCalls.length, 1);
  assert.deepEqual(h.lightboxCalls[0], {src: imgB, alt: '新版封面图'});
});

test('falls back to .codex-visualize-inner when attachShadow is absent and routes relative img src through Tatai.net.image', async () => {
  const visPath = '/Users/test/.codex/visualizations/2026/11/19/demo/compare.html';
  const widgetHtml = '<section><figure><img src="shots/local.png" alt="本地图"><img src="data:image/png;base64,AA==" alt="内联图"></figure></section>';

  const h = createHarness({
    allowShadow: false,
    fetchHandler: async () => ({ok: true, status: 200, text: async () => widgetHtml}),
  });

  const container = makeEl('div', {allowShadow: false});
  h.scope.renderMarkdown(container, '\ue200visualize\ue202{"path":"' + visPath + '"}\ue201', [], {sessionId: SID});
  await flushMicrotasks();

  const card = container.querySelector('.codex-visualize-card');
  assert.ok(card);
  assert.equal(card.getAttribute('data-mode'), 'normal');
  const inner = card.querySelector('.codex-visualize-inner');
  assert.ok(inner, 'expected .codex-visualize-inner fallback when attachShadow is absent');

  const imgs = inner.querySelectorAll('img');
  assert.equal(imgs.length, 2);
  const expectedRelUrl = '/api/sessions/' + encodeURIComponent(SID) + '/file-raw?path=' + encodeURIComponent('shots/local.png') + '&base=' + encodeURIComponent('/Users/test/.codex/visualizations/2026/11/19/demo');
  assert.equal(imgs[0].getAttribute('src'), expectedRelUrl);
  assert.ok(h.imageCalls.includes(expectedRelUrl));
  assert.equal(imgs[1].getAttribute('src'), 'data:image/png;base64,AA==');

  imgs[0].dispatch('click');
  assert.deepEqual(h.lightboxCalls[0], {src: expectedRelUrl, alt: '本地图'});
});

test('strips cite and non-visualize PUA directives outside code while preserving literal PUA inside inline and fenced code', () => {
  const h = createHarness();
  const md = [
    '结论已验证\ue200cite\ue202turn7search0\ue201，并且参考了\ue200entity\ue202["foo","bar"]\ue201。',
    '损坏指令：\ue200visualize\ue202{not valid json}\ue201。',
    '行内代码保持原样：`\ue200cite\ue202turn7search0\ue201` 和 ``\ue200visualize\ue202{"path":"/tmp/x.html"}\ue201``。',
    '```txt',
    '\ue200cite\ue202turn9search1\ue201',
    '\ue200visualize\ue202{"path":"/tmp/in-fence.html"}\ue201',
    '```',
  ].join('\n\n');

  const container = makeEl('div');
  h.scope.renderMarkdown(container, md, [], {sessionId: SID});

  assert.equal(h.fetchCalls.length, 0, 'PUA inside code spans/blocks must not trigger fetches');
  assert.equal(container.querySelectorAll('.codex-visualize-card').length, 0);

  const paragraphs = container.querySelectorAll('p');
  assert.equal(paragraphs[0].textContent, '结论已验证，并且参考了。');
  assert.doesNotMatch(paragraphs[0].textContent, /[\ue200\ue201\ue202]/);
  assert.doesNotMatch(paragraphs[1].textContent, /[\ue200\ue201\ue202]/);

  const inlineCodes = container.querySelectorAll('code').filter(c => !c.closest('pre'));
  assert.ok(inlineCodes.some(c => c.textContent === '\ue200cite\ue202turn7search0\ue201'));
  assert.ok(inlineCodes.some(c => c.textContent === '\ue200visualize\ue202{"path":"/tmp/x.html"}\ue201'));

  const preCode = container.querySelector('pre code');
  assert.ok(preCode);
  assert.ok(preCode.textContent.includes('\ue200cite\ue202turn9search1\ue201'));
  assert.ok(preCode.textContent.includes('\ue200visualize\ue202{"path":"/tmp/in-fence.html"}\ue201'));
});

test('caches fetched HTML in a bounded LRU map (max 24 entries) to avoid duplicate fetches on re-render', async () => {
  const h = createHarness({
    fetchHandler: async url => ({ok: true, status: 200, text: async () => '<section><p>' + url + '</p></section>'}),
  });

  const path0 = '/Users/test/.codex/visualizations/v0.html';
  const c1 = makeEl('div');
  h.scope.renderMarkdown(c1, '\ue200visualize\ue202{"path":"' + path0 + '"}\ue201', [], {sessionId: SID});
  await flushMicrotasks();
  assert.equal(h.fetchCalls.length, 1);

  // Re-rendering same path uses cache immediately with zero extra fetch
  const c2 = makeEl('div');
  h.scope.renderMarkdown(c2, '\ue200visualize\ue202{"path":"' + path0 + '"}\ue201', [], {sessionId: SID});
  assert.equal(h.fetchCalls.length, 1);
  const host2 = c2.querySelector('.codex-visualize-card .codex-visualize-host') || c2.querySelector('.codex-visualize-card');
  assert.ok((host2.shadowRoot || c2).textContent.includes('v0.html'));

  // Insert 24 more unique paths (v1..v24) to evict v0 (total capacity = 24)
  for (let i = 1; i <= 24; i++) {
    const c = makeEl('div');
    h.scope.renderMarkdown(c, '\ue200visualize\ue202{"path":"/Users/test/.codex/visualizations/v' + i + '.html"}\ue201', [], {sessionId: SID});
  }
  await flushMicrotasks();
  assert.equal(h.fetchCalls.length, 25);

  // v0 was evicted so rendering it again fetches once more; v24 is still cached
  const cAgain = makeEl('div');
  h.scope.renderMarkdown(cAgain, '\ue200visualize\ue202{"path":"' + path0 + '"}\ue201', [], {sessionId: SID});
  await flushMicrotasks();
  assert.equal(h.fetchCalls.length, 26);

  const cRecent = makeEl('div');
  h.scope.renderMarkdown(cRecent, '\ue200visualize\ue202{"path":"/Users/test/.codex/visualizations/v24.html"}\ue201', [], {sessionId: SID});
  assert.equal(h.fetchCalls.length, 26);
});

test('shows loading state while fetching and fallback preview link when fetch fails', async () => {
  let rejectOrResolve;
  const pending = new Promise(resolve => { rejectOrResolve = resolve; });
  const visPath = '/Users/test/.codex/visualizations/missing.html';
  const h = createHarness({
    fetchHandler: () => pending,
  });

  const container = makeEl('div');
  h.scope.renderMarkdown(container, '\ue200visualize\ue202{"path":"' + visPath + '"}\ue201', [], {sessionId: SID});

  const card = container.querySelector('.codex-visualize-card');
  assert.ok(card);
  assert.match(card.textContent, /正在加载可视化对比/);

  rejectOrResolve({ok: false, status: 404, text: async () => ''});
  await flushMicrotasks();

  assert.match(card.textContent, /点击预览文件/);
  const fallbackBtn = card.querySelector('.codex-visualize-fallback-link');
  assert.ok(fallbackBtn);
  fallbackBtn.dispatch('click');
  assert.equal(h.previewCalls.length, 1);
  assert.equal(h.previewCalls[0].ref, visPath);
  assert.equal(h.previewCalls[0].opts.sessionId, SID);
});

test('interactive script/canvas HTML renders in sandboxed srcdoc iframe with verified postMessage resize & lightbox, but stays Shadow DOM in relay shell', async () => {
  const visPath = '/Users/test/.codex/visualizations/chart.html';
  const interactiveHtml = '<section><canvas id="c"></canvas><img src="data:image/png;base64,AA==" alt="chart"><script>console.log(1)</script></section>';

  // 1) Local / non-relay mode -> sandboxed iframe
  const h = createHarness({
    isRelay: false,
    fetchHandler: async () => ({ok: true, status: 200, text: async () => interactiveHtml}),
  });
  const container = makeEl('div');
  h.scope.renderMarkdown(container, '\ue200visualize\ue202{"path":"' + visPath + '"}\ue201', [], {sessionId: SID});
  await flushMicrotasks();

  const iframe = container.querySelector('iframe.codex-visualize-frame');
  assert.ok(iframe, 'expected sandboxed iframe for script/canvas visualization');
  assert.equal(iframe.getAttribute('sandbox'), 'allow-scripts');
  assert.equal(iframe.getAttribute('referrerpolicy'), 'no-referrer');
  assert.match(iframe.srcdoc, /--font-size-base:\s*14px/);
  assert.match(iframe.srcdoc, /ResizeObserver/);
  const tokenMatch = /"(sbvis_\d+_[a-z0-9]+)"/.exec(iframe.srcdoc);
  assert.ok(tokenMatch, 'expected frame token embedded in srcdoc');
  const frameToken = tokenMatch[1];

  // Forged message from wrong source must be ignored
  h.dispatchWindowMessage({
    source: {__forged: true},
    data: {__sbVisId: frameToken, height: 999, lightboxSrc: 'data:image/png;base64,AA==', lightboxAlt: 'forged'},
  });
  assert.equal(iframe.style.height, undefined);
  assert.equal(h.lightboxCalls.length, 0);

  // Genuine message from iframe.contentWindow resizes iframe and opens lightbox
  h.dispatchWindowMessage({
    source: iframe.contentWindow,
    data: {__sbVisId: frameToken, height: 420},
  });
  assert.equal(iframe.style.height, '420px');

  // Unsafe javascript: lightboxSrc from iframe must be rejected
  h.dispatchWindowMessage({
    source: iframe.contentWindow,
    data: {__sbVisId: frameToken, lightboxSrc: 'javascript:alert(1)', lightboxAlt: 'bad'},
  });
  assert.equal(h.lightboxCalls.length, 0);

  // Safe image lightboxSrc from iframe opens lightbox
  h.dispatchWindowMessage({
    source: iframe.contentWindow,
    data: {__sbVisId: frameToken, lightboxSrc: 'data:image/png;base64,AA==', lightboxAlt: 'chart'},
  });
  assert.deepEqual(h.lightboxCalls[0], {src: 'data:image/png;base64,AA==', alt: 'chart'});

  // 2) Strict-CSP relay shell -> never inserts <iframe>, falls back to Shadow DOM with <script> stripped
  const hRelay = createHarness({
    isRelay: true,
    fetchHandler: async () => ({ok: true, status: 200, text: async () => interactiveHtml}),
  });
  const relayContainer = makeEl('div');
  hRelay.scope.renderMarkdown(relayContainer, '\ue200visualize\ue202{"path":"' + visPath + '"}\ue201', [], {sessionId: SID});
  await flushMicrotasks();

  assert.equal(relayContainer.querySelector('iframe'), null, 'relay shell must never insert <iframe>');
  const relayCard = relayContainer.querySelector('.codex-visualize-card');
  const relayHost = relayCard.querySelector('.codex-visualize-host') || relayCard;
  const relayShadow = relayHost.shadowRoot || relayCard.shadowRoot;
  assert.ok(relayShadow);
  assert.equal(relayShadow.querySelector('script'), null);
  const relayImg = relayShadow.querySelector('img');
  assert.ok(relayImg);
  relayImg.dispatch('click');
  assert.deepEqual(hRelay.lightboxCalls[0], {src: 'data:image/png;base64,AA==', alt: 'chart'});
});

test('page CSS defines .codex-visualize-card styling', () => {
  const html = page();
  assert.match(html, /\.codex-visualize-card\{[^}]*border-radius:12px/);
  assert.match(html, /\.codex-visualize-card\{[^}]*background:#FAFAFB/i);
});
