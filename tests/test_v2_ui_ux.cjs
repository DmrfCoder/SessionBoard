const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');

const html = fs.readFileSync(process.env.DASHBOARD_HTML || 'assets/dashboard.html', 'utf8');

function section(start, end) {
  const a = html.indexOf(start);
  const b = html.indexOf(end, a);
  assert.ok(a >= 0 && b > a, `Missing slice: ${start} -> ${end}`);
  return html.slice(a, b);
}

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
      const walk = node => {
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
  // Static HTML checks: independent split-deck SVG brand logo (not Claude icon) + hidden #quotas-detail by default
  assert.match(html, /class="mark brand-icon"[^>]*><svg viewBox="0 0 16 16"/);
  assert.ok(!html.includes("document.querySelector('.brand-icon').replaceChildren(hostIcon('claude'))"));
  assert.match(html, /id="quota-summary-bar"[^>]*aria-expanded="false"[^>]*aria-controls="quotas-detail"/);
  assert.match(html, /id="quotas-detail"\s+hidden/);

  const elements = new Map();
  const getEl = id => {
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
    Date, Math, Number, Object, Array,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    setTimeout() { return 1; },
    clearTimeout() {},
    $: getEl,
    document: {createElement: makeEl},
    fetch: async url => ({ok: true, text: async () => JSON.stringify(payloads[url] || {})}),
  };
  vm.createContext(scope);
  vm.runInContext([
    section('  function quotaWindowName(', '  async function loadModels('),
    section('  async function readJson(', '  function newDraftId('),
  ].join('\n'), scope);

  // Wire the #quota-summary-bar click toggle from dashboard.html
  const toggleLine = html.slice(
    html.indexOf("$('quota-summary-bar')?.addEventListener("),
    html.indexOf('\n', html.indexOf("$('quota-summary-bar')?.addEventListener("))
  );
  vm.runInContext(toggleLine, scope);

  await Promise.all([
    scope.loadUsageLimits(),
    scope.loadClaudeUsage(false),
    scope.loadAntigravityUsage(false),
  ]);

  // Codex: tightest is 7d 53% (normal)
  assert.equal(getEl('quota-pill-codex').className, 'quota-pill');
  assert.equal(getEl('quota-pill-codex-win').textContent, '7d');
  assert.equal(getEl('quota-pill-codex-val').textContent, '53%');

  // Claude: 5h 100% + 7d 10% -> tightest is 7d 10% with .low alert class
  assert.equal(getEl('quota-pill-claude').className, 'quota-pill low');
  assert.equal(getEl('quota-pill-claude-win').textContent, '7d');
  assert.equal(getEl('quota-pill-claude-val').textContent, '10%');

  // Antigravity: tightest is 5h 76% (normal)
  assert.equal(getEl('quota-pill-antigravity').className, 'quota-pill');
  assert.equal(getEl('quota-pill-antigravity-win').textContent, '5h');
  assert.equal(getEl('quota-pill-antigravity-val').textContent, '76%');

  // Boundary check: 15% is low, 16% is not low
  scope.updateQuotaSummaryPill('claude', [{windowDurationMins: 300, remainingPercent: 15}]);
  assert.equal(getEl('quota-pill-claude').className, 'quota-pill low');
  scope.updateQuotaSummaryPill('claude', [{windowDurationMins: 300, remainingPercent: 16}]);
  assert.equal(getEl('quota-pill-claude').className, 'quota-pill');

  // Click #quota-summary-bar toggles #quotas-detail open and closed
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
  const getEl = id => {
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
    boardPath: p => p,
    renderMarkdown(el, src) { el.textContent = src; },
    finalOnly: false,
    finalOnlyKey: 'codex-session-board-final-only:',
    localStorage: {
      getItem: k => storage.get(k) ?? null,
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
    empty: text => Object.assign(makeEl('div'), {className: 'detail-empty', textContent: text}),
    conversationScroller: {beforeRender() {}, afterRender() {}},
    optimisticBySession: new Map(),
    document: {createElement: makeEl},
    setTimeout, clearTimeout,
  };

  vm.createContext(scope);
  vm.runInContext([
    section('  function copyButton(', '  // How many server messages'),
    section('  function optimisticItems(', '  function updateClaudeDelivery('),
    section('  function optimisticNode(', '  async function markRead('),
    section('  function setFinalOnly(', "  $('clear-quote').addEventListener("),
  ].join('\n'), scope);

  scope.renderConversation();
  assert.equal(messagesEl.children.length, 5);

  // Completed historical process block: collapsed by default, shows step count + latest snippet, NOT live
  const doneProc = messagesEl.children[1];
  const doneDetails = doneProc.querySelector('.process-details');
  assert.equal(doneDetails.open, false, 'process logs must default to collapsed');
  assert.equal(doneProc.dataset.live, undefined, 'completed process block must not have data-live');
  assert.match(doneProc.querySelector('.process-summary-text').textContent, /已执行 2 步工具调用 · 写入 m1-ui-verification\.md/);
  assert.equal(doneProc.querySelector('.process-pill-src').textContent, 'App');

  // Actively running tail process block: collapsed by default, marked data-live="1", shows live wording + CLI tag
  const liveProc = messagesEl.children[4];
  const liveDetails = liveProc.querySelector('.process-details');
  assert.equal(liveDetails.open, false);
  assert.equal(liveProc.dataset.live, '1', 'running tail process block must carry data-live="1"');
  assert.match(liveProc.querySelector('.process-summary-text').textContent, /正在执行第 1 步 · Run budget preferences tests/);
  assert.equal(liveProc.querySelector('.process-pill-src').textContent, 'CLI');

  // Manually expand both process blocks and append a new step -> open state MUST persist across renderConversation()
  doneDetails.open = true;
  liveDetails.open = true;
  scope.serverMessages.push({role: 'assistant', phase: 'commentary', text: 'Verify edge cases', reply_source: 'cli'});
  scope.renderConversation();
  assert.equal(messagesEl.children[1].querySelector('.process-details').open, true, 'manual expand on earlier block persists');
  assert.equal(messagesEl.children[4].querySelector('.process-details').open, true, 'manual expand on appended block persists');
  assert.match(messagesEl.children[4].querySelector('.process-summary-text').textContent, /正在执行第 2 步 · Verify edge cases/);

  // Header #final-only-btn toggles 精简过程 mode on #messages and syncs #final-only checkbox
  getEl('final-only-btn').dispatch('click');
  assert.equal(scope.finalOnly, true);
  assert.equal(getEl('final-only').checked, true);
  assert.equal(getEl('final-only-btn').getAttribute('aria-pressed'), 'true');
  assert.equal(getEl('final-only-btn').classList.contains('active'), true);
  assert.equal(messagesEl.classList.contains('final-only-mode'), true);
  assert.equal(storage.get('codex-session-board-final-only:sess-proc'), 'true');

  // CSS hides completed process blocks under .final-only-mode while keeping live tail visible
  assert.match(html, /\.final-only-mode \.message\.process:not\(\[data-live="1"\]\)\{display:none\}/);

  // When session finishes, tail process block drops data-live and switches to completed wording
  task.status = 'completed';
  scope.renderConversation();
  assert.equal(messagesEl.children[4].dataset.live, undefined);
  assert.match(messagesEl.children[4].querySelector('.process-summary-text').textContent, /已执行 2 步工具调用 · Verify edge cases/);
  assert.equal(messagesEl.classList.contains('final-only-mode'), true, 'renderConversation preserves .final-only-mode');

  // Clicking #final-only-btn again turns it back off
  getEl('final-only-btn').dispatch('click');
  assert.equal(scope.finalOnly, false);
  assert.equal(messagesEl.classList.contains('final-only-mode'), false);
});

test('3. Detail ⋯ overflow menu exposes terminal command, open-app, session ID copy, archive toggle, and clean titles', async () => {
  const elements = new Map();
  const docListeners = new Map();
  const copied = [];
  const archivedCalls = [];
  const getEl = id => {
    if (!elements.has(id)) {
      const el = makeEl('div', id);
      if (['detail-more-menu', 'lightbox', 'file-preview-modal', 'new-task-modal', 'settings-panel'].includes(id)) {
        el.hidden = true;
      }
      elements.set(id, el);
    }
    return elements.get(id);
  };
  // Nest menu & button inside #detail-more-wrap so outside pointerdown detection matches real DOM
  const wrap = getEl('detail-more-wrap');
  wrap.append(getEl('detail-more-btn'), getEl('detail-more-menu'));
  getEl('detail-more-menu').append(
    getEl('copy-screen'), getEl('open-app'), getEl('copy-session-id'), getEl('detail-archive-btn')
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
      createTextNode: text => ({tagName: '#TEXT', textContent: String(text), parentNode: null}),
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    hostIcon: () => makeEl('span'),
    usageText: () => '1.2M tok · 45秒',
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    copyText: async text => { copied.push(text); return true; },
    setArchived: async (id, archived) => { archivedCalls.push([id, archived]); task.board_archived = archived; scope.showTask(); },
    setTimeout: (fn) => { fn(); return 1; },
    clearTimeout() {},
  };

  vm.createContext(scope);
  vm.runInContext([
    section('  const CLAUDE_MODELS=', "  $('model-select').addEventListener("),
    section('  function providerName(', '  const listModeKey='),
    section('  function showTask(', '  function applyCachedConversation('),
    section('  let approvalAttempt=null;', '  async function decide('),
    section('  let detailMoreOpen=false;', '  let filePreviewOpen=false,'),
  ].join('\n'), scope);

  // Wire copy-session-id & detail-archive-btn click handlers
  vm.runInContext(
    section("  $('copy-screen').addEventListener(", '  async function resolveConfirmation('),
    scope
  );

  // Clean title strips redundant "SessionBoard-" prefix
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

  // Clicking ⋯ opens menu; clicking outside closes it
  assert.equal(getEl('detail-more-menu').hidden, true);
  getEl('detail-more-btn').dispatch('click');
  assert.equal(getEl('detail-more-menu').hidden, false);
  assert.equal(getEl('detail-more-btn').getAttribute('aria-expanded'), 'true');

  // Copy session ID action copies native_session_id
  getEl('copy-session-id').dispatch('click');
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(copied, ['native-abc-1234']);

  // Archive action calls setArchived and updates button text to 取消归档 & closes menu
  if (getEl('detail-more-menu').hidden) getEl('detail-more-btn').dispatch('click');
  getEl('detail-archive-btn').dispatch('click');
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(archivedCalls, [[task.session_id, true]]);
  assert.equal(getEl('detail-archive-btn').textContent, '取消归档');
  assert.equal(getEl('detail-more-menu').hidden, true);

  // Outside pointerdown closes open menu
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
    boardPath: p => p,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    localStorage: {getItem: () => null, setItem() {}},
    document: {
      createElement: makeEl,
      createTextNode: text => ({tagName: '#TEXT', textContent: String(text), parentNode: null}),
      querySelectorAll: () => [],
    },
    $: () => makeEl('div'),
    list: makeEl('nav'),
    hostIcon: () => makeEl('span'),
    matchMedia: () => ({matches: true}),
    requestAnimationFrame: fn => { fn(); return 1; },
    cancelAnimationFrame() {},
    navigateToTask: id => navigated.push(id),
    markRead: id => markedRead.push(id),
    fetch: async (url, opts) => {
      archiveRequests.push([url, JSON.parse(opts.body)]);
      return {ok: true, status: 200, text: async () => '{"ok":true}'};
    },
    setTimeout() { return 1; },
    clearTimeout() {},
  };
  vm.createContext(scope);
  vm.runInContext(section('  // Running:', '  function showTask('), scope);

  const wrap1 = scope.listRow(tasks[0]);
  const row1 = wrap1.querySelector('a.task');
  const tray1 = wrap1.querySelector('.task-swipe-tray');
  assert.equal(wrap1.dataset.trayCount, '2', 'unread row swipe tray has 已读 + 归档');
  assert.equal(tray1.querySelector('.swipe-read').textContent, '已读');
  assert.equal(tray1.querySelector('.swipe-archive').textContent, '归档');

  // Vertical scroll gesture (|dy| > |dx|): MUST NOT open swipe tray
  row1.dispatch('touchstart', {touches: [{clientX: 240, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 230, clientY: 230}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 225, clientY: 220}]});
  assert.equal(wrap1.classList.contains('swiped'), false, 'vertical scroll must ignore swipe');

  // Diagonal scroll with large |dy| (dx = -45, dy = -60): MUST NOT open swipe tray
  row1.dispatch('touchstart', {touches: [{clientX: 260, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 215, clientY: 240}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 215, clientY: 240}]});
  assert.equal(wrap1.classList.contains('swiped'), false, 'diagonal vertical gesture must not open swipe tray');

  // Short horizontal drag (dx = -24, dy = 4): below -40 threshold -> stays closed
  row1.dispatch('touchstart', {touches: [{clientX: 260, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 236, clientY: 304}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 236, clientY: 304}]});
  assert.equal(wrap1.classList.contains('swiped'), false);

  // Clean horizontal left-swipe (dx = -65, dy = 6): reveals swipe tray!
  row1.dispatch('touchstart', {touches: [{clientX: 280, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 215, clientY: 306}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 215, clientY: 306}]});
  assert.equal(wrap1.classList.contains('swiped'), true, 'horizontal left-swipe (dx<-40, |dy|<20) must reveal tray');
  assert.equal(tray1.getAttribute('aria-hidden'), 'false');

  // Trailing synthetic click right after swipe does NOT navigate into task
  row1.dispatch('click');
  assert.equal(navigated.length, 0);

  // Swiping row 2 automatically closes row 1
  const wrap2 = scope.listRow(tasks[1]);
  const row2 = wrap2.querySelector('a.task');
  assert.equal(wrap2.dataset.trayCount, '1', 'read row swipe tray has 归档 only');
  row2.dispatch('touchstart', {touches: [{clientX: 280, clientY: 360}]});
  row2.dispatch('touchmove', {touches: [{clientX: 210, clientY: 365}]});
  row2.dispatch('touchend', {changedTouches: [{clientX: 210, clientY: 365}]});
  assert.equal(wrap2.classList.contains('swiped'), true);
  assert.equal(wrap1.classList.contains('swiped'), false, 'opening another swipe row closes the previous one');

  // Tapping swipe tray actions fires markRead / setArchived POST and closes tray
  tray1.querySelector('.swipe-read').dispatch('click');
  assert.deepEqual(markedRead, ['s1']);
  wrap2.querySelector('.swipe-archive').dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.deepEqual(archiveRequests, [['/api/sessions/s2/archive', {archived: true}]]);
  assert.equal(tasks[1].board_archived, true);
  assert.equal(wrap2.classList.contains('swiped'), false);

  // CSS hides always-visible desktop row buttons on mobile
  assert.match(html, /\.row-actions,\.mark-read,\.row-archive\{display:none!important\}/);
});

test('5. Mobile typing (keyboard-open) UX: compact 38px prompt, slim header/pill CSS, first-tap send, blank-tap/drag blur, and scroll-follow', () => {
  // 5A. resizePrompt() defaults to compact 38px (not 72px) and grows smoothly on multi-line input
  const resizeCode = section('  let promptMeasureSignature=', '  // Keyboard geometry');
  const input = {value: '', clientWidth: 280, scrollTop: 0, scrollHeight: 38, clientHeight: 38, style: {height: ''}};
  const css = {minHeight: '', maxHeight: '112px', font: '16px sans-serif', lineHeight: '23px', borderTopWidth: '0', borderBottomWidth: '0'};
  const resizeEnv = {$: () => input, getComputedStyle: () => css};
  vm.createContext(resizeEnv);
  vm.runInContext(resizeCode, resizeEnv);
  resizeEnv.resizePrompt();
  assert.equal(input.style.height, '38px', 'empty 1-line prompt starts at compact 38px instead of 72px');

  input.value = '第一行\n第二行\n第三行';
  input.scrollHeight = 84;
  resizeEnv.resizePrompt();
  assert.equal(input.style.height, '84px', 'multi-line prompt grows smoothly');

  input.value = 'a\nb\nc\nd\ne\nf';
  input.scrollHeight = 160;
  resizeEnv.resizePrompt();
  assert.equal(input.style.height, '112px', 'prompt clamps cleanly at mobile max-height 112px');

  // 5B. CSS checks for ultra-slim .keyboard-open header (38px), hidden secondary chrome, single-row inline pill composer, tight 4px 8px 4px padding, single-line empty placeholder, non-wrapping chips/effort-track, and unclipped host filter pills
  assert.match(html, /\.compose-box textarea:placeholder-shown\{white-space:nowrap;overflow:hidden;text-overflow:ellipsis\}/);
  assert.match(html, /#model-chips \.chip\{[^}]*align-items:center/);
  assert.match(html, /\.chip \.chip-main\{[^}]*white-space:nowrap\}/);
  assert.match(html, /\.chip \.chip-sub\{[^}]*white-space:nowrap;flex:none\}/);
  assert.match(html, /\.effort-track \.chip\{[^}]*flex:1 0 auto;white-space:nowrap/);
  assert.match(html, /\.shell\{[^}]*grid-template-columns:384px minmax\(0,1fr\)/);
  assert.match(html, /\.host-filters\{[^}]*gap:4px/);
  assert.match(html, /\.host-filter\{[^}]*gap:3\.5px;height:26px;padding:0 7px;[^}]*font-size:11px/);
  assert.match(html, /\.keyboard-open \.detail-head\{height:38px;min-height:38px;padding:4px 10px/);
  assert.match(html, /\.keyboard-open \.detail-meta,\.keyboard-open \.detail-actions\{display:none!important\}/);
  assert.match(html, /\.keyboard-open \.composer-area\{[^}]*padding:4px 8px 4px/);
  assert.match(html, /\.keyboard-open \.compose-bar,\.keyboard-open \.compose-bar-left\{display:contents\}/);
  assert.match(html, /\.keyboard-open \.settings-toggle\{display:none!important\}/);

  // 5C. syncMobileViewport() triggers conversationScroller.keepBottomIfNear() ONLY when entering .keyboard-open and auto-closes open #settings-panel
  let focused = false;
  let keepBottomCalls = 0;
  let closeSettingsCalls = 0;
  const values = new Map();
  const root = {
    clientHeight: 800,
    style: {
      getPropertyValue: k => values.get(k) || '',
      setProperty: (k, v) => values.set(k, v),
      removeProperty: k => values.delete(k),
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
  vm.runInContext(section('  function mobileViewportGeometry(', '  function schedulePromptResize('), vpScope);

  // Idle -> no keepBottom, no closeSettings
  vpScope.syncMobileViewport();
  assert.equal(keepBottomCalls, 0);
  assert.equal(closeSettingsCalls, 0);

  // Transition into keyboard-open -> keepBottomIfNear called ONCE and closeSettings auto-dismisses settings sheet
  focused = true;
  viewport.height = 390;
  vpScope.syncMobileViewport();
  assert.equal(shell.classList.contains('keyboard-open'), true);
  assert.equal(keepBottomCalls, 1, 'transitioning into keyboard-open keeps latest message visible');
  assert.equal(closeSettingsCalls, 1, 'opening mobile keyboard auto-dismisses settings panel');

  // Focusing #prompt also auto-dismisses open #settings-panel directly
  const promptEl = makeEl('textarea', 'prompt');
  const focusScope = {
    $: id => (id === 'prompt' ? promptEl : makeEl('div', id)),
    closeSettings() { closeSettingsCalls++; },
  };
  vm.createContext(focusScope);
  const promptFocusLine = html.slice(
    html.indexOf("$('prompt').addEventListener('focus'"),
    html.indexOf('\n', html.indexOf("$('prompt').addEventListener('focus'"))
  );
  vm.runInContext(promptFocusLine, focusScope);
  const beforeFocusClose = closeSettingsCalls;
  promptEl.dispatch('focus');
  assert.equal(closeSettingsCalls, beforeFocusClose + 1, 'focusing #prompt auto-closes settings panel');

  // Repeated resize while already keyboard-open -> does NOT loop keepBottomIfNear
  viewport.height = 388;
  vpScope.syncMobileViewport();
  assert.equal(keepBottomCalls, 1, 'steady-state keyboard-open must not repeatedly trigger scroll');

  // Dismiss and reopen -> triggers once again
  focused = false;
  viewport.height = 800;
  vpScope.syncMobileViewport();
  assert.equal(shell.classList.contains('keyboard-open'), false);
  focused = true;
  viewport.height = 390;
  vpScope.syncMobileViewport();
  assert.equal(keepBottomCalls, 2);

  // 5D. Natural keyboard dismissal: blank tap or vertical drag >22px blurs active input; interactive targets / selection do NOT blur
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
  const dismissScope = {
    Number, Math,
    textEntryFocused: () => inputFocused,
    window: {getSelection: () => ({toString: () => selectedText})},
    document: {activeElement: {blur() { blurs++; inputFocused = false; }}},
    $: id => (id === 'send' ? sendBtn : makeEl('div', id)),
  };
  vm.createContext(dismissScope);
  vm.runInContext(
    section('  function setupConversationKeyboardDismiss(', '  setupConversationKeyboardDismiss(conversation);'),
    dismissScope
  );
  dismissScope.setupConversationKeyboardDismiss(conv);

  // Interactive taps must NOT blur
  for (const interactive of [linkEl, btnEl, summaryEl, codeRef, nextStepChild]) {
    inputFocused = true;
    conv.dispatch('click', {target: interactive});
    assert.equal(blurs, 0, `tapping interactive ${interactive.tagName} must not dismiss keyboard`);
  }

  // Non-empty text selection must NOT blur
  selectedText = '选中的文字';
  conv.dispatch('click', {target: blankArea});
  assert.equal(blurs, 0, 'active text selection must not dismiss keyboard');
  selectedText = '';

  // Blank space tap DOES blur
  conv.dispatch('click', {target: blankArea});
  assert.equal(blurs, 1, 'tapping blank conversation area blurs active input');

  // Small touch drag (<=22px) does NOT blur; vertical drag >22px DOES blur
  inputFocused = true;
  conv.dispatch('touchstart', {touches: [{clientY: 300}]});
  conv.dispatch('touchmove', {touches: [{clientY: 285}]});
  assert.equal(blurs, 1, '15px jitter must not dismiss keyboard');
  conv.dispatch('touchmove', {touches: [{clientY: 270}]});
  assert.equal(blurs, 2, '30px upward drag (>22px) blurs active input');
  conv.dispatch('touchend', {});

  // 5E. #send mousedown prevents focus-loss double-tap when enabled, and leaves disabled state alone
  const sendMousedownLine = html.slice(
    html.indexOf("$('send').addEventListener('mousedown'"),
    html.indexOf('\n', html.indexOf("$('send').addEventListener('mousedown'"))
  );
  vm.runInContext(sendMousedownLine, dismissScope);

  sendBtn.disabled = false;
  const evEnabled = sendBtn.dispatch('mousedown');
  assert.equal(evEnabled.defaultPrevented, true, 'enabled #send mousedown prevents blur so first tap submits directly');

  sendBtn.disabled = true;
  const evDisabled = sendBtn.dispatch('mousedown');
  assert.equal(evDisabled.defaultPrevented, false, 'disabled #send mousedown does not preventDefault');
});
