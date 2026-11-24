// Frontend unit tests for user-customizable session names:
// inline rename UI, ⋯ More Menu entry, double-click edit, project prefix preservation,
// Enter / Escape / IME composition, reset to default, search matching, listSignature updates,
// concurrency & session-switch safety, error display, and 403 gateway fallback to /read.
'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

function makeEl(tag, id = '') {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    id,
    parentNode: null,
    children: [],
    dataset: {},
    style: {},
    textContent: '',
    innerHTML: '',
    value: '',
    title: '',
    href: '',
    type: '',
    hidden: false,
    disabled: false,
    checked: false,
    focused: 0,
    selectedCount: 0,
    scrollTop: 0,
    listeners,
    get childNodes() { return this.children; },
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children.find((c) => c.nodeType === 1) || null; },
    get childElementCount() { return this.children.filter((c) => c.nodeType === 1).length; },
    get className() { return [...classes].join(' '); },
    set className(v) {
      classes.clear();
      for (const c of String(v || '').split(/\s+/).filter(Boolean)) classes.add(c);
    },
    classList: {
      add(...cs) { for (const c of cs) classes.add(c); },
      remove(...cs) { for (const c of cs) classes.delete(c); },
      toggle(c, on) {
        const next = on === undefined ? !classes.has(c) : !!on;
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
      contains(c) { return classes.has(c); },
    },
    setAttribute(name, value) {
      attrs.set(name, String(value));
      if (name === 'id') this.id = String(value);
      if (name === 'class') this.className = String(value);
    },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    removeAttribute(name) { attrs.delete(name); },
    append(...nodes) {
      for (const n of nodes) {
        if (!n) continue;
        if (typeof n === 'string') {
          this.children.push({nodeType: 3, tagName: '#TEXT', textContent: n, parentNode: this});
        } else {
          n.parentNode = this;
          this.children.push(n);
        }
      }
    },
    prepend(...nodes) {
      for (const n of [...nodes].reverse()) {
        if (!n) continue;
        n.parentNode = this;
        this.children.unshift(n);
      }
    },
    replaceChildren(...nodes) {
      this.children = [];
      this.append(...nodes);
    },
    contains(target) {
      let cur = target;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    },
    matchesSelector(sel) {
      for (const part of sel.split(',').map((s) => s.trim()).filter(Boolean)) {
        let rest = part;
        const tagMatch = rest.match(/^[a-zA-Z0-9_-]+/);
        if (tagMatch) {
          if (this.tagName !== tagMatch[0].toUpperCase()) continue;
          rest = rest.slice(tagMatch[0].length);
        }
        let ok = true;
        for (const m of rest.matchAll(/([.#])([a-zA-Z0-9_-]+)/g)) {
          if (m[1] === '#' && this.id !== m[2]) { ok = false; break; }
          if (m[1] === '.' && !classes.has(m[2])) { ok = false; break; }
        }
        if (ok) return true;
      }
      return false;
    },
    querySelector(sel) {
      const walk = (node) => {
        for (const child of node.children || []) {
          if (child.nodeType === 1 && child.matchesSelector?.(sel)) return child;
          const hit = walk(child);
          if (hit) return hit;
        }
        return null;
      };
      return walk(this);
    },
    querySelectorAll(sel) {
      const out = [];
      const walk = (node) => {
        for (const child of node.children || []) {
          if (child.nodeType === 1 && child.matchesSelector?.(sel)) out.push(child);
          walk(child);
        }
      };
      walk(this);
      return out;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, extra = {}) {
      const event = {
        type,
        target: this,
        currentTarget: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...extra,
      };
      for (const fn of listeners.get(type) || []) fn(event);
      return event;
    },
    focus() { this.focused++; },
    select() { this.selectedCount++; },
    blur() {},
  };
  return el;
}

function makeHarness({tasks = [], selected = null, fetchImpl = null, mobile = false} = {}) {
  const elements = new Map();
  const docListeners = new Map();
  const fetchCalls = [];
  const navigated = [];
  const getEl = (id) => {
    if (!elements.has(id)) {
      const tag = id === 'detail-title-input' ? 'input'
        : id === 'detail-title' ? 'h2'
        : id.endsWith('-btn') || id === 'rename-task-inline' || id === 'detail-title-save' || id === 'detail-title-cancel' || id === 'detail-title-reset' ? 'button'
        : 'div';
      const el = makeEl(tag, id);
      if ([
        'detail-more-menu', 'detail-title-editor', 'detail-title-proj',
        'detail-title-reset', 'detail-title-error', 'lightbox',
        'file-preview-modal', 'new-task-modal', 'settings-panel',
      ].includes(id)) {
        el.hidden = true;
      }
      elements.set(id, el);
    }
    return elements.get(id);
  };

  // Wire DOM hierarchy for detail header & more menu
  const head = getEl('detail-head');
  const titleWrap = getEl('detail-title-wrap');
  const editor = getEl('detail-title-editor');
  editor.append(
    getEl('detail-title-proj'),
    getEl('detail-title-input'),
    getEl('detail-title-save'),
    getEl('detail-title-cancel'),
    getEl('detail-title-reset'),
    getEl('detail-title-error'),
  );
  titleWrap.append(getEl('detail-title'), getEl('rename-task-inline'), editor);
  const moreWrap = getEl('detail-more-wrap');
  moreWrap.append(getEl('detail-more-btn'), getEl('detail-more-menu'));
  getEl('detail-more-menu').append(
    getEl('detail-rename-btn'), getEl('copy-screen'), getEl('open-app'), getEl('copy-session-id'), getEl('detail-archive-btn'),
  );
  head.append(titleWrap, moreWrap);

  const listEl = getEl('list');
  const messagesEl = getEl('messages');
  const storage = new Map();

  const stubFetch = async (url, init = {}) => {
    fetchCalls.push({url, init, body: init.body ? JSON.parse(init.body) : null});
    if (fetchImpl) return fetchImpl(url, init, fetchCalls.length);
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ok: true}),
      json: async () => ({ok: true}),
    };
  };

  const scope = {
    Date, Math, Number, String, Array, Map, Set, Object, Promise, Error, Intl, RegExp, JSON,
    Option: function(t, v) { this.text = t; this.value = v; },
    fetch: stubFetch,
    tasks,
    selected,
    draft: null,
    followup: null,
    busy: false,
    interruptBusy: false,
    interruptNotice: '',
    quote: null,
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    listSignature: '',
    modelCatalog: [],
    pendingPhotos: [],
    questionGroups: [],
    confirmationBySession: new Map(),
    optimisticBySession: new Map(),
    location: {hostname: '127.0.0.1', pathname: '/', search: ''},
    boardBase: '',
    $: getEl,
    list: listEl,
    messages: messagesEl,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
    },
    matchMedia: () => ({matches: mobile}),
    requestAnimationFrame: (fn) => { fn(); return 1; },
    cancelAnimationFrame() {},
    document: {
      body: makeEl('body'),
      createElement: makeEl,
      createTextNode: (text) => ({nodeType: 3, tagName: '#TEXT', textContent: String(text), parentNode: null}),
      getElementById: (id) => listEl.querySelector('#' + id) || (elements.has(id) ? elements.get(id) : null),
      querySelectorAll: () => [],
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    hostIcon: () => makeEl('span'),
    usageText: () => '',
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    copyText: async () => true,
    markRead: async () => {},
    navigateToTask: (id, markAsRead) => navigated.push({id, markAsRead}),
    renderComposer: () => {},
    setTimeout: (fn) => { fn(); return 1; },
    clearTimeout() {},
  };

  vm.createContext(scope);
  vm.runInContext(legacy(
    'board-path.js',
    'api.js',
    'hosts.js',
    'task-row.js',
    'task-list.js',
    'task-view.js',
    'detail-bindings.js',
    'overlays.js',
    'overlay-bindings.js',
  ), scope);

  return {scope, getEl, fetchCalls, docListeners, navigated};
}

test('1. HTML & CSS include inline rename button, more menu item, editor controls, and mobile 16px input rules', () => {
  const html = page();
  assert.match(html, /id="rename-task-inline"/);
  assert.match(html, /aria-label="重命名会话"/);
  assert.match(html, /id="detail-rename-btn"[^>]*role="menuitem"[^>]*>重命名会话<\/button>/);
  assert.match(html, /id="detail-title-editor"[^>]*hidden/);
  assert.match(html, /id="detail-title-proj"/);
  assert.match(html, /id="detail-title-input"[^>]*maxlength="120"/);
  assert.match(html, /id="detail-title-save"/);
  assert.match(html, /id="detail-title-cancel"/);
  assert.match(html, /id="detail-title-reset"/);
  assert.match(html, /<h2 class="detail-title" id="detail-title"><\/h2>/);
  assert.match(html, /\.detail-head\.is-editing-title/);
  assert.match(html, /\.detail-title-input\{[^}]*font-size:16px/);
});

test('2. cleanTaskTitle preserves custom_title verbatim and matchesTaskSearch searches both custom_title and auto_title', () => {
  const {scope} = makeHarness();
  const customTask = {
    session_id: '11111111-1111-4111-8111-111111111111',
    project_name: 'eat',
    title: 'eat-我的专项优化',
    custom_title: 'eat-我的专项优化',
    auto_title: 'eat-原始自动问题',
  };
  // Custom title MUST NOT strip project prefix
  assert.equal(scope.cleanTaskTitle(customTask), 'eat-我的专项优化');
  // Auto title without custom_title still strips project prefix
  assert.equal(
    scope.cleanTaskTitle({project_name: 'eat', title: 'eat-原始自动问题', custom_title: null, auto_title: 'eat-原始自动问题'}),
    '原始自动问题',
  );
  // Empty custom_title falls back to auto_title
  assert.equal(
    scope.cleanTaskTitle({project_name: 'eat', title: 'eat-原始自动问题', custom_title: '   ', auto_title: 'eat-原始自动问题'}),
    '原始自动问题',
  );
  // Search matches custom_title OR auto_title
  assert.equal(scope.matchesTaskSearch(customTask, '专项优化'), true);
  assert.equal(scope.matchesTaskSearch(customTask, '原始自动'), true);
  assert.equal(scope.matchesTaskSearch(customTask, '不存在的关键词'), false);
});

test('3. Entry points (inline pencil, double-click title, ⋯ menu) enter edit mode cleanly with focus and selection', () => {
  const task = {
    session_id: '11111111-1111-4111-8111-111111111111',
    project_name: 'eat',
    title: 'eat-原任务',
    auto_title: 'eat-原任务',
    custom_title: null,
    status: 'completed',
    last_activity_at: 1700000100,
  };
  const {scope, getEl} = makeHarness({tasks: [task], selected: task.session_id});
  scope.showTask();

  assert.equal(getEl('detail-title').textContent, 'eat · 原任务');
  assert.equal(getEl('detail-title').hidden, false);
  assert.equal(getEl('rename-task-inline').hidden, false);
  assert.equal(getEl('detail-title-editor').hidden, true);

  // Entry 1: ⋯ More Menu -> clicking #detail-rename-btn closes menu & opens inline editor
  getEl('detail-more-btn').dispatch('click');
  assert.equal(getEl('detail-more-menu').hidden, false);
  getEl('detail-rename-btn').dispatch('click');
  assert.equal(getEl('detail-more-menu').hidden, true);
  assert.equal(getEl('detail-title-editor').hidden, false);
  assert.equal(getEl('detail-title').hidden, true);
  assert.equal(getEl('detail-title-wrap').classList.contains('is-editing'), true);
  assert.equal(getEl('detail-title-proj').hidden, false);
  assert.equal(getEl('detail-title-proj').textContent, 'eat ·');
  assert.equal(getEl('detail-title-input').value, '原任务');
  assert.equal(getEl('detail-title-input').focused, 1);
  assert.equal(getEl('detail-title-input').selectedCount, 1);
  assert.equal(getEl('detail-title-reset').hidden, true, 'reset hidden when no custom_title');

  // Escape cancels edit mode
  getEl('detail-title-input').dispatch('keydown', {key: 'Escape'});
  assert.equal(getEl('detail-title-editor').hidden, true);
  assert.equal(getEl('detail-title').hidden, false);
  assert.equal(getEl('detail-title-wrap').classList.contains('is-editing'), false);

  // Entry 2: clicking #rename-task-inline
  getEl('rename-task-inline').dispatch('click');
  assert.equal(getEl('detail-title-editor').hidden, false);
  getEl('detail-title-cancel').dispatch('click');
  assert.equal(getEl('detail-title-editor').hidden, true);

  // Entry 3: double-clicking #detail-title
  getEl('detail-title').dispatch('dblclick');
  assert.equal(getEl('detail-title-editor').hidden, false);
});

test('4. Save via Enter (respecting IME isComposing), reset via 恢复默认 / empty save, and listSignature re-render', async () => {
  const task = {
    session_id: '11111111-1111-4111-8111-111111111111',
    project_name: 'eat',
    title: 'eat-原自动标题',
    auto_title: 'eat-原自动标题',
    custom_title: null,
    status: 'completed',
    last_activity_at: 1700000100,
  };
  const {scope, getEl, fetchCalls} = makeHarness({
    tasks: [task],
    selected: task.session_id,
    fetchImpl: async (url, init) => {
      const body = JSON.parse(init.body);
      const next = String(body.title ?? body.custom_title ?? '').trim();
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({
          ok: true,
          title: next || task.auto_title,
          custom_title: next || null,
          auto_title: task.auto_title,
        }),
      };
    },
  });
  scope.showTask();
  scope.renderList();

  // Open edit, type custom name
  getEl('rename-task-inline').dispatch('click');
  getEl('detail-title-input').value = '食谱卡片重构';

  // Background SSE showTask() while editing MUST NOT clobber user's typed input
  scope.showTask();
  assert.equal(getEl('detail-title-input').value, '食谱卡片重构');
  assert.equal(getEl('detail-title-editor').hidden, false);

  // Enter during IME composition must NOT submit
  getEl('detail-title-input').dispatch('keydown', {key: 'Enter', isComposing: true});
  await Promise.resolve();
  assert.equal(fetchCalls.length, 0);

  // Real Enter submits to /api/sessions/<id>/title
  getEl('detail-title-input').dispatch('keydown', {key: 'Enter', isComposing: false});
  await new Promise((r) => setTimeout(r, 0));

  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, `/api/sessions/${task.session_id}/title`);
  assert.deepEqual(fetchCalls[0].body, {title: '食谱卡片重构'});
  assert.equal(task.custom_title, '食谱卡片重构');
  assert.equal(task.title, '食谱卡片重构');
  assert.equal(getEl('detail-title-editor').hidden, true);
  assert.equal(getEl('detail-title').textContent, 'eat · 食谱卡片重构');
  // Sidebar list re-rendered with new title
  const rowTitle = getEl('list').querySelector('.task-title');
  assert.equal(rowTitle.textContent, '食谱卡片重构');

  // Re-opening editor now shows 恢复默认 button
  getEl('rename-task-inline').dispatch('click');
  assert.equal(getEl('detail-title-reset').hidden, false);
  assert.equal(getEl('detail-title-input').value, '食谱卡片重构');

  // Clicking 恢复默认 sends empty string and restores auto_title
  getEl('detail-title-reset').dispatch('click');
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(fetchCalls.length, 2);
  assert.deepEqual(fetchCalls[1].body, {title: ''});
  assert.equal(task.custom_title, null);
  assert.equal(task.title, 'eat-原自动标题');
  assert.equal(getEl('detail-title').textContent, 'eat · 原自动标题');
  assert.equal(getEl('list').querySelector('.task-title').textContent, '原自动标题');
});

test('5. 403 gateway refusal on /title seamlessly retries once via /read with mark_read:false', async () => {
  const task = {
    session_id: '22222222-2222-4222-8222-222222222222',
    project_name: 'SessionBoard',
    title: '默认名称',
    auto_title: '默认名称',
    custom_title: null,
    status: 'completed',
    unread: true,
    last_activity_at: 1700000200,
  };
  const {scope, getEl, fetchCalls} = makeHarness({
    tasks: [task],
    selected: task.session_id,
    fetchImpl: async (url, init) => {
      if (url.endsWith('/title')) {
        return {ok: false, status: 403, text: async () => ''};
      }
      if (url.endsWith('/read')) {
        const body = JSON.parse(init.body);
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({
            ok: true,
            title: body.custom_title,
            custom_title: body.custom_title,
            auto_title: task.auto_title,
          }),
        };
      }
      throw new Error('Unexpected URL: ' + url);
    },
  });
  scope.showTask();
  getEl('rename-task-inline').dispatch('click');
  getEl('detail-title-input').value = '外网兼容名称';
  getEl('detail-title-save').dispatch('click');
  await new Promise((r) => setTimeout(r, 0));

  assert.equal(fetchCalls.length, 2);
  assert.equal(fetchCalls[0].url, `/api/sessions/${task.session_id}/title`);
  assert.equal(fetchCalls[1].url, `/api/sessions/${task.session_id}/read`);
  assert.deepEqual(fetchCalls[1].body, {custom_title: '外网兼容名称', mark_read: false});
  assert.equal(task.custom_title, '外网兼容名称');
  assert.equal(task.unread, true);
  assert.equal(getEl('detail-title-editor').hidden, true);
  assert.equal(getEl('detail-title').textContent, 'SessionBoard · 外网兼容名称');
});

test('6. State safety: switching sessions cancels edit, concurrent submits deduplicate, and errors surface inline', async () => {
  const taskA = {
    session_id: '11111111-1111-4111-8111-111111111111',
    project_name: 'projA',
    title: '任务 A',
    auto_title: '任务 A',
    custom_title: null,
    status: 'completed',
    last_activity_at: 1700000100,
  };
  const taskB = {
    session_id: '22222222-2222-4222-8222-222222222222',
    project_name: 'projB',
    title: '任务 B',
    auto_title: '任务 B',
    custom_title: null,
    status: 'completed',
    last_activity_at: 1700000200,
  };

  let resolvePending;
  const {scope, getEl, fetchCalls} = makeHarness({
    tasks: [taskA, taskB],
    selected: taskA.session_id,
    fetchImpl: (url) => new Promise((resolve) => {
      resolvePending = () => resolve({
        ok: false,
        status: 500,
        text: async () => JSON.stringify({error: '磁盘写入失败'}),
      });
    }),
  });
  scope.showTask();

  // Start editing A, trigger save twice rapidly -> only 1 fetch in-flight
  getEl('rename-task-inline').dispatch('click');
  getEl('detail-title-input').value = '修改 A';
  getEl('detail-title-save').dispatch('click');
  getEl('detail-title-save').dispatch('click');
  assert.equal(fetchCalls.length, 1);

  // Server returns 500 -> error displays inline and editor remains open
  resolvePending();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(getEl('detail-title-editor').hidden, false);
  assert.equal(getEl('detail-title-error').hidden, false);
  assert.match(getEl('detail-title-error').textContent, /磁盘写入失败/);

  // Switching selected session to B exits edit mode cleanly without touching B
  scope.selected = taskB.session_id;
  scope.showTask();
  assert.equal(getEl('detail-title-editor').hidden, true);
  assert.equal(getEl('detail-title-wrap').classList.contains('is-editing'), false);
  assert.equal(getEl('detail-title').textContent, 'projB · 任务 B');
  assert.equal(taskB.custom_title, null);
});

test('7. Built CSS includes desktop .row-rename / selected .row-actions, mobile swipe-rename & tray-count=3, and 16px row-title-input', () => {
  const html = page();
  assert.match(html, /\.task:hover \.row-actions,\.task:focus-within \.row-actions,\.task\.selected \.row-actions\{display:inline-flex\}/);
  assert.match(html, /\.mark-read,\.row-rename,\.row-archive\{/);
  assert.match(html, /\.task\.is-row-editing\{/);
  assert.match(html, /\.swipe-act\.swipe-rename\{background:/);
  assert.match(html, /\.task-swipe\.swiped\[data-tray-count="3"\] \.task\{transform:translateX\(-204px\)\}/);
  assert.match(html, /\.row-rename\{display:none!important\}/);
  assert.match(html, /\.row-title-input\{[^}]*font-size:16px/);
});

test('8. Desktop .row-rename sits left of .row-archive, edits inline without changing selected, saves via Enter/403-fallback and syncs #detail-title when selected', async () => {
  const taskA = {
    session_id: '11111111-1111-4111-8111-111111111111',
    provider: 'codex',
    project_name: 'projA',
    title: 'projA-任务 A',
    auto_title: 'projA-任务 A',
    custom_title: null,
    status: 'completed',
    last_activity_at: 1700000200,
  };
  const taskB = {
    session_id: '22222222-2222-4222-8222-222222222222',
    provider: 'claude',
    project_name: 'projB',
    title: 'projB-任务 B',
    auto_title: 'projB-任务 B',
    custom_title: null,
    status: 'completed',
    unread: true,
    last_activity_at: 1700000100,
  };
  let failTitleWith403 = false;
  const {scope, getEl, fetchCalls, navigated} = makeHarness({
    tasks: [taskA, taskB],
    selected: taskA.session_id,
    fetchImpl: async (url, init) => {
      const body = JSON.parse(init.body);
      if (url.endsWith('/title') && failTitleWith403) {
        return {ok: false, status: 403, text: async () => ''};
      }
      const next = String(body.title ?? body.custom_title ?? '').trim();
      const target = url.includes(taskA.session_id) ? taskA : taskB;
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({
          ok: true,
          title: next || target.auto_title,
          custom_title: next || null,
          auto_title: target.auto_title,
        }),
      };
    },
  });
  scope.showTask();
  scope.renderList();

  // Check button ordering inside .row-actions: .row-rename is immediately left of .row-archive
  const wraps = getEl('list').querySelectorAll('.task-swipe');
  assert.equal(wraps.length, 2);
  const actionsB = wraps[1].querySelector('.row-actions');
  const btnClassesB = actionsB.children.map((el) => el.className);
  const renameIdx = btnClassesB.findIndex((c) => c.split(/\s+/).includes('row-rename'));
  const archiveIdx = btnClassesB.findIndex((c) => c.split(/\s+/).includes('row-archive'));
  assert.ok(renameIdx >= 0, '.row-rename must exist in .row-actions');
  assert.equal(renameIdx, archiveIdx - 1, '.row-rename must sit immediately left of .row-archive');
  const renameBtnB = wraps[1].querySelector('.row-rename');
  assert.equal(renameBtnB.textContent, '改名');

  // Clicking .row-rename on unselected row B opens inline edit WITHOUT changing selected or navigating
  const clickEv = renameBtnB.dispatch('click');
  assert.equal(clickEv.defaultPrevented, true);
  assert.equal(clickEv.propagationStopped, true);
  assert.equal(scope.selected, taskA.session_id);
  assert.equal(navigated.length, 0);

  const editRowB = getEl('list').querySelector('.is-row-editing');
  assert.ok(editRowB, 'inline editor row must mount');
  assert.equal(editRowB.tagName, 'DIV', 'inline editing row must be a div, not an anchor link');
  const inputB = getEl('list').querySelector('#row-title-input');
  assert.ok(inputB);
  assert.equal(inputB.value, '任务 B');
  assert.equal(inputB.focused, 1);
  assert.equal(inputB.selectedCount, 1);
  assert.equal(getEl('list').querySelector('#row-title-reset'), null, 'reset button hidden when no custom_title');

  // IME Enter does not submit
  inputB.value = '列表改名 B';
  inputB.dispatch('input');
  inputB.dispatch('keydown', {key: 'Enter', isComposing: true});
  await Promise.resolve();
  assert.equal(fetchCalls.length, 0);

  // Real Enter saves via /title, updates list row B, and keeps selected & #detail-title on A
  inputB.dispatch('keydown', {key: 'Enter', isComposing: false});
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, `/api/sessions/${taskB.session_id}/title`);
  assert.deepEqual(fetchCalls[0].body, {title: '列表改名 B'});
  assert.equal(taskB.custom_title, '列表改名 B');
  assert.equal(scope.selected, taskA.session_id);
  assert.equal(getEl('detail-title').textContent, 'projA · 任务 A');
  assert.equal(getEl('list').querySelector('#row-title-input'), null);
  assert.deepEqual(
    getEl('list').querySelectorAll('.task-title').map((el) => el.textContent),
    ['任务 A', '列表改名 B'],
  );

  // Renaming selected row A (with 403 gateway fallback -> /read mark_read:false) updates BOTH list & #detail-title
  failTitleWith403 = true;
  const renameBtnA = getEl('list').querySelectorAll('.task-swipe')[0].querySelector('.row-rename');
  renameBtnA.dispatch('click');
  const inputA = getEl('list').querySelector('#row-title-input');
  inputA.value = '主会话新名称';
  getEl('list').querySelector('#row-title-save').dispatch('click');
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(fetchCalls.length, 3);
  assert.equal(fetchCalls[1].url, `/api/sessions/${taskA.session_id}/title`);
  assert.equal(fetchCalls[2].url, `/api/sessions/${taskA.session_id}/read`);
  assert.deepEqual(fetchCalls[2].body, {custom_title: '主会话新名称', mark_read: false});
  assert.equal(taskA.custom_title, '主会话新名称');
  assert.equal(getEl('detail-title').textContent, 'projA · 主会话新名称');
  assert.equal(getEl('list').querySelectorAll('.task-title')[0].textContent, '主会话新名称');
});

test('9. Row edit Escape cancel, 恢复默认 reset, mutual exclusion between rows & detail editor, and inline error preservation', async () => {
  const taskA = {
    session_id: '11111111-1111-4111-8111-111111111111',
    provider: 'codex',
    project_name: 'projA',
    title: '自定义 A',
    auto_title: 'projA-原始 A',
    custom_title: '自定义 A',
    status: 'completed',
    last_activity_at: 1700000200,
  };
  const taskB = {
    session_id: '22222222-2222-4222-8222-222222222222',
    provider: 'claude',
    project_name: 'projB',
    title: 'projB-原始 B',
    auto_title: 'projB-原始 B',
    custom_title: null,
    status: 'completed',
    last_activity_at: 1700000100,
  };
  let failNext = false;
  const {scope, getEl, fetchCalls} = makeHarness({
    tasks: [taskA, taskB],
    selected: taskA.session_id,
    fetchImpl: async (url, init) => {
      if (failNext) {
        failNext = false;
        return {ok: false, status: 500, text: async () => JSON.stringify({error: '保存冲突'})};
      }
      const body = JSON.parse(init.body);
      const next = String(body.title ?? '').trim();
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({
          ok: true,
          title: next || taskA.auto_title,
          custom_title: next || null,
          auto_title: taskA.auto_title,
        }),
      };
    },
  });
  scope.showTask();
  scope.renderList();

  // Open detail header edit first, then click .row-rename on row A -> detail header edit closes cleanly
  getEl('rename-task-inline').dispatch('click');
  assert.equal(getEl('detail-title-editor').hidden, false);
  getEl('list').querySelectorAll('.task-swipe')[0].querySelector('.row-rename').dispatch('click');
  assert.equal(getEl('detail-title-editor').hidden, true);
  assert.equal(getEl('list').querySelector('#row-title-input').value, '自定义 A');
  assert.ok(getEl('list').querySelector('#row-title-reset'), '恢复默认 shown when custom_title is set');

  // Escape cancels row edit and restores normal row display
  const escEv = getEl('list').querySelector('#row-title-input').dispatch('keydown', {key: 'Escape'});
  assert.equal(escEv.defaultPrevented, true);
  assert.equal(escEv.propagationStopped, true);
  assert.equal(getEl('list').querySelector('#row-title-input'), null);
  assert.equal(getEl('list').querySelectorAll('a.task').length, 2);

  // Open row A edit, then click .row-rename on row B -> only row B is editing
  getEl('list').querySelectorAll('.task-swipe')[0].querySelector('.row-rename').dispatch('click');
  assert.equal(getEl('list').querySelector('#row-title-input').dataset.sessionId, taskA.session_id);
  getEl('list').querySelectorAll('.task-swipe')[1].querySelector('.row-rename').dispatch('click');
  assert.equal(getEl('list').querySelectorAll('.is-row-editing').length, 1);
  assert.equal(getEl('list').querySelector('#row-title-input').dataset.sessionId, taskB.session_id);

  // Starting detail header edit cancels row B edit
  getEl('rename-task-inline').dispatch('click');
  assert.equal(getEl('detail-title-editor').hidden, false);
  assert.equal(getEl('list').querySelector('#row-title-input'), null);

  // Open row A edit -> save error preserves typed value & surfaces .row-title-error inline
  getEl('list').querySelectorAll('.task-swipe')[0].querySelector('.row-rename').dispatch('click');
  const inputA = getEl('list').querySelector('#row-title-input');
  inputA.value = '保留中的草稿';
  failNext = true;
  getEl('list').querySelector('#row-title-save').dispatch('click');
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(getEl('list').querySelector('#row-title-input'), inputA, 'input node preserved on error');
  assert.equal(inputA.value, '保留中的草稿');
  const errEl = getEl('list').querySelector('.row-title-error');
  assert.equal(errEl.hidden, false);
  assert.match(errEl.textContent, /保存冲突/);

  // Clicking 恢复默认 clears custom_title and restores auto_title in both list & detail header
  getEl('list').querySelector('#row-title-reset').dispatch('click');
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(fetchCalls.at(-1).body, {title: ''});
  assert.equal(taskA.custom_title, null);
  assert.equal(taskA.title, 'projA-原始 A');
  assert.equal(getEl('detail-title').textContent, 'projA · 原始 A');
  assert.equal(getEl('list').querySelectorAll('.task-title')[0].textContent, '原始 A');
});

test('10. Background SSE renderList() does not clobber active #row-title-input; cancel/save reconciles; explicit filter/search cancels edit', async () => {
  const taskA = {
    session_id: '11111111-1111-4111-8111-111111111111',
    provider: 'codex',
    project_name: 'Alpha',
    title: '任务 A',
    auto_title: '任务 A',
    custom_title: null,
    status: 'completed',
    last_activity_at: 1700000200,
  };
  const taskB = {
    session_id: '22222222-2222-4222-8222-222222222222',
    provider: 'claude',
    project_name: 'Beta',
    title: '任务 B',
    auto_title: '任务 B',
    custom_title: null,
    status: 'completed',
    last_activity_at: 1700000100,
  };
  const {scope, getEl} = makeHarness({tasks: [taskA, taskB], selected: taskA.session_id});
  scope.renderList();

  // Start editing row A and type a draft
  getEl('list').querySelectorAll('.task-swipe')[0].querySelector('.row-rename').dispatch('click');
  const mountedInput = getEl('list').querySelector('#row-title-input');
  mountedInput.value = '正在输入的新标题';
  mountedInput.dispatch('input');
  const sigBeforeSSE = scope.listSignature;

  // Simulate background SSE/poll mutation (replacing tasks array like refreshOnce()) + renderList()
  scope.tasks = [
    {...taskA, last_activity_at: 1700000250},
    {...taskB, title: '任务 B（SSE 已更新）', auto_title: '任务 B（SSE 已更新）', last_activity_at: 1700000300},
  ];
  scope.renderList();

  // Exact same input node and live typed value remain untouched, and listSignature was NOT overwritten
  assert.equal(getEl('list').querySelector('#row-title-input'), mountedInput);
  assert.equal(mountedInput.value, '正在输入的新标题');
  assert.equal(mountedInput.focused, 1);
  assert.equal(scope.listSignature, sigBeforeSSE);

  // Cancelling edit immediately reconciles full list including SSE updates from taskB
  getEl('list').querySelector('#row-title-cancel').dispatch('click');
  assert.equal(getEl('list').querySelector('#row-title-input'), null);
  assert.deepEqual(
    getEl('list').querySelectorAll('.task-title').map((el) => el.textContent),
    ['任务 B（SSE 已更新）', '任务 A'],
  );

  // Explicit user filter/search/mode actions cancel active row edit first so filtering works
  for (const [action, cleanup] of [
    [() => scope.setTaskSearch('Alpha'), () => scope.setTaskSearch('')],
    [() => scope.setListMode('project'), () => scope.setListMode('recent')],
    [() => scope.setStatusFilter('running'), () => scope.setStatusFilter('all')],
    [() => scope.setHostFilter('claude'), () => scope.setHostFilter('all')],
  ]) {
    const renameBtn = getEl('list').querySelector('.row-rename');
    assert.ok(renameBtn);
    renameBtn.dispatch('click');
    assert.ok(getEl('list').querySelector('#row-title-input'));
    action();
    assert.equal(getEl('list').querySelector('#row-title-input'), null, 'explicit list filter/mode must exit row edit');
    cleanup();
  }
});

test('11. Mobile swipe tray includes 改名 (trayCount=3 unread, 2 read) and tapping .swipe-rename closes tray & opens inline row edit', () => {
  const unreadTask = {
    session_id: '33333333-3333-4333-8333-333333333333',
    provider: 'codex',
    project_name: 'MobileProj',
    title: '未读移动端会话',
    auto_title: '未读移动端会话',
    custom_title: null,
    status: 'completed',
    unread: true,
    last_activity_at: 1700000200,
  };
  const readTask = {
    session_id: '44444444-4444-4444-8444-444444444444',
    provider: 'claude',
    project_name: 'MobileProj',
    title: '已读移动端会话',
    auto_title: '已读移动端会话',
    custom_title: null,
    status: 'completed',
    unread: false,
    last_activity_at: 1700000100,
  };
  const {scope, getEl, navigated} = makeHarness({tasks: [unreadTask, readTask], selected: null, mobile: true});
  scope.renderList();

  const wraps = getEl('list').querySelectorAll('.task-swipe');
  assert.equal(wraps.length, 2);
  // Unread row tray: 已读 + 改名 + 归档 (trayCount = 3)
  assert.equal(wraps[0].dataset.trayCount, '3');
  assert.deepEqual(
    wraps[0].querySelector('.task-swipe-tray').children.map((el) => el.textContent),
    ['已读', '改名', '归档'],
  );
  // Read row tray: 改名 + 归档 (trayCount = 2)
  assert.equal(wraps[1].dataset.trayCount, '2');
  assert.deepEqual(
    wraps[1].querySelector('.task-swipe-tray').children.map((el) => el.textContent),
    ['改名', '归档'],
  );

  // Swipe open row 0 and tap .swipe-rename -> closes swipe tray & mounts focused inline row editor without navigating
  const row0 = wraps[0].querySelector('a.task');
  const tray0 = wraps[0].querySelector('.task-swipe-tray');
  row0.dispatch('touchstart', {touches: [{clientX: 280, clientY: 300}]});
  row0.dispatch('touchmove', {touches: [{clientX: 200, clientY: 304}]});
  row0.dispatch('touchend', {changedTouches: [{clientX: 200, clientY: 304}]});
  assert.equal(wraps[0].classList.contains('swiped'), true);

  tray0.querySelector('.swipe-rename').dispatch('click');
  assert.equal(wraps[0].classList.contains('swiped'), false);
  assert.equal(tray0.getAttribute('aria-hidden'), 'true');
  assert.equal(navigated.length, 0);
  const editRow = getEl('list').querySelector('.is-row-editing');
  assert.ok(editRow);
  assert.equal(editRow.tagName, 'DIV');
  const input = getEl('list').querySelector('#row-title-input');
  assert.ok(input);
  assert.equal(input.value, '未读移动端会话');
  assert.equal(input.focused, 1);
  assert.equal(input.selectedCount, 1);
});
