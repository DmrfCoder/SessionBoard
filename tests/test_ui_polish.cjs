// M4-6 UI polish tests: sidebar search & shortcuts, status/archived filters, session pinning,
// unified tool_steps display, code block copy & long-output collapsing, in-conversation search,
// and Tatai.i18n dictionary.
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

const ROOT = path.resolve(__dirname, '..');
const markedSrc = fs.readFileSync(path.join(ROOT, 'assets/vendor/marked.umd.js'), 'utf8');
const builtHtml = fs.readFileSync(path.join(ROOT, 'assets/dashboard.html'), 'utf8');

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

function unescapeHtml(str) {
  return String(str || '')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, '&');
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
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
  };
  return node;
}

function matchesSimple(el, part) {
  if (!el || el.nodeType === 3) return false;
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

function parseHtmlFragment(html) {
  const root = makeEl('div');
  const stack = [root];
  const tokenRe = /<(\/?)([a-zA-Z0-9-]+)([^>]*)>|([^<]+)/g;
  let match;
  while ((match = tokenRe.exec(html))) {
    const parent = stack[stack.length - 1];
    if (match[4] !== undefined) {
      const txt = unescapeHtml(match[4]);
      if (txt) parent.append(makeText(txt));
      continue;
    }
    const closing = match[1] === '/';
    const tag = match[2].toLowerCase();
    const attrStr = match[3] || '';
    if (closing) {
      for (let i = stack.length - 1; i >= 1; i--) {
        if (stack[i].tagName === tag.toUpperCase()) {
          stack.length = i;
          break;
        }
      }
      continue;
    }
    const el = makeEl(tag);
    for (const am of attrStr.matchAll(/([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g)) {
      const name = am[1];
      const val = am[2] ?? am[3] ?? am[4] ?? '';
      el.setAttribute(name, unescapeHtml(val));
    }
    parent.append(el);
    if (!VOID_TAGS.has(tag) && !/\/\s*$/.test(attrStr)) {
      stack.push(el);
    }
  }
  const kids = [...root.children];
  for (const k of kids) k.parentNode = null;
  return kids;
}

function makeEl(tag, {id = ''} = {}) {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    id,
    parentNode: null,
    children: [],
    get childNodes() { return this.children; },
    get isConnected() {
      let root = this;
      while (root.parentNode) root = root.parentNode;
      return root.tagName === 'BODY';
    },
    dataset: {},
    style: {},
    value: '',
    title: '',
    href: '',
    src: '',
    alt: '',
    type: '',
    hidden: false,
    disabled: false,
    checked: false,
    open: false,
    scrollTop: 0,
    tabIndex: 0,
    focused: false,
    selectedText: false,
    scrolledIntoView: 0,
    listeners,
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children.find(c => c.nodeType === 1) || null; },
    get childElementCount() { return this.children.filter(c => c.nodeType === 1).length; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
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
      return this.children.map(c => c.textContent).join('');
    },
    set textContent(v) {
      for (const old of this.children) old.parentNode = null;
      this.children = [];
      if (v !== '' && v !== null && v !== undefined) {
        const t = makeText(String(v));
        t.parentNode = this;
        this.children.push(t);
      }
    },
    set innerHTML(markup) {
      for (const old of this.children) old.parentNode = null;
      this.children = [];
      for (const child of parseHtmlFragment(String(markup || ''))) this.append(child);
    },
    hasAttribute(name) { return attrs.has(name); },
    setAttribute(name, value) {
      const str = String(value);
      attrs.set(name, str);
      if (name === 'id') this.id = str;
      if (name === 'class') this.className = str;
      if (name === 'href') this.href = str;
      if (name === 'src') this.src = str;
      if (name.startsWith('data-')) {
        const camel = name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        this.dataset[camel] = str;
      }
    },
    getAttribute(name) {
      if (attrs.has(name)) return attrs.get(name);
      if (name === 'href' && this.href) return this.href;
      if (name === 'src' && this.src) return this.src;
      return null;
    },
    removeAttribute(name) {
      attrs.delete(name);
      if (name === 'src') this.src = '';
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
    removeChild(node) {
      const idx = this.children.indexOf(node);
      if (idx >= 0) {
        this.children.splice(idx, 1);
        node.parentNode = null;
      }
      return node;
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
    closest(sel) {
      let cur = this;
      while (cur) {
        if (matchesSelector(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = node => {
        for (const c of node.children || []) {
          if (c.nodeType !== 1) continue;
          if (matchesSelector(c, sel)) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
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
    focus() { this.focused = true; },
    blur() { this.focused = false; },
    select() { this.selectedText = true; },
    scrollIntoView() { this.scrolledIntoView++; },
  };
  return el;
}

function loadBuiltI18n() {
  const m = /<script>([\s\S]*?)<\/script>/.exec(builtHtml);
  assert.ok(m, 'built dashboard.html must contain the bundled module script');
  const ctx = {
    document: {querySelector: () => null},
    fetch: () => Promise.resolve({ok: true}),
    EventSource: class {},
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  vm.createContext(ctx);
  vm.runInContext(m[1], ctx);
  return ctx.Tatai.i18n;
}

function createHarness({tasks = [], selected = null, withBindings = false} = {}) {
  const elements = new Map();
  const getEl = (id, tag = 'div') => {
    if (!elements.has(id)) {
      const el = makeEl(tag, {id});
      if (['chat-search-bar', 'new-task-modal', 'file-preview-modal', 'lightbox', 'task-search-clear', 'sidebar-search'].includes(id)) {
        el.hidden = true;
      }
      elements.set(id, el);
    }
    return elements.get(id);
  };
  const listEl = getEl('list', 'nav');
  const messagesEl = getEl('messages', 'div');
  const shellEl = getEl('shell', 'main');
  const body = makeEl('body');
  body.append(shellEl);
  shellEl.append(messagesEl);
  getEl('list-label', 'span');
  getEl('sidebar-search', 'div');
  getEl('task-search-toggle', 'button');
  getEl('task-search', 'input');
  getEl('task-search-clear', 'button');
  getEl('pin-task', 'button');
  getEl('auto-deploy-toggle', 'button');
  getEl('chat-search-toggle', 'button');
  getEl('chat-search-bar', 'div');
  getEl('chat-search-input', 'input');
  getEl('chat-search-count', 'span');
  getEl('chat-search-prev', 'button');
  getEl('chat-search-next', 'button');
  getEl('chat-search-close', 'button');
  getEl('detail-head', 'header');
  getEl('detail-title', 'h2');
  getEl('detail-id', 'span');
  getEl('detail-status', 'span');
  getEl('detail-usage', 'span');
  getEl('open-app', 'a');
  getEl('composer-area', 'div');
  getEl('prompt', 'textarea');

  const windowListeners = new Map();
  const requests = [];
  const copiedTexts = [];
  const i18n = loadBuiltI18n();
  const storage = new Map();

  const DOMPurify = {
    hooks: {},
    addHook(name, fn) { (this.hooks[name] ??= []).push(fn); },
    removeHook(name) { this.hooks[name]?.pop(); },
    sanitize(html) { return html; },
  };

  const scope = {
    JSON, Map, Set, Date, Number, Math, Object, Array, String, RegExp, Error, Promise, Intl,
    setTimeout, clearTimeout, requestAnimationFrame: fn => { fn(); return 1; }, cancelAnimationFrame() {},
    matchMedia: () => ({matches: false}),
    localStorage: {
      getItem: k => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: k => storage.delete(k),
    },
    Tatai: {
      i18n,
      net: {
        request: async (url, init) => {
          requests.push({url, init});
          if (url.endsWith('/pin')) {
            const body = JSON.parse(init.body);
            return {
              ok: true,
              status: 200,
              text: async () => JSON.stringify({ok: true, pinned: body.pinned, pinned_at: body.pinned ? 9999 : undefined}),
            };
          }
          if (url.endsWith('/archive')) {
            const body = JSON.parse(init.body);
            return {
              ok: true,
              status: 200,
              text: async () => JSON.stringify({ok: true, archived: body.archived}),
            };
          }
          return {ok: true, status: 200, text: async () => '{"ok":true}'};
        },
        image: (p, apply) => { apply(p); return Promise.resolve(p); },
      },
    },
    document: {
      body,
      createElement: tag => makeEl(tag),
      createTextNode: txt => makeText(txt),
      getElementById: id => elements.get(id) || null,
      querySelectorAll: () => [],
    },
    addEventListener(type, fn) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(fn);
    },
    dispatchWindow(type, event = {}) {
      const ev = {
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        ...event,
      };
      for (const fn of windowListeners.get(type) || []) fn(ev);
      return ev;
    },
    $: id => getEl(id),
    list: listEl,
    messages: messagesEl,
    shell: shellEl,
    boardBase: '',
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    marked,
    DOMPurify,
    tasks: tasks.map(t => ({...t})),
    selected,
    draft: null,
    finalOnly: false,
    listSignature: '',
    serverMessages: [],
    messageNodes: new Map(),
    optimisticBySession: new Map(),
    readingIds: new Set(),
    conversationScroller: {beforeRender() {}, afterRender() {}},
    empty: text => Object.assign(makeEl('div'), {className: 'detail-empty', textContent: text}),
    usageText: () => '',
    providerName: p => (p === 'claude' ? 'Claude' : p === 'antigravity' ? 'Antigravity' : p === 'trae' ? 'TRAE' : 'Codex'),
    selectedProvider: () => scope.tasks.find(x => x.session_id === scope.selected)?.provider || 'codex',
    hostIcon: p => Object.assign(makeEl('span'), {className: 'host-icon', textContent: p}),
    assistantLabel: (label, _p, proc) => { label.textContent = proc ? '过程记录' : '最终回复'; },
    renderComposer() {},
    navigateToTask(id) { scope.selected = id; },
    copyText: async txt => { copiedTexts.push(txt); return true; },
  };
  vm.createContext(scope);
  const files = ['board-path.js', 'fetch.js', 'i18n.js', 'api.js', 'task-row.js', 'task-list.js', 'task-view.js', 'messages.js', 'markdown.js', 'outbox.js', 'conversation.js', 'ui-polish.js'];
  if (withBindings) files.push('ui-polish-bindings.js');
  vm.runInContext(legacy(...files), scope);
  return {scope, getEl, requests, copiedTexts, i18n};
}

test('Tatai.i18n exposes zh-CN dictionary, interpolation, and covers all legacy uiText keys', async () => {
  const i18n = loadBuiltI18n();
  assert.equal(i18n.locale, 'zh-CN');
  assert.equal(i18n.t('sidebar.pinnedGroup'), '已置顶');
  assert.equal(i18n.t('codeBlock.expandLines', {count: 42}), '展开全部（共 42 行）');
  assert.equal(i18n.t('conversation.searchCount', {current: 2, total: 7}), '当前第 2 / 7 处');
  assert.equal(i18n.t('tools.kinds.command'), '命令');
  assert.equal(i18n.has('filters.statusArchived'), true);
  assert.equal(i18n.has('does.not.exist'), false);
  assert.equal(i18n.t('does.not.exist', null, '兜底文案'), '兜底文案');
  for (const kind of ['command', 'read', 'edit', 'search', 'web', 'agent', 'question', 'tool']) {
    assert.equal(i18n.has(`tools.kinds.${kind}`), true, `missing tools.kinds.${kind}`);
  }

  // Check new source keys before the bundled dashboard is rebuilt.
  const {createI18n} = await import('../web/src/i18n/index.js');
  const sourceI18n = createI18n();
  const legacyDir = path.join(ROOT, 'web/src/legacy');
  const missing = [];
  for (const file of fs.readdirSync(legacyDir).filter(f => f.endsWith('.js'))) {
    const src = fs.readFileSync(path.join(legacyDir, file), 'utf8');
    for (const m of src.matchAll(/\buiText\(\s*'([a-zA-Z0-9_.]+)'\s*,/g)) {
      if (!sourceI18n.has(m[1])) missing.push(`${file}: ${m[1]}`);
    }
  }
  assert.deepEqual(missing, [], `missing i18n keys: ${missing.join(', ')}`);
});

test('sidebar search matches title/project/cwd/id case-insensitively and keyboard shortcuts respect inputs', () => {
  const tasks = [
    {session_id: '11111111-aaaa-4aaa-8aaa-aaaaaaaaaaa1', provider: 'codex', project_name: 'Tatai', title: '修复登录鉴权', cwd: '/Users/dev/Tatai', status: 'completed', updated_at: 100, last_activity_at: 100},
    {session_id: '22222222-bbbb-4bbb-8bbb-bbbbbbbbbbb2', provider: 'claude', project_name: 'Docs', title: '撰写发布说明', cwd: '/Users/dev/release-notes', status: 'running', updated_at: 200, last_activity_at: 200},
    {session_id: '33333333-cccc-4ccc-8ccc-ccccccccccc3', provider: 'antigravity', project_name: 'Mobile', title: 'UI Polish', cwd: '/Users/dev/swift-menu', status: 'completed', updated_at: 150, last_activity_at: 150},
  ];
  const h = createHarness({tasks, selected: tasks[0].session_id, withBindings: true});
  h.scope.renderList();
  assert.equal(h.getEl('list').querySelectorAll('a.task').length, 3);

  // Search by cwd directory name (case-insensitive)
  const input = h.getEl('task-search');
  input.value = 'RELEASE-NOTES';
  input.dispatch('input');
  assert.equal(h.getEl('task-search-clear').hidden, false);
  let rows = h.getEl('list').querySelectorAll('a.task');
  assert.equal(rows.length, 1);
  assert.match(rows[0].textContent, /撰写发布说明/);

  // Search by session ID prefix
  input.value = '33333333';
  input.dispatch('input');
  rows = h.getEl('list').querySelectorAll('a.task');
  assert.equal(rows.length, 1);
  assert.match(rows[0].textContent, /UI Polish/);

  // Clear button resets query
  h.getEl('task-search-clear').dispatch('click');
  assert.equal(input.value, '');
  assert.equal(h.getEl('task-search-clear').hidden, true);
  assert.equal(h.getEl('list').querySelectorAll('a.task').length, 3);

  // `/` inside textarea does NOT steal focus to #task-search
  input.focused = false;
  const evInPrompt = h.scope.dispatchWindow('keydown', {key: '/', target: h.getEl('prompt')});
  assert.equal(evInPrompt.defaultPrevented, false);
  assert.equal(input.focused, false);

  // `/` on body focuses #task-search
  const evOnBody = h.scope.dispatchWindow('keydown', {key: '/', target: makeEl('body')});
  assert.equal(evOnBody.defaultPrevented, true);
  assert.equal(input.focused, true);

  // Cmd+K expands #sidebar-search and focuses #task-search
  h.getEl('sidebar-search').hidden = true;
  input.focused = false;
  const evCmdK = h.scope.dispatchWindow('keydown', {key: 'k', metaKey: true, target: h.getEl('prompt')});
  assert.equal(evCmdK.defaultPrevented, true);
  assert.equal(h.getEl('sidebar-search').hidden, false);
  assert.equal(input.focused, true);

  // Clicking #task-search-toggle collapses #sidebar-search and clears query
  input.value = 'UI';
  input.dispatch('input');
  h.getEl('task-search-toggle').dispatch('click');
  assert.equal(h.getEl('sidebar-search').hidden, true);
  assert.equal(input.value, '');
  // Clicking again re-opens and focuses input
  input.focused = false;
  h.getEl('task-search-toggle').dispatch('click');
  assert.equal(h.getEl('sidebar-search').hidden, false);
  assert.equal(input.focused, true);
});

test('status filters merge unread into running and preserve the archived view with one-click restore', async () => {
  const tasks = [
    {session_id: 'aaaa0001-0000-4000-8000-000000000001', provider: 'codex', project_name: 'P', title: '运行任务', status: 'running', updated_at: 300, last_activity_at: 300},
    {session_id: 'aaaa0002-0000-4000-8000-000000000002', provider: 'claude', project_name: 'P', title: '待回答任务', status: 'running', awaiting: 'question', updated_at: 290, last_activity_at: 290},
    {session_id: 'aaaa0003-0000-4000-8000-000000000003', provider: 'codex', project_name: 'P', title: '待审批任务', status: 'running', needs_approval: true, updated_at: 280, last_activity_at: 280},
    {session_id: 'aaaa0004-0000-4000-8000-000000000004', provider: 'antigravity', project_name: 'P', title: '未读已完成', status: 'completed', unread: true, updated_at: 270, last_activity_at: 270},
    {session_id: 'aaaa0005-0000-4000-8000-000000000005', provider: 'claude', project_name: 'P', title: '已归档会话', status: 'completed', board_archived: true, updated_at: 100, last_activity_at: 100},
  ];
  const h = createHarness({tasks});
  h.scope.renderList();

  // Active default view hides archived
  assert.equal(h.getEl('list').querySelectorAll('a.task').length, 4);
  assert.equal(h.getEl('list').querySelector('.status-filters'), null, 'status filters must stay pinned outside scrollable #list');
  const statusSlot = h.getEl('status-filters-slot');
  assert.equal(statusSlot.hidden, false);
  const archBtn = statusSlot.querySelector('.status-filter-archived');
  assert.ok(archBtn, 'explicit archived filter button must exist');
  assert.match(archBtn.textContent, /已归档1/);

  // Pending filter shows both awaiting question and needs_approval
  h.scope.setStatusFilter('pending');
  let titles = h.getEl('list').querySelectorAll('.task-title').map(e => e.textContent);
  assert.equal(titles.length, 2);
  assert.ok(titles.some(t => t.includes('待回答任务')));
  assert.ok(titles.some(t => t.includes('待审批任务')));

  const statusButtons = () => statusSlot.querySelectorAll('.status-filter');
  assert.deepEqual(statusButtons().map(button => button.dataset.status), ['all','running','pending','archived']);
  h.scope.setStatusFilter('unread');
  titles = h.getEl('list').querySelectorAll('.task-title').map(e => e.textContent);
  assert.deepEqual(titles, ['未读已完成','运行任务']);
  assert.equal(statusButtons().find(button => button.dataset.status === 'running').getAttribute('aria-pressed'), 'true');

  // Enter explicit Archived view & restore with one click
  h.scope.setStatusFilter('archived');
  assert.equal(h.getEl('list-label').textContent, '已归档会话');
  const archivedRows = h.getEl('list').querySelectorAll('a.task');
  assert.equal(archivedRows.length, 1);
  const restoreBtn = archivedRows[0].querySelector('.row-archive');
  assert.equal(restoreBtn.textContent, '恢复');
  restoreBtn.dispatch('click');
  await new Promise(r => setTimeout(r, 10));
  assert.equal(h.requests.at(-1).url, '/api/sessions/aaaa0005-0000-4000-8000-000000000005/archive');
  assert.deepEqual(JSON.parse(h.requests.at(-1).init.body), {archived: false});
  assert.equal(h.getEl('list').querySelectorAll('a.task').length, 0);
  assert.match(h.getEl('list').textContent, /还没有已归档的会话/);
});

test('running shows a separate unread count with zero running tasks and a single read-all action', () => {
  const h = createHarness({tasks: [
    {session_id: 'cold', title: '刚完成的回复', status: 'completed', unread: true, updated_at: 5},
  ]});
  const list = h.getEl('list');
  const statusSlot = h.getEl('status-filters-slot');
  const runningButton = () => statusSlot.querySelectorAll('.status-filter').find(button => button.dataset.status === 'running');
  h.scope.renderList();
  assert.equal(runningButton().querySelector('.filter-count'), null);
  assert.equal(runningButton().querySelector('.filter-unread-count').textContent, '1');
  assert.equal(runningButton().title, '运行中 0 · 刚完成未读 1');
  assert.ok(h.getEl('list-quick-utils').querySelector('.read-all'));
  h.scope.setStatusFilter('running');
  assert.equal(runningButton().querySelector('.filter-unread-count').textContent, '1');
  assert.equal(h.getEl('list-quick-utils').querySelector('.read-all'), null);
  assert.equal(list.querySelectorAll('.recent-finished-clear').length, 1);
});

test('read-all restores the failed unread after an optimistic clear', async () => {
  const tasks = [
    {session_id: 'ok', status: 'completed', unread: true, updated_at: 5},
    {session_id: 'failed', status: 'completed', unread: true, updated_at: 6},
  ];
  const {scope, getEl} = createHarness({tasks});
  const requests = [];
  scope.Tatai.net.request = async url => {
    requests.push(url);
    return {ok: url.endsWith('/ok/read'), status: 500};
  };
  scope.setStatusFilter('running');
  const list = getEl('list');
  list.querySelector('.recent-finished-clear').dispatch('click');
  assert.equal(list.querySelector('.recent-finished-clear').disabled, true);
  await new Promise(setImmediate);
  assert.deepEqual(requests, ['/api/sessions/failed/read','/api/sessions/ok/read']);
  assert.equal(list.querySelector('.recent-finished-clear').disabled, false);
  assert.deepEqual(list.querySelectorAll('.recent-finished-group .task-swipe').map(row=>row.dataset.sessionId), ['failed']);
});

test('message hits merge into one recent group and watched unread rows are not duplicated', async () => {
  const h = createHarness({tasks: [
    {session_id: 'meta', title: '寻找目标', status: 'completed', unread: true, last_activity_at: 5},
    {session_id: 'watch', title: '后台查询', status: 'completed', unread: true, pinned: true,
      last_activity_at: 6, async_watches: [{status: 'active'}]},
  ]});
  h.scope.setStatusFilter('running');
  h.scope.setTaskSearch('寻找');
  vm.runInContext("contentSearchHits.set('watch',{snippet:'寻找命中',match_count:1})", h.scope);
  h.scope.renderList();
  const list = h.getEl('list');
  assert.equal(list.querySelectorAll('.recent-finished-group').length, 1);
  assert.deepEqual(list.querySelectorAll('.recent-finished-group .task-swipe').map(row=>row.dataset.sessionId), ['watch','meta']);
  assert.equal(list.querySelectorAll('.task-swipe').length, 2);

  list.querySelector('.recent-finished-group .mark-read').dispatch('click');
  await new Promise(setImmediate);
  assert.deepEqual(h.requests.filter(({url})=>url.endsWith('/read')).map(({url})=>url), ['/api/sessions/watch/read']);
  assert.deepEqual(list.querySelectorAll('.recent-finished-group .task-swipe').map(row=>row.dataset.sessionId), ['meta']);
  assert.equal(list.querySelector('.pinned-group .async-watch-tag').textContent, '守望中');
});

test('recently finished row actions stay pinned in place with all buttons aligned and always visible', () => {
  const css = fs.readFileSync(path.join(ROOT,'web/src/styles/sidebar.css'),'utf8');
  assert.doesNotMatch(css,/is-unread-filter/);
  assert.match(css,/\.mark-read,\.row-rename,\.row-archive\{[^}]*display:inline-flex;align-items:center;justify-content:center;min-height:20px/);
  assert.match(css,/\.recent-finished-group \.task \.row-actions:has\(\.mark-read\),[\s\S]*?position:static;transform:none;display:inline-flex;align-items:center;order:6;flex:none;margin-left:auto;padding:0;background:none/);
  assert.doesNotMatch(css,/\.recent-finished-group \.task:not\(:hover\):not\(:focus-within\) \.row-actions:has\(\.mark-read\)>:not\(\.mark-read\)/);
  assert.doesNotMatch(css,/\.recent-finished-group \.task:is\(:hover,:focus-within\) \.task-bottom>\.row-actions:has\(\.mark-read\)/);
  assert.match(css,/\.recent-finished-group \.mark-read\{min-width:44px;min-height:36px/);
});

test('pinned sessions sort into top pinned-group in recent and project modes and sync via /pin API', async () => {
  const tasks = [
    {session_id: 'bbbb0001-0000-4000-8000-000000000001', provider: 'codex', project_name: 'Alpha', title: '最新普通', status: 'completed', updated_at: 500, last_activity_at: 500, pinned: false},
    {session_id: 'bbbb0002-0000-4000-8000-000000000002', provider: 'claude', project_name: 'Beta', title: '较旧置顶', status: 'completed', updated_at: 100, last_activity_at: 100, pinned: true, pinned_at: 1000},
    {session_id: 'bbbb0003-0000-4000-8000-000000000003', provider: 'antigravity', project_name: 'Gamma', title: '更新置顶', status: 'completed', updated_at: 120, last_activity_at: 120, pinned: true, pinned_at: 2000},
  ];
  const h = createHarness({tasks, selected: tasks[0].session_id, withBindings: true});
  h.scope.renderList();
  h.scope.showTask();

  // Pinned group appears first with newer pinned_at on top
  const pinnedGroup = h.getEl('list').querySelector('.pinned-group');
  assert.ok(pinnedGroup, 'pinned-group section must render at top');
  const pinnedTitles = pinnedGroup.querySelectorAll('.task-title').map(e => e.textContent);
  assert.deepEqual(pinnedTitles, ['更新置顶', '较旧置顶']);
  assert.equal(pinnedGroup.querySelectorAll('.pin-indicator').length, 2);

  // Project mode also puts pinned-group at the very top
  h.scope.setListMode('project');
  assert.ok(h.getEl('list').querySelector('.pinned-group'));
  assert.equal(h.getEl('list').querySelectorAll('.project-group').length, 1, 'unpinned Alpha in project group');

  // Pinning selected task via detail header button calls POST /api/sessions/<id>/pin
  const pinTaskBtn = h.getEl('pin-task');
  assert.equal(pinTaskBtn.textContent, '置顶');
  pinTaskBtn.dispatch('click');
  await new Promise(r => setTimeout(r, 10));
  assert.equal(h.requests.at(-1).url, '/api/sessions/bbbb0001-0000-4000-8000-000000000001/pin');
  assert.deepEqual(JSON.parse(h.requests.at(-1).init.body), {pinned: true});
  assert.equal(pinTaskBtn.textContent, '已置顶');
  assert.equal(pinTaskBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(h.getEl('list').querySelector('.pinned-group').querySelectorAll('a.task').length, 3);
});

test('auto-deploy only appears for eligible managed Worktrees', () => {
  const task = {session_id: 'wt-ui', provider: 'codex', status: 'completed',
    worktree: {managed_by_tower: true, status: 'active'}};
  const {scope, getEl} = createHarness({tasks: [task], selected: task.session_id});
  const button = getEl('auto-deploy-toggle');
  scope.worktreeIntegratorInfo = () => ({});
  scope.worktreeIntegratorSubtitle = () => '空闲';
  scope.showTask();
  assert.equal(button.hidden, false);
  assert.equal(button.getAttribute('aria-pressed'), 'true');
  assert.equal(button.classList.contains('is-enabled'), true);
  assert.match(button.title, /允许模型在改动就绪时自动合回并部署，预览或暂缓时不触发/);
  assert.equal(button.getAttribute('aria-label'), button.title);
  task.worktree.auto_merge_on_complete = false;
  scope.showTask();
  assert.match(button.title, /手动合并时默认勾选部署/);
  for (const patch of [
    {provider: 'trae'}, {is_repo_integrator: true}, {main_readonly: true}, {is_draft_creating: true}, {worktree: null},
    {worktree: {managed_by_tower: false, status: 'active'}},
    ...['creating', 'cleaned', 'orphaned'].map(status => ({worktree: {...task.worktree, status}})),
  ]) {
    scope.tasks = [{...task, ...patch}];
    scope.showTask();
    assert.equal(button.hidden, true, JSON.stringify(patch));
  }
  scope.tasks = [task];
  scope.isShareGuest = () => true;
  scope.showTask();
  assert.equal(button.hidden, true);
});

test('auto-deploy saves per session, survives stale lists and rolls back a denied change', async () => {
  const task = {session_id: 'wt/ui', provider: 'codex', status: 'completed', updated_at: 500,
    worktree: {managed_by_tower: true, status: 'active'}};
  const {scope, getEl, requests} = createHarness({tasks: [task], selected: task.session_id, withBindings: true});
  const button = getEl('auto-deploy-toggle');
  const toasts = [];
  let reply;
  scope.activeComputerScope = () => 'one:';
  scope.computerCacheScope = id => id + ':';
  scope.computerSnapshots = new Map([['one', {tasks: [{...task}]}], ['two', {tasks: [{...task}]}]]);
  scope.Tatai.toast = {show: (...args) => toasts.push(args)};
  scope.Tatai.net.request = (url, init) => {
    requests.push({url, init});
    return new Promise(resolve => { reply = resolve; });
  };
  const settle = () => new Promise(resolve => setImmediate(resolve));
  const refresh = (worktree, startedAt) => {
    scope.tasks = scope.applySessionListOverrides([{...task, worktree}], {startedAt});
    scope.showTask();
  };
  scope.showTask();
  const startedAt = Date.now() - 1;
  button.dispatch('click');
  button.dispatch('click');
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, '/api/sessions/wt%2Fui/worktree/settings');
  assert.equal(requests[0].init.method, 'POST');
  assert.deepEqual(JSON.parse(requests[0].init.body), {auto_deploy_after_merge: false});
  assert.equal(button.disabled, true);
  assert.equal(button.getAttribute('aria-pressed'), 'false');
  const newer = {...task.worktree, status: 'merged'};
  refresh(newer, startedAt);
  assert.equal(button.getAttribute('aria-pressed'), 'false');
  assert.equal(scope.tasks[0].worktree.status, 'merged');
  assert.equal(scope.applySessionListOverrides([task], {scope: 'two:'})[0].worktree.auto_deploy_after_merge, undefined);
  assert.equal(scope.archiveSnapshotTasks(scope.tasks)[0].worktree.auto_deploy_after_merge, undefined);
  reply({ok: true, text: async () => '{"ok":true}'});
  await settle();
  refresh(newer, startedAt);
  assert.equal(button.disabled, false);
  assert.equal(button.getAttribute('aria-pressed'), 'false');
  assert.match(toasts.at(-1)[0], /已关闭/);
  assert.equal(scope.computerSnapshots.get('one').tasks[0].worktree.auto_deploy_after_merge, false);
  assert.equal(scope.computerSnapshots.get('two').tasks[0].worktree.auto_deploy_after_merge, undefined);

  button.dispatch('click');
  assert.equal(button.getAttribute('aria-pressed'), 'true');
  refresh({...newer, auto_deploy_after_merge: false, latest_integration_job: {state: 'merged'}}, startedAt);
  reply({ok: false, status: 403, text: async () => '{"error":"保存被拒绝"}'});
  await settle();
  assert.equal(button.getAttribute('aria-pressed'), 'false');
  assert.equal(button.disabled, false);
  assert.equal(scope.tasks[0].worktree.latest_integration_job.state, 'merged');
  assert.match(toasts.at(-1)[0], /保存被拒绝/);
});

test('project view allows collapsing the folder of the currently open session via header click and collapse-all', () => {
  const tasks = [
    {session_id: 'bbbb1001-0000-4000-8000-000000000001', provider: 'codex', project_name: 'Alpha', project_root: '/work/alpha', title: '正在查看的会话', status: 'completed', updated_at: 500, last_activity_at: 500, pinned: false},
    {session_id: 'bbbb1002-0000-4000-8000-000000000002', provider: 'claude', project_name: 'Beta', project_root: '/work/beta', title: '其他项目会话', status: 'completed', updated_at: 400, last_activity_at: 400, pinned: false},
  ];
  const h = createHarness({tasks, selected: tasks[0].session_id, withBindings: true});
  h.scope.setListMode('project');

  const getGroups = () => h.getEl('list').querySelectorAll('.project-group');
  assert.equal(getGroups().length, 2);
  assert.equal(getGroups()[0].classList.contains('collapsed'), false);

  // Clicking the folder header of the active session collapses it immediately while keeping selection intact
  getGroups()[0].querySelector('.project-head').dispatch('click');
  assert.equal(getGroups()[0].classList.contains('collapsed'), true, 'active session project group must collapse on click');
  assert.equal(getGroups()[0].querySelector('.project-head').getAttribute('aria-expanded'), 'false');
  assert.equal(getGroups()[0].querySelector('.project-children'), null);
  assert.equal(h.scope.selected, tasks[0].session_id, 'collapsing project folder must not clear active session');
  assert.equal(getGroups()[1].classList.contains('collapsed'), false);

  // Clicking again re-expands it
  getGroups()[0].querySelector('.project-head').dispatch('click');
  assert.equal(getGroups()[0].classList.contains('collapsed'), false);
  assert.equal(getGroups()[0].querySelector('.project-head').getAttribute('aria-expanded'), 'true');
  assert.ok(getGroups()[0].querySelector('.project-children'));

  // Collapse-all collapses every project folder including the active session folder
  h.scope.setAllProjects(true);
  for (const group of getGroups()) {
    assert.equal(group.classList.contains('collapsed'), true, 'collapse-all must collapse all folders including active session');
    assert.equal(group.querySelector('.project-children'), null);
  }
  assert.equal(h.scope.selected, tasks[0].session_id);

  // Expand-all restores all folders
  h.scope.setAllProjects(false);
  for (const group of getGroups()) {
    assert.equal(group.classList.contains('collapsed'), false);
    assert.ok(group.querySelector('.project-children'));
  }
});

test('code blocks render language + copy button, collapse > 28 lines, and keep user expand state across switches', async () => {
  const longCode = Array.from({length: 35}, (_, i) => `const line_${i + 1} = ${i + 1};`).join('\n');
  const md = '说明文字\n\n```javascript\n' + longCode + '\n```';
  const h = createHarness({
    tasks: [
      {session_id: 'cccc0001-0000-4000-8000-000000000001', provider: 'codex', title: 'Code Session'},
      {session_id: 'cccc0002-0000-4000-8000-000000000002', provider: 'claude', title: 'Other Session'},
    ],
    selected: 'cccc0001-0000-4000-8000-000000000001',
  });
  h.scope.serverMessages = [
    {role: 'assistant', phase: 'final_answer', text: md, timestamp: '2026-11-22T10:00:00Z'},
  ];
  h.scope.renderConversation();

  const wrap = h.getEl('messages').querySelector('.code-block-wrap');
  assert.ok(wrap, 'code block must be wrapped in .code-block-wrap');
  assert.equal(wrap.querySelector('.code-block-lang').textContent, 'javascript');
  assert.ok(wrap.classList.contains('is-collapsed'), '35-line code block must start collapsed');

  // Copy button copies exact raw code and updates label
  const copyBtn = wrap.querySelector('.code-copy-btn');
  assert.equal(copyBtn.textContent, '复制');
  copyBtn.dispatch('click');
  await new Promise(r => setTimeout(r, 10));
  assert.equal(h.copiedTexts[0].trim(), longCode);
  assert.equal(copyBtn.textContent, '已复制');

  // Expand long code block
  const foldBtn = wrap.querySelector('.code-fold-toggle');
  assert.equal(foldBtn.textContent, '展开全部（共 35 行）');
  assert.equal(foldBtn.getAttribute('aria-expanded'), 'false');
  foldBtn.dispatch('click');
  assert.equal(wrap.classList.contains('is-collapsed'), false);
  assert.equal(foldBtn.textContent, '收起');
  assert.equal(foldBtn.getAttribute('aria-expanded'), 'true');

  // Simulate switching away to another session and returning (clears messageNodes cache!)
  h.scope.selected = 'cccc0002-0000-4000-8000-000000000002';
  h.scope.messageNodes.clear();
  h.scope.serverMessages = [{role: 'user', text: '另一条会话'}];
  h.scope.renderConversation();

  h.scope.selected = 'cccc0001-0000-4000-8000-000000000001';
  h.scope.messageNodes.clear();
  h.scope.serverMessages = [
    {role: 'assistant', phase: 'final_answer', text: md, timestamp: '2026-11-22T10:00:00Z'},
    {role: 'assistant', phase: 'final_answer', text: '新增流式消息', timestamp: '2026-11-22T10:00:05Z'},
  ];
  h.scope.renderConversation();

  const restoredWrap = h.getEl('messages').querySelector('.code-block-wrap');
  assert.equal(restoredWrap.classList.contains('is-collapsed'), false, 'manual expand state must survive session switch and streaming');
  assert.equal(restoredWrap.querySelector('.code-fold-toggle').textContent, '收起');

  // Long process log entry (> 28 lines) also auto-collapses and preserves expand state
  const longProc = Array.from({length: 34}, (_, i) => `log line ${i + 1}`).join('\n');
  h.scope.serverMessages = [
    {role: 'assistant', phase: 'commentary', text: longProc, timestamp: '2026-11-22T10:01:00Z'},
  ];
  h.scope.messageNodes.clear();
  h.scope.renderConversation();
  const procText = h.getEl('messages').querySelector('.process-text.collapsible-output');
  assert.ok(procText, 'long process entry must render inside .collapsible-output');
  assert.equal(procText.classList.contains('is-collapsed'), true);
  const procFoldBtn = h.getEl('messages').querySelector('.output-fold-toggle');
  assert.equal(procFoldBtn.textContent, '展开全部（共 34 行）');
  procFoldBtn.dispatch('click');
  assert.equal(procText.classList.contains('is-collapsed'), false);
  assert.equal(procFoldBtn.textContent, '收起');
});

const MERMAID_DATA_URL = 'data:image/svg+xml;charset=utf-8,%3Csvg%2F%3E';

test('Mermaid flowchart previews by default, toggles source and folding, zooms, copies, and remembers the view', async () => {
  const sessionId = 'cccc0003-0000-4000-8000-000000000003';
  const h = createHarness({selected: sessionId, tasks: [{session_id: sessionId, provider: 'codex'}]});
  const rawCode = 'flowchart TD\n' + Array.from({length: 30}, (_, i) => `  A${i} --> A${i + 1}`).join('\n') + '\n';
  const renderCalls = [];
  const lightboxCalls = [];
  h.scope.Tatai.mermaid = {
    render(source) {
      renderCalls.push(source);
      return {ok: true, diagramLabel: '流程图', dataUrl: MERMAID_DATA_URL, width: 640.4, height: 480.6};
    },
  };
  h.scope.openLightbox = (...args) => lightboxCalls.push(args);
  h.scope.serverMessages = [{role: 'assistant', phase: 'final_answer', text: '```mermaid\n' + rawCode + '```'}];
  h.scope.renderConversation();

  const messages = h.getEl('messages');
  const wrap = messages.querySelector('.code-block-wrap');
  const bar = wrap.querySelector('.code-block-bar');
  const actions = bar.querySelector('.code-block-actions');
  const viewSwitch = actions.querySelector('.mermaid-view-switch');
  const [previewBtn, sourceBtn] = viewSwitch.querySelectorAll('.mermaid-view-btn');
  const zoomBtn = actions.querySelector('.mermaid-zoom-btn');
  const copyBtn = actions.querySelector('.code-copy-btn');
  const stage = wrap.querySelector('.mermaid-preview-stage');
  const trigger = stage.querySelector('.mermaid-preview-trigger');
  const img = trigger.querySelector('img.mermaid-preview-img');
  const pre = wrap.querySelector('pre');
  const foldBtn = wrap.querySelector('.code-fold-toggle');

  assert.deepEqual(renderCalls, [rawCode]);
  assert.equal(wrap.classList.contains('has-mermaid-preview'), true);
  assert.equal(bar.querySelector('.code-block-lang').textContent, 'mermaid · 流程图');
  assert.deepEqual(actions.children, [viewSwitch, zoomBtn, copyBtn]);
  assert.equal(viewSwitch.getAttribute('role'), 'group');
  assert.equal(viewSwitch.getAttribute('aria-label'), '切换图表预览与源码');
  assert.equal(previewBtn.textContent, '预览');
  assert.equal(sourceBtn.textContent, '源码');
  assert.equal(img.src, MERMAID_DATA_URL);
  assert.equal(img.alt, 'Mermaid 图表预览');
  assert.equal(img.decoding, 'async');
  assert.equal(img.getAttribute('width'), '640');
  assert.equal(img.getAttribute('height'), '481');

  const assertView = (view) => {
    const isPreview = view === 'preview';
    assert.equal(wrap.dataset.mermaidView, view);
    assert.equal(wrap.classList.contains('is-mermaid-preview'), isPreview);
    assert.equal(stage.hidden, !isPreview);
    assert.equal(pre.hidden, isPreview);
    assert.equal(zoomBtn.hidden, !isPreview);
    assert.equal(foldBtn.hidden, isPreview);
    assert.equal(previewBtn.classList.contains('is-active'), isPreview);
    assert.equal(sourceBtn.classList.contains('is-active'), !isPreview);
    assert.equal(previewBtn.getAttribute('aria-pressed'), String(isPreview));
    assert.equal(sourceBtn.getAttribute('aria-pressed'), String(!isPreview));
  };
  assertView('preview');
  sourceBtn.dispatch('click');
  assertView('source');
  assert.equal(wrap.classList.contains('is-collapsed'), true);
  foldBtn.dispatch('click');
  assert.equal(wrap.classList.contains('is-collapsed'), false);
  previewBtn.dispatch('click');
  assertView('preview');

  trigger.dispatch('click');
  zoomBtn.dispatch('click');
  assert.deepEqual(lightboxCalls, [[MERMAID_DATA_URL, img.alt], [MERMAID_DATA_URL, img.alt]]);
  copyBtn.dispatch('click');
  await new Promise(setImmediate);
  assert.deepEqual(h.copiedTexts, [rawCode]);
  assert.equal(copyBtn.textContent, '已复制');
  clearTimeout(copyBtn.resetTimer);

  sourceBtn.dispatch('click');
  h.scope.messageNodes.clear();
  h.scope.renderConversation();
  const restoredWrap = messages.querySelector('.code-block-wrap');
  assert.notEqual(restoredWrap, wrap);
  assert.equal(restoredWrap.dataset.mermaidView, 'source');
  assert.equal(restoredWrap.querySelector('pre').hidden, false);
  assert.equal(restoredWrap.querySelector('.mermaid-preview-stage').hidden, true);
  assert.equal(restoredWrap.querySelector('.code-fold-toggle').hidden, false);
  assert.deepEqual(renderCalls, [rawCode, rawCode]);
});

test('SVG preview applies width tiers and hides the scroll hint in source view', () => {
  const {scope} = createHarness();
  const container = makeEl('div');
  scope.Tatai.visual = {classifyVisualCodeBlock: lang => lang === 'svg' ? 'svg' : null};
  for (const [width, height, wide, ultra] of [
    [980, 530, true, false],
    [1400, 500, true, true],
    [400, 300, false, false],
  ]) {
    scope.Tatai.visual.sanitizeVisualSvg = () => ({ok: true, dataUrl: MERMAID_DATA_URL, width, height});
    scope.renderMarkdown(container, '```svg\n<svg><rect/></svg>\n```', [], {foldPrefix: String(width)});
    const stage = container.querySelector('.mermaid-preview-stage');
    const img = stage.querySelector('img');
    const hint = container.querySelector('.mermaid-mobile-scroll-hint');
    assert.equal(stage.classList.contains('is-wide-diagram'), wide);
    assert.equal(stage.classList.contains('is-ultra-wide-diagram'), ultra);
    assert.equal(img.getAttribute('width'), String(width));
    assert.equal(img.getAttribute('height'), String(height));
    assert.equal(Boolean(hint), wide);
    if (hint) {
      assert.equal(hint.textContent, '左右滑动查看 · 点图放大');
      assert.equal(hint.hidden, false);
      const [preview, source] = container.querySelectorAll('.mermaid-view-btn');
      source.dispatch('click');
      assert.equal(stage.hidden, true);
      assert.equal(hint.hidden, true);
      preview.dispatch('click');
      assert.equal(stage.hidden, false);
      assert.equal(hint.hidden, false);
    }
  }
});

test('SVG failure stays silent while incomplete and streaming, then appears on completion', () => {
  const sid = 'cccc0003-0000-4000-8000-000000000003';
  const task = {session_id: sid, provider: 'codex', status: 'running'};
  const h = createHarness({selected: sid, tasks: [task]});
  h.scope.Tatai.visual = {
    classifyVisualCodeBlock: lang => lang === 'svg' ? 'svg' : null,
    sanitizeVisualSvg: () => ({ok: false}),
  };
  const message = text => ({role: 'assistant', phase: 'final_answer', text});
  const incomplete = '```svg\n<svg><rect';
  const selector = '.code-block-bar .visual-diagram-status';
  const messages = h.getEl('messages');
  const render = text => {
    h.scope.serverMessages = [message(text)];
    h.scope.renderConversation();
  };
  render(incomplete);
  assert.equal(messages.querySelector(selector), null);
  const bar = messages.querySelector('.code-block-bar');
  assert.equal(bar.classList.contains('has-visual-feedback'), false);
  assert.ok(messages.querySelector('[data-svg-preview-pending]'), 'the unfinished SVG is marked pending');
  const pre = messages.querySelector('.code-block-wrap pre');
  assert.equal(pre.hidden, false);
  assert.ok(messages.querySelector('.code-block-wrap .code-copy-btn'));
  h.scope.tasks[0].status = 'completed';
  h.scope.renderConversation();
  assert.equal(messages.querySelector('.code-block-wrap pre'), pre);
  assert.equal(messages.querySelector(selector).getAttribute('role'), 'status');
  assert.equal(bar.classList.contains('has-visual-feedback'), true);
  assert.equal(messages.querySelector(selector).textContent, 'SVG 渲染失败，已切回源码');
  h.scope.tasks[0].status = 'running';
  render('```svg\n<svg><rect></SVG >\n```');
  assert.equal(messages.querySelector(selector).textContent, 'SVG 渲染失败，已切回源码');
  assert.equal(messages.querySelector('.code-block-bar').classList.contains('has-visual-feedback'), true);
});

test('Markdown file preview supports uppercase MMD fences', () => {
  const {scope} = createHarness();
  scope.Tatai.mermaid = {render: () => ({ok: true, dataUrl: MERMAID_DATA_URL, width: 320, height: 180})};
  const drawer = makeEl('div');
  drawer.className = 'preview-markdown';
  scope.renderMarkdown(drawer, '```MMD\nflowchart LR\nA --> B\n```', [], {inPreview: true});
  assert.equal(drawer.querySelector('.code-block-wrap').dataset.mermaidView, 'preview');
  assert.equal(drawer.querySelector('img.mermaid-preview-img').src, MERMAID_DATA_URL);
  assert.equal(drawer.querySelector('.code-block-lang').textContent, 'mermaid · 图表');
});

test('Mermaid fences retain readable code when rendering is unsupported, throws, or is unavailable', () => {
  const {scope} = createHarness();
  const container = makeEl('div');
  const renderers = [
    [{render: () => ({ok: false, reason: 'unsupported'})}, null],
    [{render: () => { throw new Error('render failed'); }}, '图表渲染失败'],
    [undefined, null],
  ];
  for (const [mermaid, status] of renderers) {
    scope.Tatai.mermaid = mermaid;
    scope.renderMarkdown(container, '```mermaid\nsequenceDiagram\n```');
    const wrap = container.querySelector('.code-block-wrap');
    assert.equal(wrap.classList.contains('has-mermaid-preview'), false);
    assert.equal(wrap.querySelector('.mermaid-preview-stage'), null);
    assert.equal(wrap.querySelector('.code-block-lang').textContent, 'mermaid');
    assert.equal(wrap.querySelector('pre').hidden, false);
    assert.ok(wrap.querySelector('.code-copy-btn'));
    assert.equal(wrap.querySelector('.mermaid-status')?.textContent ?? null, status);
  }
});

test('async Mermaid upgrades visible source into a labeled ultra-wide preview with lightbox', async () => {
  const {scope} = createHarness();
  const container = makeEl('div');
  scope.document.body.append(container);
  const calls = [];
  let resolveRender;
  scope.Tatai.mermaid = {render: source => {
    calls.push(source);
    return new Promise(resolve => { resolveRender = resolve; });
  }};
  const zooms = [];
  scope.openLightbox = (...args) => zooms.push(args);
  const raw = 'sequenceDiagram\nAlice->>Bob: 你好\n';
  scope.renderMarkdown(container, '```mermaid\n' + raw + '```');
  const wrap = container.querySelector('.code-block-wrap');
  const pre = wrap.querySelector('pre');
  assert.deepEqual(calls, [raw]);
  assert.equal(pre.hidden, false);
  assert.equal(wrap.querySelector('.mermaid-preview-stage'), null);
  const status = wrap.querySelector('.code-block-bar .mermaid-status');
  assert.equal(status.textContent, '图表加载中…');
  assert.equal(status.getAttribute('role'), 'status');
  assert.equal(wrap.querySelector('.mermaid-retry-btn').hidden, true);
  resolveRender({ok: true, dataUrl: MERMAID_DATA_URL, diagramLabel: '时序图', width: 1700, height: 430});
  await new Promise(setImmediate);
  const stage = wrap.querySelector('.mermaid-preview-stage');
  const hint = wrap.querySelector('.mermaid-mobile-scroll-hint');
  const trigger = stage.querySelector('.mermaid-preview-trigger');
  assert.equal(wrap.querySelector('.mermaid-status'), null);
  assert.equal(wrap.querySelector('.code-block-lang').textContent, 'mermaid · 时序图');
  assert.equal(stage.classList.contains('is-wide-diagram'), true);
  assert.equal(stage.classList.contains('is-ultra-wide-diagram'), true);
  assert.equal(hint.textContent, '左右滑动查看 · 点图放大');
  assert.equal(hint.hidden, false);
  assert.equal(pre.hidden, true);
  assert.equal(trigger.getAttribute('aria-label'), '放大查看图表');
  trigger.dispatch('click');
  assert.deepEqual(zooms, [[MERMAID_DATA_URL, 'Mermaid 图表预览']]);
  wrap.querySelectorAll('.mermaid-view-btn')[1].dispatch('click');
  assert.equal(hint.hidden, true);
  assert.equal(stage.hidden, true);
  assert.equal(pre.hidden, false);
});

test('async Mermaid leaves failures readable and discards late results for detached blocks', async () => {
  const {scope} = createHarness();
  const container = makeEl('div');
  scope.document.body.append(container);
  const source = '```mermaid\nstateDiagram-v2\n```';
  for (const [render, status] of [
    [() => Promise.resolve({ok: false, reason: 'syntax'}), '图表语法异常'],
    [() => Promise.reject(new Error('render failed')), '图表渲染失败'],
    [() => Promise.resolve({ok: false, reason: 'unsupported'}), null],
  ]) {
    scope.Tatai.mermaid = {render};
    scope.renderMarkdown(container, source);
    const wrap = container.querySelector('.code-block-wrap');
    await new Promise(setImmediate);
    assert.equal(wrap.querySelector('.mermaid-preview-stage'), null);
    assert.equal(wrap.querySelector('pre').hidden, false);
    assert.equal(wrap.querySelector('.code-block-lang').textContent, 'mermaid');
    assert.equal(wrap.querySelector('.mermaid-status')?.textContent ?? null, status);
    assert.equal(Boolean(wrap.querySelector('.mermaid-retry-btn')), Boolean(status));
  }
  let resolveRender;
  scope.Tatai.mermaid = {render: () => new Promise(resolve => { resolveRender = resolve; })};
  scope.renderMarkdown(container, source);
  const detached = container.querySelector('.code-block-wrap');
  container.remove();
  assert.equal(detached.isConnected, false);
  resolveRender({ok: true, dataUrl: MERMAID_DATA_URL, diagramLabel: '状态图', width: 320, height: 180});
  await new Promise(setImmediate);
  assert.equal(detached.querySelector('.mermaid-preview-stage'), null);
  assert.equal(detached.querySelector('pre').hidden, false);
});

test('Mermaid timeout keeps source visible and clicking retry upgrades it to preview', async () => {
  const {scope} = createHarness();
  const container = makeEl('div');
  scope.document.body.append(container);
  const attempts = [];
  const raw = 'flowchart TD\nA --> B\n';
  scope.Tatai.mermaid = {render: source => {
    assert.equal(source, raw);
    return new Promise(resolve => attempts.push(resolve));
  }};
  scope.renderMarkdown(container, '```mermaid\n' + raw + '```');
  const bar = container.querySelector('.code-block-bar');
  const status = bar.querySelector('.mermaid-status');
  const retry = bar.querySelector('.mermaid-retry-btn');
  const pre = container.querySelector('pre');
  attempts[0]({ok: false, reason: 'timeout'});
  await new Promise(setImmediate);
  assert.equal(status.textContent, '图表加载超时');
  assert.equal(retry.textContent, '重试');
  assert.equal(retry.hidden, false);
  assert.equal(pre.hidden, false);

  retry.dispatch('click');
  retry.dispatch('click');
  assert.equal(attempts.length, 2);
  assert.equal(retry.hidden, true);
  assert.equal(status.textContent, '图表加载中…');
  attempts[1]({ok: true, dataUrl: MERMAID_DATA_URL, width: 320, height: 180});
  await new Promise(setImmediate);
  assert.equal(container.querySelector('.code-block-wrap').dataset.mermaidView, 'preview');
  assert.equal(container.querySelector('img.mermaid-preview-img').src, MERMAID_DATA_URL);
  assert.equal(bar.querySelector('.mermaid-feedback'), null);
  assert.equal(pre.hidden, true);
});

test('streaming Mermaid debounces the newest message and mounts cached renders synchronously', async () => {
  const sid = 'cccc0003-0000-4000-8000-000000000003';
  const h = createHarness({selected: sid, tasks: [{session_id: sid, provider: 'codex', status: 'running'}]});
  const calls = [];
  const timers = new Map();
  let nextTimer = 0;
  let cached = null;
  let warmups = 0;
  h.scope.setTimeout = (fn, ms) => { timers.set(++nextTimer, {fn, ms}); return nextTimer; };
  h.scope.clearTimeout = id => timers.delete(id);
  h.scope.Tatai.mermaid = {
    getCached: () => cached,
    isSupported: source => source.startsWith('flowchart LR'),
    warmup: () => { warmups++; },
    render(source) {
      calls.push(source);
      cached = {ok: true, dataUrl: MERMAID_DATA_URL, diagramLabel: '流程图', width: 960, height: 480};
      return Promise.resolve(cached);
    },
  };
  h.scope.serverMessages = [{
    role: 'assistant', phase: 'final_answer',
    text: '```js\nlet a = 1\n```\n\n```mermaid\nunsupported diagram\n```',
  }];
  h.scope.renderConversation();
  assert.equal(warmups, 0);
  assert.equal(calls.length, 0);
  const item = text => ({role: 'assistant', phase: 'final_answer', text: '```mermaid\nflowchart LR\n' + text + '\n```'});
  h.scope.serverMessages = [item('A -->')];
  h.scope.renderConversation();
  const messages = h.getEl('messages');
  const first = messages.querySelector('.code-block-wrap');
  assert.equal(warmups, 1, 'prewarms before the first debounced render');
  assert.equal(first.querySelector('pre').hidden, false);
  assert.deepEqual([...timers.values()].map(timer => timer.ms), [180]);
  h.scope.serverMessages = [item('A --> B')];
  h.scope.renderConversation();
  assert.equal(first.isConnected, false);
  assert.deepEqual(calls, []);
  assert.deepEqual([...timers.keys()], [2]);
  const timer = timers.get(2);
  timers.delete(2);
  timer.fn();
  await new Promise(setImmediate);
  assert.deepEqual(calls, ['flowchart LR\nA --> B\n']);
  const stage = messages.querySelector('.mermaid-preview-stage');
  assert.equal(stage.classList.contains('is-wide-diagram'), true);
  assert.equal(stage.classList.contains('is-ultra-wide-diagram'), false);
  h.scope.messageNodes.clear();
  h.scope.renderConversation();
  assert.ok(messages.querySelector('.mermaid-preview-stage'));
  assert.equal(timers.size, 0);
  assert.equal(calls.length, 1);
  assert.equal(warmups, 2, 'a cached render does not request another warmup');
});

test('formal final_answer and user messages render in full without 48-line truncation while commentary and code blocks still fold', () => {
  const longProposal = Array.from({length: 70}, (_, i) => `方案条目 ${i + 1}：${'详细说明内容'.repeat(12)}`).join('\n');
  const longUser = Array.from({length: 60}, (_, i) => `用户需求第 ${i + 1} 条`).join('\n');
  const longProc = Array.from({length: 34}, (_, i) => `process log line ${i + 1}`).join('\n');
  const h = createHarness({
    tasks: [{session_id: 'cccc0003-0000-4000-8000-000000000003', provider: 'antigravity', title: 'Long Proposal'}],
    selected: 'cccc0003-0000-4000-8000-000000000003',
  });
  h.scope.serverMessages = [
    {role: 'user', text: longUser, timestamp: '2026-11-23T04:00:00Z'},
    {role: 'assistant', phase: 'commentary', text: longProc, timestamp: '2026-11-23T04:01:00Z'},
    {role: 'assistant', phase: 'final_answer', text: longProposal, timestamp: '2026-11-23T04:02:00Z'},
  ];
  h.scope.renderConversation();

  const messagesEl = h.getEl('messages');
  const userSection = messagesEl.querySelector('section.message.user');
  const assistantSections = messagesEl.querySelectorAll('section.message.assistant');
  const finalSection = assistantSections.find(el => !el.classList.contains('process'));
  const processSection = assistantSections.find(el => el.classList.contains('process'));
  assert.ok(userSection, 'user section must render');
  assert.ok(finalSection, 'formal final_answer section must render');
  assert.ok(processSection, 'commentary process section must render');

  assert.equal(Boolean(userSection.querySelector('.output-fold-toggle')), false, 'user message must not be truncated by output-fold-toggle');
  assert.equal(Boolean(userSection.querySelector('.collapsible-output')), false, 'user message must not get .collapsible-output');
  assert.equal(Boolean(finalSection.querySelector('.output-fold-toggle')), false, '70-line final_answer must not be truncated by output-fold-toggle');
  assert.equal(Boolean(finalSection.querySelector('.collapsible-output')), false, '70-line final_answer must not get .collapsible-output');

  const procText = processSection.querySelector('.process-text.collapsible-output');
  assert.ok(procText, '34-line commentary process entry must still render inside .collapsible-output');
  assert.equal(procText.classList.contains('is-collapsed'), true);
  const procFoldBtn = processSection.querySelector('.output-fold-toggle');
  assert.ok(procFoldBtn, '34-line commentary process entry must still have .output-fold-toggle');
  assert.equal(procFoldBtn.textContent, '展开全部（共 34 行）');
});

test('unified tool_steps display renders consistently and collapses long step lists', () => {
  const steps = [
    {name: 'exec_command', kind: 'command', summary: 'make test', count: 2},
    {name: 'Read', kind: 'read', summary: 'routes.py', count: 1},
    {name: 'apply_patch', kind: 'edit', summary: 'sessions.py', count: 1},
    {name: 'Grep', kind: 'search', summary: 'handle_pin', count: 1},
    {name: 'search_web', kind: 'web', summary: 'CSP rules', count: 1},
  ];
  const h = createHarness({
    tasks: [{session_id: 'dddd0001-0000-4000-8000-000000000001', provider: 'antigravity', title: 'Tool Steps'}],
    selected: 'dddd0001-0000-4000-8000-000000000001',
  });
  h.scope.serverMessages = [
    {role: 'assistant', phase: 'commentary', text: '调用 `exec_command`：make test ×2', tool_steps: steps, timestamp: '2026-11-22T10:00:01Z'},
    {role: 'assistant', phase: 'final_answer', text: '全部完成', tool_steps: [{name: 'Bash', kind: 'command', summary: 'git status', count: 1}], timestamp: '2026-11-22T10:00:05Z'},
  ];
  h.scope.renderConversation();

  const procSteps = h.getEl('messages').querySelector('.process-entry .tool-steps');
  assert.ok(procSteps);
  const visibleRows = procSteps.querySelectorAll('.tool-step');
  assert.equal(visibleRows.length, 5);
  assert.equal(visibleRows[0].querySelector('.tool-kind').textContent, '命令');
  assert.equal(visibleRows[0].querySelector('.tool-name').textContent, 'exec_command');
  assert.equal(visibleRows[0].querySelector('.tool-count').textContent, '×2');
  // Legacy raw summary text should not be duplicated alongside structured tool_steps
  assert.equal(h.getEl('messages').querySelector('.process-content').querySelectorAll('p').length, 0);

  // Extra step (>4) starts hidden and expands on click
  const extra = procSteps.querySelector('.tool-steps-extra');
  const toggle = procSteps.querySelector('.tool-fold-toggle');
  assert.equal(extra.hidden, true);
  assert.equal(toggle.textContent, '展开其余 1 项工具调用');
  toggle.dispatch('click');
  assert.equal(extra.hidden, false);
  assert.equal(toggle.textContent, '收起工具调用');

  // Final answer tool_steps sits inside collapsible details
  const finalFold = h.getEl('messages').querySelector('.tool-steps-fold');
  assert.ok(finalFold);
  assert.match(finalFold.querySelector('summary').textContent, /已调用 1 项工具/);
});

test('in-conversation keyword search highlights matches, jumps prev/next, auto-unfolds hidden hits, and cleans up', () => {
  const longCode = Array.from({length: 32}, (_, i) => i === 30 ? 'const targetToken = "NeedleInCode";' : `const v${i} = ${i};`).join('\n');
  const h = createHarness({
    tasks: [{session_id: 'eeee0001-0000-4000-8000-000000000001', provider: 'codex', title: 'Search Chat'}],
    selected: 'eeee0001-0000-4000-8000-000000000001',
    withBindings: true,
  });
  h.scope.finalOnly = true; // Process details starts closed!
  h.scope.serverMessages = [
    {role: 'user', text: '请帮我找 Needle 关键字'},
    {role: 'assistant', phase: 'commentary', text: '在过程里发现了 needle 线索', timestamp: '2026-11-22T10:00:01Z'},
    {role: 'assistant', phase: 'final_answer', text: '```js\n' + longCode + '\n```', timestamp: '2026-11-22T10:00:05Z'},
  ];
  h.scope.renderConversation();

  const procDetails = h.getEl('messages').querySelector('.process-details');
  const codeWrap = h.getEl('messages').querySelector('.code-block-wrap');
  assert.equal(procDetails.open, false);
  assert.equal(codeWrap.classList.contains('is-collapsed'), true);

  // Open chat search via Cmd+F
  const evF = h.scope.dispatchWindow('keydown', {key: 'f', metaKey: true, target: makeEl('body')});
  assert.equal(evF.defaultPrevented, true);
  assert.equal(h.getEl('chat-search-bar').hidden, false);

  // Type search query
  const searchInput = h.getEl('chat-search-input');
  searchInput.value = 'needle';
  searchInput.dispatch('input');
  const marks = h.getEl('messages').querySelectorAll('mark.chat-search-hit');
  assert.equal(marks.length, 3);
  assert.equal(h.getEl('chat-search-count').textContent, '当前第 1 / 3 处');
  assert.ok(marks[0].classList.contains('is-active'));

  // Next jumps to hit #2 inside closed <details> and auto-opens it
  h.getEl('chat-search-next').dispatch('click');
  assert.equal(h.getEl('chat-search-count').textContent, '当前第 2 / 3 处');
  assert.ok(marks[1].classList.contains('is-active'));
  assert.equal(procDetails.open, true, 'navigating to hit inside closed process details must auto-open it');

  // Next jumps to hit #3 inside collapsed code block and auto-expands it
  h.getEl('chat-search-next').dispatch('click');
  assert.equal(h.getEl('chat-search-count').textContent, '当前第 3 / 3 处');
  assert.ok(marks[2].classList.contains('is-active'));
  assert.equal(codeWrap.classList.contains('is-collapsed'), false, 'navigating to hit inside collapsed code block must auto-expand it');

  // Prev steps back to hit #2
  h.getEl('chat-search-prev').dispatch('click');
  assert.equal(h.getEl('chat-search-count').textContent, '当前第 2 / 3 处');

  // Zero-match query
  searchInput.value = 'absolutely_no_match_xyz';
  searchInput.dispatch('input');
  assert.equal(h.getEl('messages').querySelectorAll('mark.chat-search-hit').length, 0);
  assert.equal(h.getEl('chat-search-count').textContent, '无匹配（0 / 0）');
  assert.equal(h.getEl('chat-search-next').disabled, true);

  // Close cleans up marks and hides bar
  searchInput.value = 'needle';
  searchInput.dispatch('input');
  assert.equal(h.getEl('messages').querySelectorAll('mark.chat-search-hit').length, 3);
  h.getEl('chat-search-close').dispatch('click');
  assert.equal(h.getEl('chat-search-bar').hidden, true);
  assert.equal(h.getEl('messages').querySelectorAll('mark.chat-search-hit').length, 0);
});

test('page HTML includes search box, pin toggle, and in-chat search bar without inline handlers', () => {
  const html = page();
  for (const id of ['task-search', 'task-search-clear', 'task-search-cancel', 'pin-task', 'chat-search-toggle', 'chat-search-bar', 'chat-search-input', 'chat-search-count', 'chat-search-prev', 'chat-search-next', 'chat-search-close']) {
    assert.match(html, new RegExp(`id="${id}"`), `page must contain #${id}`);
  }
  // Keep the opening tags while ignoring JavaScript variables and CSS declarations.
  const markup = html.replace(/(<(script|style)\b[^>]*>)[\s\S]*?(<\/\2>)/gi, '$1$3');
  assert.doesNotMatch(markup, /<[a-z][^>]*\son[a-z]+\s*=/i, 'must not contain inline event handlers');
  assert.match(markup, /<svg class="sidebar-search-icon"[^>]*aria-hidden="true"><circle/);
  assert.doesNotMatch(markup, /⌕|<[a-z][^>]*\sstyle\s*=/i);
});

test('mobile search replaces the toolbar and keeps conversation search in one row', () => {
  const html = page();
  assert.match(html, /\.sidebar-search-toggle\{[^}]*display:inline-flex;align-items:center/);
  assert.match(html, /\.sidebar:is\(\.is-search-open,:has\(#sidebar-search:not\(\[hidden\]\)\)\):not\(:has\(#sidebar-search\[hidden\]\)\) > \.brand\{display:none\}/);
  assert.match(html, /\.sidebar-search\{order:-1;gap:6px;padding:8px 14px 6px\}/);
  assert.match(html, /\.sidebar-search-cancel\{display:none\}/);
  assert.match(html, /\.sidebar-search-cancel\{display:inline-flex/);
  assert.match(html, /\.chat-search-bar\{[^}]*flex-wrap:nowrap;align-items:center/);
  assert.match(html, /\.chat-search-bar input\{flex:1;min-width:0;[^}]*border-radius:999px/);
  assert.match(html, /\.chat-search-count:empty\{display:none\}/);
});

test('compiled CSS in assets/dashboard.html enforces horizontal containment on bubbles, code blocks, and detail panes', () => {
  const styleMatch = /<style>([\s\S]*?)<\/style>/.exec(builtHtml);
  assert.ok(styleMatch, 'built assets/dashboard.html must contain an inline <style> block');
  // Strip @media blocks so assertions strictly verify top-level desktop rules.
  const css = styleMatch[1].replace(/@media[^{]*\{(?:[^{}]*\{[^}]*\})*[^}]*\}/g, '');

  const ruleBody = (selector) => {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const re = new RegExp(`(?:^|\\n)\\s*${escaped}\\s*\\{([^}]*)\\}`, 'g');
    const bodies = [];
    let m;
    while ((m = re.exec(css))) bodies.push(m[1]);
    assert.ok(bodies.length > 0, `compiled CSS must define top-level rule for ${selector}`);
    return bodies.join(';');
  };
  const hasDecl = (body, prop, value) => {
    const p = prop.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const v = value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return new RegExp(`(?:^|;)\\s*${p}\\s*:\\s*${v}\\s*(?:;|$)`).test(body);
  };

  assert.ok(hasDecl(ruleBody('.detail'), 'overflow-x', 'hidden'), '.detail must enforce overflow-x:hidden');
  assert.ok(hasDecl(ruleBody('.conversation'), 'overflow-x', 'hidden'), '.conversation must enforce overflow-x:hidden');

  const innerBody = ruleBody('.conversation-inner');
  assert.ok(hasDecl(innerBody, 'width', '100%'), '.conversation-inner must enforce width:100%');
  assert.ok(hasDecl(innerBody, 'min-width', '0'), '.conversation-inner must enforce min-width:0');

  const userMsgBody = ruleBody('.message.user');
  assert.ok(hasDecl(userMsgBody, 'min-width', '0'), '.message.user must enforce min-width:0');

  const userBubbleBody = ruleBody('.message.user .bubble');
  assert.ok(hasDecl(userBubbleBody, 'max-width', '100%'), '.message.user .bubble must enforce max-width:100%');
  assert.ok(hasDecl(userBubbleBody, 'min-width', '0'), '.message.user .bubble must enforce min-width:0');

  const assistantBubbleBody = ruleBody('.message.assistant:not(.process) .bubble');
  assert.ok(hasDecl(assistantBubbleBody, 'max-width', '100%'), '.message.assistant:not(.process) .bubble must enforce max-width:100%');
  assert.ok(hasDecl(assistantBubbleBody, 'min-width', '0'), '.message.assistant:not(.process) .bubble must enforce min-width:0');

  const preBody = ruleBody('.markdown pre,.process-content pre');
  assert.ok(hasDecl(preBody, 'max-width', '100%'), '.markdown pre,.process-content pre must enforce max-width:100%');
  assert.ok(hasDecl(preBody, 'overflow-x', 'auto'), '.markdown pre,.process-content pre must enforce overflow-x:auto');

  const codeWrapBody = ruleBody('.code-block-wrap');
  assert.ok(hasDecl(codeWrapBody, 'max-width', '100%'), '.code-block-wrap must enforce max-width:100%');
  assert.ok(hasDecl(codeWrapBody, 'min-width', '0'), '.code-block-wrap must enforce min-width:0');

  const codeWrapPreBody = ruleBody('.code-block-wrap pre');
  assert.ok(hasDecl(codeWrapPreBody, 'max-width', '100%'), '.code-block-wrap pre must enforce max-width:100%');
  assert.ok(hasDecl(codeWrapPreBody, 'overflow-x', 'auto'), '.code-block-wrap pre must enforce overflow-x:auto');
});

test('running session with needs_input renders amber pending badge in list and is not double-counted in 运行中', () => {
  const tasks = [
    {session_id: 'bbbb0001-0000-4000-8000-000000000001', provider: 'antigravity', project_name: 'eat', title: 'eat问题优化', status: 'running', needs_input: true, updated_at: 300, last_activity_at: 300},
    {session_id: 'bbbb0002-0000-4000-8000-000000000002', provider: 'claude', project_name: 'notes', title: '便签交互优化', status: 'completed', updated_at: 290, last_activity_at: 290},
  ];
  const h = createHarness({tasks});
  h.scope.renderList();

  const listEl = h.getEl('list');
  const statusSlot = h.getEl('status-filters-slot');
  const statusBtns = statusSlot.querySelectorAll('.status-filter');
  const runningBtn = statusBtns.find((b) => b.dataset.status === 'running');
  const pendingBtn = statusBtns.find((b) => b.dataset.status === 'pending');
  assert.ok(runningBtn && pendingBtn);
  assert.equal(runningBtn.querySelector('.filter-count'), null, 'pending-input task must not be double-counted in 运行中');
  assert.equal(pendingBtn.querySelector('.filter-count')?.textContent, '1', '待处理 must count needs_input task');

  const firstRow = listEl.querySelector('a.task');
  assert.ok(firstRow.querySelector('.ask-dot'), 'needs_input running row must render amber .ask-dot instead of blue spinner');
  assert.equal(firstRow.querySelector('.spin-dot'), null, 'needs_input running row must not render blue .spin-dot');
  assert.equal(firstRow.querySelector('.state-tag')?.textContent, '等待你处理');
  assert.ok(firstRow.querySelector('.state-tag')?.classList.contains('approval'), 'state-tag must use amber approval style');

  h.scope.setStatusFilter('running');
  assert.equal(listEl.querySelectorAll('a.task').length, 0, '运行中 filter must not list paused needs_input task');
  h.scope.setStatusFilter('pending');
  assert.equal(listEl.querySelectorAll('a.task').length, 1, '待处理 filter must list needs_input task');
});

test('running view keeps 刚完成 after opening a session and switching away until 已读 is clicked', async () => {
  const tasks = [
    {session_id: 'cccc0001-0000-4000-8000-000000000001', provider: 'antigravity', project_name: 'proj', title: '任务A', status: 'running', unread: false, updated_at: 300, last_activity_at: 300},
    {session_id: 'cccc0002-0000-4000-8000-000000000002', provider: 'codex', project_name: 'proj', title: '任务B', status: 'running', unread: false, updated_at: 290, last_activity_at: 290},
  ];
  const h = createHarness({tasks});
  const [taskA, taskB] = h.scope.tasks;
  h.scope.setStatusFilter('running');
  const listEl = h.getEl('list');
  assert.equal(listEl.querySelectorAll('a.task').length, 2);
  assert.equal(listEl.querySelector('.recent-finished-group'), null);

  Object.assign(taskA, {status: 'completed', unread: true, updated_at: 310});
  h.scope.renderList();
  const runningBtn = h.getEl('status-filters-slot').querySelectorAll('.status-filter').find((b) => b.dataset.status === 'running');
  assert.equal(runningBtn.querySelector('.filter-count')?.textContent, '1', 'badge counts only actively running tasks');
  const recentGroup = listEl.querySelector('.recent-finished-group');
  assert.ok(recentGroup, 'finished task must move into 刚完成 section');
  assert.equal(recentGroup.querySelectorAll('a.task').length, 1);
  const runningRows = () => listEl.children.filter((el) => el.className !== 'status-filters' && el.className !== 'archived-banner');
  assert.equal(runningRows()[0], recentGroup, '刚完成 must render at the top of the running view');
  assert.equal(runningRows()[1]?.dataset?.sessionId, taskB.session_id, 'running tasks must render below 刚完成');

  taskB.pinned = true;
  taskB.pinned_at = 320;
  h.scope.renderList();
  assert.equal(runningRows()[0]?.className, 'recent-finished-group', '刚完成 must stay above pinned running tasks');
  assert.equal(runningRows()[1]?.className, 'pinned-group');
  h.scope.setListMode('project');
  assert.equal(runningRows()[0]?.className, 'recent-finished-group', '刚完成 must stay at top in project mode too');
  assert.equal(runningRows()[1]?.className, 'pinned-group');
  taskB.pinned = false;
  h.scope.setListMode('recent');
  assert.equal(runningRows()[0]?.className, 'recent-finished-group');
  assert.equal(runningRows()[1]?.dataset?.sessionId, taskB.session_id);

  recentGroup.querySelector('a.task').dispatch('click');
  assert.equal(h.scope.selected, taskA.session_id);
  await h.scope.markRead(taskA.session_id);
  assert.equal(taskA.unread, false);
  assert.ok(listEl.querySelector('.recent-finished-group a.task.selected'));

  listEl.querySelectorAll('.task-swipe').find(row => row.dataset.sessionId === taskB.session_id)
    .querySelector('a.task').dispatch('click');
  assert.equal(h.scope.selected, taskB.session_id);
  h.scope.renderList();

  const retainedRow = listEl.querySelector('.recent-finished-group .task-swipe');
  assert.equal(retainedRow?.dataset.sessionId, taskA.session_id, 'switching sessions must retain the read session');
  const read = retainedRow.querySelector('.mark-read');
  assert.equal(read?.textContent, '已读');
  assert.equal(read.title, '标为已读并从「刚完成」移除');
  assert.equal(retainedRow.querySelector('.swipe-read')?.textContent, '已读');
  const event = read.dispatch('click');
  assert.ok(event.defaultPrevented && event.propagationStopped);
  assert.equal(listEl.querySelector('.recent-finished-group'), null, 'clicking 已读 must dismiss the row immediately');
  assert.deepEqual(h.requests.map(({url}) => url), ['/api/sessions/' + taskA.session_id + '/read'],
    'dismissing an already read session must not send another request');
  assert.equal(h.scope.selected, taskB.session_id);
});

test('recently finished sessions can be dismissed using the swipe tray or row action', () => {
  for (const selector of ['.swipe-read', '.mark-read']) {
    const h = createHarness({tasks: [
      {session_id: 'cccc0003-0000-4000-8000-000000000003', title: '新完成会话', status: 'running', updated_at: 300},
    ]});
    const [task] = h.scope.tasks;
    const listEl = h.getEl('list');
    h.scope.setStatusFilter('running');
    Object.assign(task, {status: 'completed', unread: true});
    h.scope.renderList();
    assert.ok(listEl.querySelector('.recent-finished-group'));

    const read = listEl.querySelector(selector);
    assert.equal(read?.textContent, '已读');
    const event = read.dispatch('click');
    assert.ok(event.defaultPrevented && event.propagationStopped);
    assert.equal(task.unread, false);
    assert.equal(h.requests.length, 1);
    assert.equal(h.requests[0].url, '/api/sessions/' + task.session_id + '/read');
    h.scope.setStatusFilter('running');
    assert.equal(listEl.querySelector('.recent-finished-group'), null);
  }
});

test('recently finished sessions leave 刚完成 on clear, restart, archive, or removal', async () => {
  const h = createHarness({tasks: [
    {session_id: 'cccc0004-0000-4000-8000-000000000004', title: '任务A', status: 'running', updated_at: 300},
    {session_id: 'cccc0005-0000-4000-8000-000000000005', title: '任务B', status: 'running', updated_at: 290},
  ]});
  const [taskA, taskB] = h.scope.tasks;
  const listEl = h.getEl('list');
  const recentGroup = () => listEl.querySelector('.recent-finished-group');
  h.scope.setStatusFilter('running');
  Object.assign(taskA, {status: 'completed', unread: true});
  taskB.status = 'completed';
  h.scope.renderList();
  assert.equal(recentGroup()?.querySelectorAll('.mark-read').length, 2);
  const readAll = listEl.querySelector('.recent-finished-clear');
  assert.equal(readAll.textContent, '全部已读');
  readAll.dispatch('click');
  assert.equal(readAll.disabled, true);
  assert.equal(listEl.querySelector('.recent-finished-clear').getAttribute('aria-busy'), 'true');
  await new Promise(setImmediate);
  assert.equal(recentGroup(), null);
  assert.equal(taskA.unread, false);
  assert.deepEqual(h.requests.map(({url})=>url), ['/api/sessions/'+taskA.session_id+'/read']);

  taskB.status = 'running';
  h.scope.renderList();
  taskB.status = 'completed';
  h.scope.renderList();
  assert.equal(recentGroup()?.querySelector('.task-swipe')?.dataset.sessionId, taskB.session_id);

  taskB.status = 'running';
  h.scope.renderList();
  assert.equal(recentGroup(), null);
  assert.equal(listEl.querySelector('a.task .task-title')?.textContent, '任务B');
  taskB.status = 'completed';
  h.scope.renderList();
  assert.ok(recentGroup());
  await h.scope.setArchived(taskB.session_id, true);
  assert.equal(recentGroup(), null);
  await h.scope.setArchived(taskB.session_id, false);
  assert.equal(recentGroup(), null, 'restoring an archived session must not restore the old 刚完成 entry');

  taskB.status = 'running';
  h.scope.renderList();
  taskB.status = 'completed';
  h.scope.renderList();
  assert.ok(recentGroup());
  h.scope.tasks = [taskA];
  h.scope.renderList();
  h.scope.tasks.push(taskB);
  h.scope.renderList();
  assert.equal(recentGroup(), null, 'a removed session must not retain its old 刚完成 entry');
});

test('renderMarkdown disables single-tilde strikethrough for numeric ranges while keeping double-tilde ~~del~~', () => {
  const h = createHarness();
  const rangeBox = makeEl('div');
  const sample = '2. **已排除首启上报时机导致的瞬态误报**：拉取荣耀 Android 17 激活后 4~7 天留存数据，开关打开率几乎无回升（例如抖音激活当天 74.9% → 激活 4~7 天 75.0%，头条 56.7% → 61.0%，仍显著低于 Android 16 同口径的 ~86%+）；';
  h.scope.renderMarkdown(rangeBox, sample);
  assert.equal(rangeBox.querySelectorAll('del').length, 0, 'single tildes in numeric ranges must not produce <del>');
  assert.ok(rangeBox.textContent.includes('4~7 天留存数据'), 'first 4~7 range must stay intact');
  assert.ok(rangeBox.textContent.includes('激活 4~7 天 75.0%'), 'second 4~7 range must stay intact');
  assert.ok(rangeBox.textContent.includes('~86%+'), 'approximate tilde must stay intact');

  const mixedBox = makeEl('div');
  h.scope.renderMarkdown(mixedBox, '范围 1~3 天与 4~7 天，仅 ~~旧口径（14~35%）~~ 应加删除线，~单波浪~ 不应加删除线。');
  const dels = mixedBox.querySelectorAll('del');
  assert.equal(dels.length, 1, 'only double-tilde ~~...~~ must render as <del>');
  assert.equal(dels[0].textContent, '旧口径（14~35%）');
  assert.ok(mixedBox.textContent.includes('~单波浪~'), 'single-tilde wrapped phrase must stay literal text');

  const previewCarousel = makeEl('div');
  h.scope.renderMarkdown(previewCarousel, '```carousel\n激活 4~7 天与 8~14 天，~~废弃项~~\n```', [], {inPreview: true});
  const carouselDels = previewCarousel.querySelectorAll('del');
  assert.equal(carouselDels.length, 1, 'preview carousel markdown must share double-tilde-only rule');
  assert.equal(carouselDels[0].textContent, '废弃项');
  assert.ok(previewCarousel.textContent.includes('4~7 天与 8~14 天'));
});

test('renderMarkdown renders CJK punctuation-adjacent emphasis and strikethrough without breaking code or math', () => {
  const h = createHarness();

  // 1. Exact user-reported pattern: CJK period before closing ** immediately followed by ASCII word
  const reportBox = makeEl('div');
  h.scope.renderMarkdown(
    reportBox,
    '- **触达承接**\n  - **26年：在系统限制与合规收紧下，三端稳住 Push 与桌面/厂商触达大盘，同步推进鸿蒙生态起步、秒开体验验证与 AI 提效试跑。**Push 三端累计上线 99 项策略覆盖 16 个 App',
  );
  const reportStrongs = reportBox.querySelectorAll('strong').map((el) => el.textContent);
  assert.deepEqual(reportStrongs, [
    '触达承接',
    '26年：在系统限制与合规收紧下，三端稳住 Push 与桌面/厂商触达大盘，同步推进鸿蒙生态起步、秒开体验验证与 AI 提效试跑。',
  ]);
  assert.ok(!reportBox.textContent.includes('**'), 'no raw ** markers should leak into rendered text');

  // 2. CJK quotes, brackets, colons, ASCII symbols, inline code, links, and multi-span sentences
  const cjkCases = [
    ['起草了**「触达承接」**的草稿', ['「触达承接」']],
    ['推进**“秒开”**体验与**(Beta)**版本', ['“秒开”', '(Beta)']],
    ['拿到**+0.1885%**增益，**26年：**Push 三端', ['+0.1885%', '26年：']],
    ['中文**（括号）**中文与**第一段。**Push 三端**重点**。', ['（括号）', '第一段。', '重点']],
    ['前文**「词A」**中间**「词B」**后文', ['「词A」', '「词B」']],
    ['中文**`code`**中文与中文**[链接](https://example.com)**中文', ['code', '链接']],
    ['Push**「秒开」**方案与推进**"Beta"**版', ['「秒开」', '"Beta"']],
  ];
  for (const [md, expectedStrongs] of cjkCases) {
    const box = makeEl('div');
    h.scope.renderMarkdown(box, md);
    assert.deepEqual(box.querySelectorAll('strong').map((el) => el.textContent), expectedStrongs, `strong mismatch for: ${md}`);
    assert.ok(!box.textContent.includes('**'), `raw ** leaked for: ${md}`);
  }

  // 3. Italic, bold-italic, nesting, and CJK-adjacent double-tilde strikethrough
  const nestedBox = makeEl('div');
  h.scope.renderMarkdown(
    nestedBox,
    '中文*「斜体」*中文；***粗斜体。***后文；**外层（*斜体*）**正文；*外层，**加粗**，结束。*正文；这是~~「旧方案」~~新方案，~~旧方案。~~新方案',
  );
  assert.ok(!nestedBox.textContent.includes('*'), 'no raw * markers should leak in nested CJK emphasis');
  assert.ok(!nestedBox.textContent.includes('~~'), 'no raw ~~ markers should leak in CJK strikethrough');
  assert.deepEqual(nestedBox.querySelectorAll('del').map((el) => el.textContent), ['「旧方案」', '旧方案。']);

  // 4. Negative safety checks: code spans, escaped asterisks, math/Python expressions, underscores
  const safeCases = [
    ['代码里的 `**不要改。**Push` 保持原样', '**不要改。**Push'],
    ['\\*\\*转义。\\*\\*Push', '**转义。**Push'],
    ['2 * 3 * 4 = 24', '2 * 3 * 4 = 24'],
    ['a*(b+c)*d', 'a*(b+c)*d'],
    ['a**(b+1) + c**(d+1)', 'a**(b+1) + c**(d+1)'],
    ['foo_bar_baz', 'foo_bar_baz'],
  ];
  for (const [md, expectedText] of safeCases) {
    const safeBox = makeEl('div');
    h.scope.renderMarkdown(safeBox, md);
    assert.equal(safeBox.querySelectorAll('strong').length, 0, `must not produce <strong> for: ${md}`);
    assert.equal(safeBox.querySelectorAll('em').length, 0, `must not produce <em> for: ${md}`);
    assert.ok(safeBox.textContent.includes(expectedText), `text must remain intact for: ${md}`);
  }
});

function collapsedSearchFixture() {
  const h = createHarness({selected: 'search-history'});
  const root = h.getEl('messages');
  const details = Object.assign(makeEl('details'), {className: 'process-details'});
  details.open = false;
  const wrap = Object.assign(makeEl('div'), {className: 'tool-steps is-collapsed'});
  const extra = Object.assign(makeEl('div'), {className: 'tool-steps-extra'});
  extra.hidden = true;
  extra.append('needle in extra');
  const toggle = Object.assign(makeEl('button'), {className: 'tool-fold-toggle'});
  wrap.append(toggle, extra);
  details.append('needle in details', wrap);
  return {...h, root, details, wrap, extra, toggle};
}

test('search collects closed process details and hidden extra tool steps, but excludes other hidden content', () => {
  const h = collapsedSearchFixture();
  const hidden = makeEl('div');hidden.hidden = true;hidden.append('needle hidden');
  h.root.append(h.details, hidden);
  h.scope.openChatSearch(false);
  assert.equal(h.scope.setChatSearchQuery('needle', {scroll: false}), 2);
  assert.equal(h.details.open, true);
  assert.equal(h.extra.hidden, true, 'inactive extra hit remains folded');
  h.scope.setActiveChatSearchHit(1, true);
  assert.equal(h.extra.hidden, false);
  assert.equal(h.wrap.classList.contains('is-collapsed'), false);
  assert.equal(h.toggle.getAttribute('aria-expanded'), 'true');
  assert.equal(h.root.querySelectorAll('mark.chat-search-hit')[1].scrolledIntoView, 1);
});

test('active search jump detaches following before revealing parents and scrolling', () => {
  const h = collapsedSearchFixture();h.root.append(h.details);
  h.scope.openChatSearch(false);
  h.scope.setChatSearchQuery('needle', {scroll: false});
  h.details.open = false;
  const order = [];
  let open = false, hidden = true;
  Object.defineProperty(h.details, 'open', {get: () => open, set: value => {order.push('details');open = value;}});
  Object.defineProperty(h.extra, 'hidden', {get: () => hidden, set: value => {order.push('extra');hidden = value;}});
  h.scope.conversationScroller.detach = () => order.push('detach');
  const hit = h.root.querySelectorAll('mark.chat-search-hit')[1];
  hit.scrollIntoView = () => order.push('scroll');
  h.scope.setActiveChatSearchHit(1, true);
  assert.equal(order[0], 'detach');
  assert.equal(order.at(-1), 'scroll');
  assert.ok(order.includes('details'));assert.ok(order.includes('extra'));
  order.length = 0;
  h.scope.setActiveChatSearchHit(1, false);
  assert.deepEqual(order, [], 'passive highlight refresh does not detach or scroll');
});

test('zero-hit window loads all history then reveals and scrolls to its first folded tool hit', async () => {
  const h = collapsedSearchFixture();
  h.scope.hasOlderMessages = true;
  h.scope.openChatSearch(false);
  assert.equal(h.scope.setChatSearchQuery('needle'), 0);
  const order = [];
  h.scope.conversationScroller.detach = () => order.push('detach');
  // Only the hidden tool steps contain the keyword in the loaded historical page.
  h.details.textContent = '';h.details.append(h.wrap);
  h.scope.loadOlderMessages = async options => {
    assert.equal(options.all, true);
    h.root.append(h.details);h.scope.hasOlderMessages = false;
  };
  const button = h.getEl('chat-search-count').querySelector('.chat-search-load-older');
  assert.ok(button);
  button.dispatch('click');
  await new Promise(setImmediate);
  const hits = h.root.querySelectorAll('mark.chat-search-hit');
  assert.equal(hits.length, 1);
  assert.equal(h.details.open, true);assert.equal(h.extra.hidden, false);
  assert.equal(hits[0].scrolledIntoView, 1);
  assert.deepEqual(order, ['detach']);
  assert.equal(h.getEl('chat-search-count').textContent, '当前第 1 / 1 处');
});

test('mobile history search wraps controls without changing the normal single row, and final-only reveals active hits', () => {
  const css = fs.readFileSync(path.join(ROOT, 'web/src/styles/ui-polish.css'), 'utf8');
  const detail = fs.readFileSync(path.join(ROOT, 'web/src/styles/detail.css'), 'utf8');
  assert.match(css, /\.chat-search-bar:has\(\.chat-search-load-older\)\{flex-wrap:wrap\}/);
  assert.match(css, /#chat-search-count:has\(\.chat-search-load-older\)\{flex:1 0 100%;order:2;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px\}/);
  assert.match(css, /\.chat-search-load-older\{[^}]*min-height:44px/);
  assert.match(css, /\.chat-search-bar\{[^}]*flex-wrap:nowrap/);
  assert.ok(detail.includes('.final-only-mode .message.process:not([data-live="1"]):not(:has(.chat-search-hit.is-active)){display:none}'));
});

test('hidden status filter slot overrides flex display on desktop and mobile', () => {
  const css = fs.readFileSync(path.join(ROOT, 'web/src/styles/ui-polish.css'), 'utf8');
  const hiddenRule = /\.status-filters-slot\[hidden\]\{display:none\}/;
  assert.match(css, hiddenRule, 'hidden slots must not leave gaps or mobile borders in the layout');
  assert.match(builtHtml, hiddenRule, 'the built page must include the hidden-slot override');
});

test('sidebar quick utilities and status filters stay pinned inside .listlabel outside scrollable #list', () => {
  assert.match(
    builtHtml,
    /<div class="listlabel">[\s\S]*?<div class="quick-utils" id="list-quick-utils"><\/div><div class="status-filters-slot" id="status-filters-slot" hidden><\/div><\/div>[\s\S]*?<nav id="list" class="task-list">/,
    'status-filters-slot must sit in fixed .listlabel directly below quick-utils and outside #list'
  );
  const h = createHarness({
    tasks: [
      {session_id: 'pin-1', provider: 'codex', project_name: 'Proj', group_id: 'grp-1', group_name: '研发群', title: '群聊会话', status: 'running', updated_at: 300},
    ],
  });
  h.scope.renderList();
  const listEl = h.getEl('list');
  const statusSlot = h.getEl('status-filters-slot');
  assert.equal(statusSlot.hidden, false);
  assert.ok(statusSlot.querySelector('.status-filters'), 'status-filters must render inside fixed slot');
  assert.equal(listEl.querySelector('.status-filters'), null, 'status-filters must not scroll inside #list');

  h.scope.setListMode('group');
  h.scope.setGroupFilter('grp-1');
  assert.equal(statusSlot.hidden, false);
  assert.ok(statusSlot.querySelector('.group-quick-filters-wrap'), 'group quick filters must render inside fixed slot');
  assert.ok(statusSlot.querySelector('.group-active-filter-bar'), 'active group filter bar must render inside fixed slot');
  assert.equal(listEl.querySelector('.group-quick-filters-wrap'), null);
  assert.equal(listEl.querySelector('.group-active-filter-bar'), null);

  h.scope.tasks = [];
  h.scope.listSignature = '';
  h.scope.renderList();
  assert.equal(statusSlot.hidden, true, 'empty task list hides status-filters-slot');
  assert.equal(statusSlot.children.length, 0);

  h.scope.tasks = [{session_id: 'pin-2', provider: 'codex', project_name: 'Proj', title: '加载后任务', status: 'completed', updated_at: 400}];
  h.scope.listSignature = '';
  h.scope.renderList();
  assert.equal(statusSlot.hidden, false);
  h.scope.tasks = [];
  h.scope.initialTasksLoaded = false;
  h.scope.listSignature = '';
  h.scope.renderList();
  assert.equal(statusSlot.hidden, true, 'loading state clears and hides status-filters-slot');
  assert.equal(statusSlot.children.length, 0);
});

test('task loading clears every fixed sidebar slot and restores filters after loading', () => {
  const h = createHarness({tasks: [
    {session_id: 'loading-codex', provider: 'codex', project_name: 'Proj', title: '会话一', status: 'completed', unread: true, updated_at: 400},
    {session_id: 'loading-claude', provider: 'claude', project_name: 'Proj', title: '会话二', status: 'running', updated_at: 400},
  ]});
  h.scope.setListMode('project');
  const hostSlot = h.getEl('host-filters-slot');
  const quickSlot = h.getEl('list-quick-utils');
  const statusSlot = h.getEl('status-filters-slot');
  for (const slot of [hostSlot, quickSlot, statusSlot]) assert.ok(slot.children.length > 0);
  h.scope.tasks = [];
  h.scope.initialTasksLoaded = false;
  h.scope.renderList();
  for (const slot of [hostSlot, quickSlot, statusSlot]) assert.equal(slot.children.length, 0);
  assert.equal(hostSlot.hidden, true);
  assert.equal(statusSlot.hidden, true);
  assert.ok(h.getEl('list').querySelector('.board-loading-list'));

  h.scope.initialTasksLoaded = true;
  h.scope.tasks = [
    {session_id: 'new-codex', provider: 'codex', project_name: 'New', title: '新会话一', status: 'completed', unread: true, updated_at: 400},
    {session_id: 'new-claude', provider: 'claude', project_name: 'New', title: '新会话二', status: 'running', updated_at: 400},
  ];
  h.scope.renderList();
  for (const slot of [hostSlot, quickSlot, statusSlot]) assert.ok(slot.children.length > 0);
  assert.equal(hostSlot.hidden, false);
  assert.equal(statusSlot.hidden, false);
});

test('cold computer switch clears fixed slots and signature, then empty response leaves skeleton', async () => {
  const h = createHarness();
  let activeId = 'local';
  let deliverEmptyResponse;
  let refreshCount = 0;
  Object.assign(h.scope, {
    initialTasksLoaded: true, tasksHydratedFromCache: false,
    antigravityStatus: null, modelCatalog: [],
    pollTimer: null, kickTimer: null, eventSource: null, liveEvents: false,
    messagesAbort: null, messagesBusy: null, messagesAgain: false,
    refreshBusy: null, refreshAgain: false, syncFailed: false, staleSince: 0,
    shownStamp: null, lastSelectedSyncSig: '', lastSelectedRunning: null,
    selectionGeneration: 0, confirmationBySession: new Map(),
    sessionNodeCaches: new Map(), promptDrafts: {save() {}},
    setTimeout: () => 1, clearTimeout() {},
    select: id => { h.scope.selected = id; },
    connectEvents() {}, schedulePoll() {},
    loadModels() {}, loadUsageLimits() {}, loadClaudeUsage() {}, loadAntigravityUsage() {},
    refresh: () => {
      refreshCount++;
      return new Promise(resolve => {
        deliverEmptyResponse = () => {
          h.scope.tasks = [];
          h.scope.initialTasksLoaded = true;
          h.scope.renderList();
          resolve();
        };
      });
    },
  });
  h.scope.Tatai.computers = {activeId: () => activeId};
  vm.runInContext(legacy('computer-switch.js'), h.scope);
  h.scope.renderList();
  // Reproduce the previous computer having the same empty-list signature.
  const oldSignature = h.scope.listSignature;
  assert.ok(oldSignature);
  const hostSlot = h.getEl('host-filters-slot');
  const quickSlot = h.getEl('list-quick-utils');
  const statusSlot = h.getEl('status-filters-slot');
  for (const slot of [hostSlot, quickSlot, statusSlot]) {
    slot.append(h.scope.document.createElement('button'));
    slot.hidden = false;
  }
  activeId = 'uncached-peer';
  h.scope.handleComputerSwitched({id: activeId, prevId: 'local', next: {name: '新电脑'}});
  assert.equal(h.scope.listSignature, '');
  assert.equal(h.scope.initialTasksLoaded, false);
  for (const slot of [hostSlot, quickSlot, statusSlot]) assert.equal(slot.children.length, 0);
  assert.equal(hostSlot.hidden, true);
  assert.equal(statusSlot.hidden, true);
  assert.ok(h.getEl('list').querySelector('.board-loading-list'));
  assert.equal(refreshCount, 1);

  deliverEmptyResponse();
  await Promise.resolve();
  assert.equal(h.getEl('list').querySelector('.board-loading-list'), null);
  assert.ok(h.getEl('list').querySelector('.sidebar-empty'));
  assert.equal(h.scope.listSignature, oldSignature);
});

test('fixed sidebar cleanup safely handles missing lookup and absent slots', () => {
  const scope = vm.createContext({});
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'web/src/legacy/task-list.js'), 'utf8'), scope);
  assert.doesNotThrow(() => scope.clearSidebarFilterSlots());
  scope.$ = () => null;
  assert.doesNotThrow(() => scope.clearSidebarFilterSlots());
});
