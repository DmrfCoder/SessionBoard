'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

const html = page();

function makeEl(tag, id = '') {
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
    textContent: '',
    innerHTML: '',
    value: '',
    title: '',
    href: '',
    type: '',
    hidden: false,
    disabled: false,
    checked: false,
    open: false,
    listeners,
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
    get firstChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
    setAttribute(name, value) {
      attrs.set(name, String(value));
      if (name === 'id') this.id = String(value);
    },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    append(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === 'object') {
          if (n.parentNode) n.remove();
          n.parentNode = this;
        }
        this.children.push(n);
      }
    },
    prepend(...nodes) {
      for (const n of [...nodes].reverse()) {
        if (n && typeof n === 'object') {
          if (n.parentNode) n.remove();
          n.parentNode = this;
        }
        this.children.unshift(n);
      }
    },
    replaceChildren(...nodes) {
      for (const old of this.children) {
        if (old && typeof old === 'object') old.parentNode = null;
      }
      this.children = [];
      this.append(...nodes);
    },
    insertBefore(node, ref) {
      if (node.parentNode) node.remove();
      node.parentNode = this;
      if (!ref) { this.children.push(node); return node; }
      const idx = this.children.indexOf(ref);
      if (idx < 0) this.children.push(node);
      else this.children.splice(idx, 0, node);
      return node;
    },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
    contains(target) {
      let cur = target;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    },
    matches(sel) {
      for (const part of sel.split(',')) {
        const s = part.trim();
        if (!s) continue;
        if (s.startsWith('.')) {
          if (this.classList.contains(s.slice(1))) return true;
        } else if (s.includes('.')) {
          const [t, c] = s.split('.');
          if ((!t || this.tagName === t.toUpperCase()) && this.classList.contains(c)) return true;
        } else if (this.tagName === s.toUpperCase()) {
          return true;
        }
      }
      return false;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (cur.matches && cur.matches(sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelector(sel) {
      const walk = (node) => {
        for (const child of node.children || []) {
          if (!child || typeof child !== 'object') continue;
          if (child.matches && child.matches(sel)) return child;
          const found = walk(child);
          if (found) return found;
        }
        return null;
      };
      return walk(this);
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
  };
  return el;
}

test('1. Compact 1-row quota summary bar updates from all 3 hosts, marks <=15% low, and toggles breakdown detail', async () => {
  assert.match(html, /class="mark brand-icon"[^>]*><svg viewBox="0 0 (?:16 16|24 24)"/);
  assert.ok(!html.includes("document.querySelector('.brand-icon').replaceChildren(hostIcon('claude'))"));
  assert.match(html, /id="quota-summary-bar"[^>]*aria-expanded="false"[^>]*aria-controls="quotas-detail"/);
  assert.match(html, /id="quotas-detail"\s+hidden/);

  const elements = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) {
      const el = makeEl('div', id);
      if (id === 'quotas-detail') el.hidden = true;
      elements.set(id, el);
    }
    return elements.get(id);
  };
  const payloads = {
    '/api/usage-limits': {
      windows: [
        {windowDurationMins: 300, remainingPercent: 84, resetsAt: Date.now() / 1000 + 3600},
        {windowDurationMins: 10080, remainingPercent: 53, resetsAt: Date.now() / 1000 + 86400},
      ],
    },
    '/api/claude-usage-limits': {
      sampledAt: Date.now() / 1000 - 60,
      windows: [
        {windowDurationMins: 300, remainingPercent: 100, resetsAt: Date.now() / 1000 + 3600},
        {windowDurationMins: 10080, remainingPercent: 10, resetsAt: Date.now() / 1000 + 172800},
      ],
    },
    '/api/antigravity-usage-limits': {
      sampledAt: Date.now() / 1000 - 30,
      planTier: 'Pro',
      windows: [
        {windowDurationMins: 300, remainingPercent: 76, resetsAt: Date.now() / 1000 + 7200},
        {windowDurationMins: 10080, remainingPercent: 92, resetsAt: Date.now() / 1000 + 300000},
      ],
    },
  };

  const scope = {
    Date, Math, Number, Object, Array, Map, Set, JSON,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    setTimeout() { return 1; },
    clearTimeout() {},
    $: getEl,
    document: {createElement: makeEl, querySelectorAll: () => []},
    fetch: async (url) => ({ok: true, text: async () => JSON.stringify(payloads[url] || {})}),
  };
  vm.createContext(scope);
  vm.runInContext(legacy('api.js', 'usage.js', 'composer-bindings.js'), scope);

  await Promise.all([
    scope.loadUsageLimits(),
    scope.loadClaudeUsage(false),
    scope.loadAntigravityUsage(false),
  ]);

  assert.equal(getEl('quota-pill-codex').className, 'quota-pill');
  assert.equal(getEl('quota-pill-codex-win').textContent, '7d');
  assert.equal(getEl('quota-pill-codex-val').textContent, '53%');

  assert.equal(getEl('quota-pill-claude').className, 'quota-pill low');
  assert.equal(getEl('quota-pill-claude-win').textContent, '7d');
  assert.equal(getEl('quota-pill-claude-val').textContent, '10%');

  assert.equal(getEl('quota-pill-antigravity').className, 'quota-pill');
  assert.equal(getEl('quota-pill-antigravity-win').textContent, '5h');
  assert.equal(getEl('quota-pill-antigravity-val').textContent, '76%');

  scope.updateQuotaSummaryPill('claude', [{windowDurationMins: 300, remainingPercent: 15}]);
  assert.equal(getEl('quota-pill-claude').className, 'quota-pill low');
  scope.updateQuotaSummaryPill('claude', [{windowDurationMins: 300, remainingPercent: 16}]);
  assert.equal(getEl('quota-pill-claude').className, 'quota-pill');

  assert.equal(getEl('quotas-detail').hidden, true);
  getEl('quota-summary-bar').dispatch('click');
  assert.equal(getEl('quotas-detail').hidden, false);
  assert.equal(getEl('quota-summary-bar').getAttribute('aria-expanded'), 'true');
  getEl('quota-summary-bar').dispatch('click');
  assert.equal(getEl('quotas-detail').hidden, true);
  assert.equal(getEl('quota-summary-bar').getAttribute('aria-expanded'), 'false');
});

test('2. Process logs default collapsed with step count & snippet, preserve manual expand, and obey 精简过程 toggle', () => {
  const elements = new Map();
  const storage = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) elements.set(id, makeEl('div', id));
    return elements.get(id);
  };
  const messagesEl = getEl('messages');
  const task = {session_id: 'sess-proc', provider: 'antigravity', status: 'running'};

  const scope = {
    JSON, Map, Set, Date, Number, Intl,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    selected: 'sess-proc',
    tasks: [task],
    followup: null,
    selectedProvider: () => 'antigravity',
    providerName: () => 'Antigravity',
    assistantLabel(label, _p, proc) { label.textContent = proc ? '过程记录' : 'Antigravity'; },
    boardPath: (p) => p,
    renderMarkdown(el, src) { el.textContent = src; },
    finalOnly: false,
    finalOnlyKey: 'codex-session-board-final-only:',
    localStorage: {
      getItem: (k) => storage.get(k) ?? null,
      setItem: (k, v) => storage.set(k, String(v)),
    },
    serverMessages: [
      {role: 'user', text: '跑回归测试'},
      {role: 'assistant', phase: 'commentary', text: '读取 `scripts/server.py`', reply_source: 'app'},
      {role: 'assistant', phase: 'commentary', text: '写入 `m1-ui-verification.md`', reply_source: 'app'},
      {role: 'assistant', phase: 'final_answer', text: '第一轮完成', reply_source: 'app'},
      {role: 'user', text: '继续检查预算开关'},
      {role: 'assistant', phase: 'commentary', text: 'Run budget preferences tests', reply_source: 'cli'},
    ],
    messageNodes: new Map(),
    messages: messagesEl,
    $: getEl,
    empty: (text) => Object.assign(makeEl('div'), {className: 'detail-empty', textContent: text}),
    conversationScroller: {beforeRender() {}, afterRender() {}},
    optimisticBySession: new Map(),
    document: {createElement: makeEl},
    setTimeout, clearTimeout,
  };

  vm.createContext(scope);
  vm.runInContext(legacy('messages.js', 'outbox.js', 'conversation.js', 'detail-bindings.js'), scope);

  scope.renderConversation();
  assert.equal(messagesEl.children.length, 5);

  const doneProc = messagesEl.children[1];
  const doneDetails = doneProc.querySelector('.process-details');
  assert.equal(doneDetails.open, false);
  assert.equal(doneProc.dataset.live, undefined);
  assert.match(doneProc.querySelector('.process-summary-text').textContent, /已执行 2 步工具调用 · 写入 m1-ui-verification\.md/);
  assert.equal(doneProc.querySelector('.process-pill-src').textContent, 'App');

  const liveProc = messagesEl.children[4];
  const liveDetails = liveProc.querySelector('.process-details');
  assert.equal(liveDetails.open, false);
  assert.equal(liveProc.dataset.live, '1');
  assert.match(liveProc.querySelector('.process-summary-text').textContent, /正在执行第 1 步 · Run budget preferences tests/);
  assert.equal(liveProc.querySelector('.process-pill-src').textContent, 'CLI');

  doneDetails.open = true;
  liveDetails.open = true;
  scope.serverMessages.push({role: 'assistant', phase: 'commentary', text: 'Verify edge cases', reply_source: 'cli'});
  scope.renderConversation();
  assert.equal(messagesEl.children[1].querySelector('.process-details').open, true);
  assert.equal(messagesEl.children[4].querySelector('.process-details').open, true);
  assert.match(messagesEl.children[4].querySelector('.process-summary-text').textContent, /正在执行第 2 步 · Verify edge cases/);

  getEl('final-only-btn').dispatch('click');
  assert.equal(scope.finalOnly, true);
  assert.equal(getEl('final-only').checked, true);
  assert.equal(getEl('final-only-btn').getAttribute('aria-pressed'), 'true');
  assert.equal(getEl('final-only-btn').classList.contains('active'), true);
  assert.equal(messagesEl.classList.contains('final-only-mode'), true);
  assert.equal(storage.get('codex-session-board-final-only:sess-proc'), 'true');
  assert.match(html, /\.final-only-mode \.message\.process:not\(\[data-live="1"\]\)\{display:none\}/);

  task.status = 'completed';
  scope.renderConversation();
  assert.equal(messagesEl.children[4].dataset.live, undefined);
  assert.match(messagesEl.children[4].querySelector('.process-summary-text').textContent, /已执行 2 步工具调用 · Verify edge cases/);
  assert.equal(messagesEl.classList.contains('final-only-mode'), true);

  getEl('final-only-btn').dispatch('click');
  assert.equal(scope.finalOnly, false);
  assert.equal(messagesEl.classList.contains('final-only-mode'), false);
});

test('3. Detail ⋯ overflow menu exposes terminal command, open-app, session ID copy, archive toggle, and clean titles', async () => {
  const elements = new Map();
  const docListeners = new Map();
  const copied = [];
  const archivedCalls = [];
  const getEl = (id) => {
    if (!elements.has(id)) {
      const el = makeEl('div', id);
      if (['detail-more-menu', 'lightbox', 'file-preview-modal', 'new-task-modal', 'settings-panel'].includes(id)) {
        el.hidden = true;
      }
      elements.set(id, el);
    }
    return elements.get(id);
  };
  const wrap = getEl('detail-more-wrap');
  wrap.append(getEl('detail-more-btn'), getEl('detail-more-menu'));
  getEl('detail-more-menu').append(
    getEl('copy-screen'), getEl('open-app'), getEl('copy-session-id'), getEl('detail-archive-btn'),
  );

  const task = {
    session_id: '11111111-1111-4111-8111-111111111111',
    native_session_id: 'native-abc-1234',
    provider: 'claude',
    project_name: 'SessionBoard',
    title: 'SessionBoard-V2 极简重构验收',
    status: 'completed',
    board_archived: false,
    desktop_local_id: 'local_xyz99',
    resume_command: 'cd /work/sb && claude --resume native-abc-1234',
  };

  const scope = {
    Date, Math, Number, String, Array, Map, Set, Object, Promise, Error, Intl, RegExp,
    Option: function(t, v) { this.text = t; this.value = v; },
    selected: task.session_id,
    draft: null,
    tasks: [task],
    followup: null,
    busy: false,
    interruptBusy: false,
    interruptNotice: '',
    quote: null,
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    modelCatalog: [],
    pendingPhotos: [],
    questionGroups: [],
    confirmationBySession: new Map(),
    optimisticBySession: new Map(),
    location: {hostname: '127.0.0.1'},
    boardBase: '',
    $: getEl,
    document: {
      createElement: makeEl,
      createTextNode: (text) => ({tagName: '#TEXT', textContent: String(text), parentNode: null}),
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    hostIcon: () => makeEl('span'),
    usageText: () => '1.2M tok · 45秒',
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    copyText: async (text) => { copied.push(text); return true; },
    setArchived: async (id, archived) => { archivedCalls.push([id, archived]); task.board_archived = archived; scope.showTask(); },
    setTimeout: (fn) => { fn(); return 1; },
    clearTimeout() {},
  };

  vm.createContext(scope);
  vm.runInContext(legacy(
    'settings.js',
    'hosts.js',
    'task-row.js',
    'task-view.js',
    'composer.js',
    'approval.js',
    'detail-bindings.js',
    'overlays.js',
    'overlay-bindings.js',
  ), scope);

  assert.equal(scope.cleanTaskTitle(task), 'V2 极简重构验收');
  assert.equal(scope.cleanTaskTitle({project_name: 'eat', title: 'eat-eat问题优化'}), 'eat问题优化');
  assert.equal(scope.cleanTaskTitle({project_name: '吃饭有谱', title: 'M1 验收'}), 'M1 验收');

  scope.showTask();
  assert.equal(getEl('detail-title').textContent, 'SessionBoard · V2 极简重构验收');
  assert.equal(getEl('copy-screen').hidden, false);
  assert.match(getEl('copy-screen').dataset.cmd, /claude --resume native-abc-1234/);
  assert.equal(getEl('open-app').hidden, false);
  assert.equal(getEl('open-app').textContent, '在 Claude 中打开 ↗');
  assert.equal(getEl('detail-archive-btn').textContent, '归档此会话');

  assert.equal(getEl('detail-more-menu').hidden, true);
  getEl('detail-more-btn').dispatch('click');
  assert.equal(getEl('detail-more-menu').hidden, false);
  assert.equal(getEl('detail-more-btn').getAttribute('aria-expanded'), 'true');

  getEl('copy-session-id').dispatch('click');
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(copied, ['native-abc-1234']);

  if (getEl('detail-more-menu').hidden) getEl('detail-more-btn').dispatch('click');
  getEl('detail-archive-btn').dispatch('click');
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(archivedCalls, [[task.session_id, true]]);
  assert.equal(getEl('detail-archive-btn').textContent, '取消归档');
  assert.equal(getEl('detail-more-menu').hidden, true);

  getEl('detail-more-btn').dispatch('click');
  assert.equal(getEl('detail-more-menu').hidden, false);
  const outsideTarget = makeEl('div');
  for (const fn of docListeners.get('pointerdown') || []) fn({target: outsideTarget});
  assert.equal(getEl('detail-more-menu').hidden, true);
});

test('4. Mobile left-swipe on .task reveals swipe action tray while ignoring vertical scroll', async () => {
  const markedRead = [];
  const archiveRequests = [];
  const navigated = [];

  const tasks = [
    {session_id: 's1', provider: 'claude', project_name: '记账', title: '家庭预算', status: 'completed', unread: true, last_activity_at: 1700000200},
    {session_id: 's2', provider: 'codex', project_name: '热点', title: '索引巡检', status: 'completed', unread: false, last_activity_at: 1700000100},
  ];
  const scope = {
    Date, Math, Number, String, Array, Map, Set, Object, Intl, JSON,
    tasks,
    selected: null,
    boardPath: (p) => p,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    localStorage: {getItem: () => null, setItem() {}},
    document: {
      createElement: makeEl,
      createTextNode: (text) => ({tagName: '#TEXT', textContent: String(text), parentNode: null}),
      querySelectorAll: () => [],
    },
    $: () => makeEl('div'),
    list: makeEl('nav'),
    hostIcon: () => makeEl('span'),
    usageText: () => '',
    matchMedia: () => ({matches: true}),
    requestAnimationFrame: (fn) => { fn(); return 1; },
    cancelAnimationFrame() {},
    navigateToTask: (id) => navigated.push(id),
    markRead: (id) => markedRead.push(id),
    fetch: async (url, opts) => {
      archiveRequests.push([url, JSON.parse(opts.body)]);
      return {ok: true, status: 200, text: async () => '{"ok":true}'};
    },
    setTimeout() { return 1; },
    clearTimeout() {},
  };
  vm.createContext(scope);
  vm.runInContext(legacy('task-row.js', 'task-list.js'), scope);

  const wrap1 = scope.listRow(tasks[0]);
  const row1 = wrap1.querySelector('a.task');
  const tray1 = wrap1.querySelector('.task-swipe-tray');
  assert.equal(wrap1.dataset.trayCount, '3');
  assert.equal(tray1.querySelector('.swipe-read').textContent, '已读');
  assert.equal(tray1.querySelector('.swipe-rename').textContent, '改名');
  assert.equal(tray1.querySelector('.swipe-archive').textContent, '归档');

  row1.dispatch('touchstart', {touches: [{clientX: 240, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 230, clientY: 230}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 225, clientY: 220}]});
  assert.equal(wrap1.classList.contains('swiped'), false);

  row1.dispatch('touchstart', {touches: [{clientX: 260, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 215, clientY: 240}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 215, clientY: 240}]});
  assert.equal(wrap1.classList.contains('swiped'), false);

  row1.dispatch('touchstart', {touches: [{clientX: 280, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 215, clientY: 306}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 215, clientY: 306}]});
  assert.equal(wrap1.classList.contains('swiped'), true);
  assert.equal(tray1.getAttribute('aria-hidden'), 'false');

  row1.dispatch('click');
  assert.equal(navigated.length, 0);

  const wrap2 = scope.listRow(tasks[1]);
  const row2 = wrap2.querySelector('a.task');
  assert.equal(wrap2.dataset.trayCount, '2');
  assert.equal(wrap2.querySelector('.swipe-rename').textContent, '改名');
  row2.dispatch('touchstart', {touches: [{clientX: 280, clientY: 360}]});
  row2.dispatch('touchmove', {touches: [{clientX: 210, clientY: 365}]});
  row2.dispatch('touchend', {changedTouches: [{clientX: 210, clientY: 365}]});
  assert.equal(wrap2.classList.contains('swiped'), true);
  assert.equal(wrap1.classList.contains('swiped'), false);

  tray1.querySelector('.swipe-read').dispatch('click');
  assert.deepEqual(markedRead, ['s1']);
  wrap2.querySelector('.swipe-archive').dispatch('click');
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(archiveRequests, [['/api/sessions/s2/archive', {archived: true}]]);
  assert.equal(tasks[1].board_archived, true);
  assert.equal(wrap2.classList.contains('swiped'), false);

  tray1.querySelector('.swipe-rename').dispatch('click');
  assert.equal(wrap1.classList.contains('swiped'), false);
  assert.equal(scope.list.querySelector('.row-title-input')?.dataset?.sessionId, 's1');

  assert.match(html, /\.row-actions,\.mark-read,\.row-archive\{display:none!important\}/);
  assert.match(html, /\.row-rename\{display:none!important\}/);
  assert.match(html, /\.task-swipe\.swiped\[data-tray-count="3"\] \.task\{transform:translateX\(-204px\)\}/);
});

test('5. Mobile typing (keyboard-open) UX: compact 38px prompt, slim header/pill CSS, first-tap send, blank-tap/drag blur, and scroll-follow', () => {
  const input = {value: '', clientWidth: 280, scrollTop: 0, scrollHeight: 38, clientHeight: 38, style: {height: ''}};
  const css = {minHeight: '', maxHeight: '112px', font: '16px sans-serif', lineHeight: '23px', borderTopWidth: '0', borderBottomWidth: '0'};
  const resizeEnv = {$: () => input, getComputedStyle: () => css, JSON};
  vm.createContext(resizeEnv);
  vm.runInContext(legacy('prompt-size.js'), resizeEnv);
  resizeEnv.resizePrompt();
  assert.equal(input.style.height, '38px');

  input.value = '第一行\n第二行\n第三行';
  input.scrollHeight = 84;
  resizeEnv.resizePrompt();
  assert.equal(input.style.height, '84px');

  input.value = 'a\nb\nc\nd\ne\nf';
  input.scrollHeight = 160;
  resizeEnv.resizePrompt();
  assert.equal(input.style.height, '112px');

  assert.match(html, /\.compose-box textarea:placeholder-shown\{white-space:nowrap;overflow:hidden;text-overflow:ellipsis\}/);
  assert.match(html, /#model-chips \.chip\{[^}]*align-items:center/);
  assert.match(html, /\.chip \.chip-main\{[^}]*white-space:nowrap\}/);
  assert.match(html, /\.chip \.chip-sub\{[^}]*white-space:nowrap;flex:none\}/);
  assert.match(html, /\.effort-track \.chip\{[^}]*flex:1 0 auto;white-space:nowrap/);
  assert.match(html, /\.shell\{[^}]*grid-template-columns:384px minmax\(0,1fr\)/);
  assert.match(html, /\.keyboard-open \.detail-head\{height:38px;min-height:38px;padding:4px 10px/);
  assert.match(html, /\.keyboard-open \.detail-meta,\.keyboard-open \.detail-actions\{display:none!important\}/);
  assert.match(html, /\.keyboard-open \.composer-area\{[^}]*padding:4px 8px 4px/);
  assert.match(html, /\.keyboard-open \.compose-bar,\.keyboard-open \.compose-bar-left\{display:contents\}/);
  assert.match(html, /\.keyboard-open \.settings-toggle\{display:none!important\}/);

  let focused = false;
  let keepBottomCalls = 0;
  let closeSettingsCalls = 0;
  const values = new Map();
  const root = {
    clientHeight: 800,
    style: {
      getPropertyValue: (k) => values.get(k) || '',
      setProperty: (k, v) => values.set(k, v),
      removeProperty: (k) => values.delete(k),
    },
  };
  const shell = makeEl('main', 'shell');
  const viewport = {height: 800, scale: 1, offsetTop: 0};
  const vpScope = {
    Number, Math, innerHeight: 800,
    document: {documentElement: root, activeElement: {matches: () => focused}},
    window: {visualViewport: viewport},
    $: () => shell,
    matchMedia: () => ({matches: true}),
    resizePrompt() {},
    closeSettings() { closeSettingsCalls++; },
    conversationScroller: {keepBottomIfNear() { keepBottomCalls++; }},
  };
  vm.createContext(vpScope);
  vm.runInContext(legacy('viewport-state.js', 'viewport.js'), vpScope);

  vpScope.syncMobileViewport();
  assert.equal(keepBottomCalls, 0);
  assert.equal(closeSettingsCalls, 0);

  focused = true;
  viewport.height = 390;
  vpScope.syncMobileViewport();
  assert.equal(shell.classList.contains('keyboard-open'), true);
  assert.equal(keepBottomCalls, 1);
  assert.equal(closeSettingsCalls, 1);

  viewport.height = 388;
  vpScope.syncMobileViewport();
  assert.equal(keepBottomCalls, 1);

  focused = false;
  viewport.height = 800;
  vpScope.syncMobileViewport();
  assert.equal(shell.classList.contains('keyboard-open'), false);
  focused = true;
  viewport.height = 390;
  vpScope.syncMobileViewport();
  assert.equal(keepBottomCalls, 2);

  let blurs = 0;
  let selectedText = '';
  let inputFocused = true;
  const conv = makeEl('div', 'conversation');
  const blankArea = makeEl('div');
  const linkEl = makeEl('a');
  const btnEl = makeEl('button');
  const summaryEl = makeEl('summary');
  const codeRef = makeEl('code');
  codeRef.className = 'file-code-ref';
  const nextStep = makeEl('div');
  nextStep.className = 'next-step';
  const nextStepChild = makeEl('span');
  nextStep.append(nextStepChild);
  conv.append(blankArea, linkEl, btnEl, summaryEl, codeRef, nextStep);

  const sendBtn = makeEl('button', 'send');
  const promptEl = makeEl('textarea', 'prompt');
  const elems = new Map([['send', sendBtn], ['prompt', promptEl]]);
  const dismissScope = {
    Number, Math,
    conversation: conv,
    textEntryFocused: () => inputFocused,
    window: {getSelection: () => ({toString: () => selectedText})},
    document: {
      activeElement: {blur() { blurs++; inputFocused = false; }},
      addEventListener() {},
      querySelectorAll: () => [],
    },
    addEventListener() {},
    schedulePromptResize() {},
    closeSettings() { closeSettingsCalls++; },
    $: (id) => elems.get(id) || makeEl('div', id),
  };
  vm.createContext(dismissScope);
  vm.runInContext(legacy('viewport-bindings.js', 'composer-bindings.js'), dismissScope);

  const beforeFocusClose = closeSettingsCalls;
  promptEl.dispatch('focus');
  assert.equal(closeSettingsCalls, beforeFocusClose + 1);

  for (const interactive of [linkEl, btnEl, summaryEl, codeRef, nextStepChild]) {
    inputFocused = true;
    conv.dispatch('click', {target: interactive});
    assert.equal(blurs, 0);
  }

  selectedText = '选中的文字';
  conv.dispatch('click', {target: blankArea});
  assert.equal(blurs, 0);
  selectedText = '';

  conv.dispatch('click', {target: blankArea});
  assert.equal(blurs, 1);

  inputFocused = true;
  conv.dispatch('touchstart', {touches: [{clientY: 300}]});
  conv.dispatch('touchmove', {touches: [{clientY: 285}]});
  assert.equal(blurs, 1);
  conv.dispatch('touchmove', {touches: [{clientY: 270}]});
  assert.equal(blurs, 2);
  conv.dispatch('touchend', {});

  sendBtn.disabled = false;
  assert.equal(sendBtn.dispatch('mousedown').defaultPrevented, true);
  sendBtn.disabled = true;
  assert.equal(sendBtn.dispatch('mousedown').defaultPrevented, false);
});

test('10. Quota bar hides uninstalled hosts, dismisses popover on outside click/backdrop, moves settings icon into brand row, aligns desktop host filters, and iconifies detail header without mobile clipping', async () => {
  // Structural & CSS guarantees for items 1-7
  assert.match(html, /<div class="brand-row">[\s\S]*?id="task-search-toggle"[\s\S]*?id="open-settings"[\s\S]*?<svg[\s\S]*?id="new-task"/);
  assert.doesNotMatch(html, /<div class="console-nav" id="console-nav"[^>]*>[\s\S]*?id="open-settings"/);
  assert.match(html, /\.console-nav:not\(:has\(button:not\(\[hidden\]\)\)\)\{display:none\}/);
  assert.match(html, /<div class="view-bar"><div class="list-mode"[\s\S]*?<\/div><div class="host-filters-slot" id="host-filters-slot" hidden><\/div><\/div><div class="quick-utils" id="list-quick-utils"><\/div>/);
  assert.match(html, /\.mark\.brand-icon,\.brand-row h1\{display:none\}/);
  assert.match(html, /\.sidebar-footer\{[^}]*backdrop-filter:none;-webkit-backdrop-filter:none/);
  assert.match(html, /\.detail-head\{[^}]*backdrop-filter:none;-webkit-backdrop-filter:none/);
  assert.match(html, /\.detail-actions\{[^}]*overflow:visible/);
  for (const id of ['share-session-btn', 'team-mode-btn', 'final-only-btn', 'chat-search-toggle', 'pin-task']) {
    assert.match(html, new RegExp(`class="pill-toggle icon-action[^"]*" id="${id}"[\\s\\S]*?<svg[\\s\\S]*?<span class="sr-only"`));
  }

  // Runtime test for Items 1, 2, 3: uninstalled host hiding + divider cleanup + click-outside & backdrop dismissal
  const elements = new Map();
  const docListeners = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) {
      const el = makeEl('div', id);
      if (id === 'quotas-detail' || id === 'quota-backdrop') el.hidden = true;
      el.style = {};
      el.contains = (target) => target === el || el.children.includes(target);
      elements.set(id, el);
    }
    return elements.get(id);
  };
  const d1 = makeEl('span', 'd1');
  const d2 = makeEl('span', 'd2');
  getEl('quota-summary-bar').querySelectorAll = (sel) => sel === '.quota-divider' ? [d1, d2] : [];
  getEl('quota-summary-bar').getBoundingClientRect = () => ({top: 760, bottom: 796});

  const insideNode = makeEl('button', 'inside-sync');
  getEl('quotas-detail').children.push(insideNode);
  const outsideNode = makeEl('div', 'outside-area');

  const payloads = {
    '/api/usage-limits': {installed: true, windows: [{windowDurationMins: 10080, remainingPercent: 85}]},
    '/api/claude-usage-limits': {installed: false, cliMissing: true, windows: [], sampledAt: null},
    '/api/antigravity-usage-limits': {installed: true, cliMissing: true, windows: [], sampledAt: null},
  };
  const scope = {
    Date, Math, Number, Object, Array, Map, Set, JSON,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    setTimeout() { return 1; },
    clearTimeout() {},
    window: {innerWidth: 390, innerHeight: 844, addEventListener() {}},
    tasks: [{session_id: 's1', provider: 'antigravity', status: 'completed'}],
    $: getEl,
    document: {
      createElement: makeEl,
      querySelectorAll: () => [],
      addEventListener(type, fn) { (docListeners.get(type) ?? docListeners.set(type, []).get(type)).push(fn); },
    },
    fetch: async (url) => ({ok: true, text: async () => JSON.stringify(payloads[url] || {})}),
  };
  vm.createContext(scope);
  vm.runInContext(legacy('api.js', 'usage.js', 'composer-bindings.js'), scope);

  await Promise.all([
    scope.loadUsageLimits(),
    scope.loadClaudeUsage(false),
    scope.loadAntigravityUsage(false),
  ]);

  assert.equal(getEl('quota-pill-codex').hidden, false);
  assert.equal(getEl('quota-pill-claude').hidden, true, 'uninstalled claude pill must hide');
  assert.equal(getEl('claude-quota').hidden, true, 'uninstalled claude detail row must hide');
  assert.equal(getEl('quota-pill-antigravity').hidden, false);
  assert.equal(d1.hidden, false, 'divider between visible codex and antigravity stays shown');
  assert.equal(d2.hidden, true, 'redundant divider next to hidden claude must hide');

  // Switching to a machine where Claude IS installed restores it immediately
  scope.setInstalledHosts({codex: true, claude: true, antigravity: false});
  scope.tasks = [{session_id: 's2', provider: 'claude', status: 'completed'}];
  scope.syncQuotaVisibility();
  assert.equal(getEl('quota-pill-claude').hidden, false);
  assert.equal(getEl('quota-pill-antigravity').hidden, true);
  assert.equal(d1.hidden, false);
  assert.equal(d2.hidden, true);

  // Mobile popover opens with computed bottom offset + backdrop, ignores inside click, closes on outside tap & backdrop tap
  getEl('quota-summary-bar').dispatch('click');
  assert.equal(getEl('quotas-detail').hidden, false);
  assert.equal(getEl('quota-backdrop').hidden, false);
  assert.equal(getEl('quotas-detail').style.bottom, '92px');
  assert.equal(getEl('quota-summary-bar').getAttribute('aria-expanded'), 'true');

  for (const fn of docListeners.get('pointerdown') || []) fn({target: insideNode});
  assert.equal(getEl('quotas-detail').hidden, false, 'clicking inside popover must not close it');

  let outsidePrevented = false, outsideStopped = false;
  for (const fn of docListeners.get('pointerdown') || []) fn({
    type: 'pointerdown',
    target: outsideNode,
    preventDefault() { outsidePrevented = true; },
    stopPropagation() { outsideStopped = true; },
  });
  assert.equal(getEl('quotas-detail').hidden, true, 'clicking outside popover must close it');
  assert.equal(getEl('quota-backdrop').hidden, true);
  assert.equal(getEl('quota-summary-bar').getAttribute('aria-expanded'), 'false');
  assert.equal(outsidePrevented, true, 'outside dismiss must prevent click-through default action');
  assert.equal(outsideStopped, true, 'outside dismiss must stop click-through propagation');

  // Backdrop click also closes cleanly without propagating
  getEl('quota-summary-bar').dispatch('click');
  assert.equal(getEl('quotas-detail').hidden, false);
  const bdEv = getEl('quota-backdrop').dispatch('click');
  assert.equal(getEl('quotas-detail').hidden, true);
  assert.equal(bdEv.defaultPrevented, true);
  assert.equal(bdEv.propagationStopped, true);

  // Mobile CSS hides redundant connected pill when online while preserving loading/error states
  assert.match(html, /\.brand-title-wrap:has\(\.connection:not\(\.loading\):not\(\.error\)\)\{display:none\}/);
  assert.match(html, /\.connection\.error\{display:inline-flex/);
  // Loading spinner animations must reference the defined @keyframes status-spin (never nonexistent img-spin)
  assert.match(html, /@keyframes status-spin\{/);
  assert.match(html, /\.sync-state\.loading::before\{[^}]*animation:status-spin\b/);
  assert.match(html, /\.queued-thumb\.is-img-loading::after\{[^}]*animation:status-spin\b/);
  assert.doesNotMatch(html, /animation:img-spin\b/);

  // Item 6: mobile list-view tabBadge format includes online status indicator
  const tabBadgeMod = await import('../web/src/tab-badge.js');
  assert.equal(tabBadgeMod.formatTabTitle(0, 'Tower', '', {compact: true, connectionStatus: 'online'}), '🟢 Tower');
  assert.equal(tabBadgeMod.formatTabTitle(0, 'Tower', '', {compact: true, connectionStatus: 'error'}), '🔴 Tower · 离线');
  assert.equal(tabBadgeMod.formatTabTitle(0, 'Tower', 'SessionBoard · tower', {compact: true, connectionStatus: 'online'}), 'SessionBoard · tower');
});
