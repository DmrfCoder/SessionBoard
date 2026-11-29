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
    open: false,
    scrollTop: 0,
    listeners,
    get childNodes() { return this.children; },
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children.find((c) => c.nodeType === 1) || null; },
    get childElementCount() { return this.children.filter((c) => c.nodeType === 1).length; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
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
          if (n.parentNode) n.remove();
          n.parentNode = this;
          this.children.push(n);
        }
      }
    },
    prepend(...nodes) {
      for (const n of [...nodes].reverse()) {
        if (!n) continue;
        if (n.parentNode) n.remove();
        n.parentNode = this;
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
      const ev = {
        type,
        target: this,
        currentTarget: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...extra,
      };
      for (const fn of listeners.get(type) || []) fn(ev);
      return ev;
    },
    focus() {},
    select() {},
  };
  return el;
}

function makeFakeDate(initialNowMs) {
  let currentNowMs = initialNowMs;
  const RealDate = Date;
  class FakeDate extends RealDate {
    constructor(...args) {
      if (args.length === 0) super(currentNowMs);
      else super(...args);
    }
    static now() { return currentNowMs; }
    static parse(s) { return RealDate.parse(s); }
    static UTC(...args) { return RealDate.UTC(...args); }
  }
  return {
    DateClass: FakeDate,
    setNow(ms) { currentNowMs = ms; },
    advance(ms) { currentNowMs += ms; },
    now() { return currentNowMs; },
  };
}

function createUIHarness({nowMs = 1780000000 * 1000, tasks = [], selected = null, serverMessages = []} = {}) {
  const clock = makeFakeDate(nowMs);
  const elements = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) elements.set(id, makeEl('div', id));
    return elements.get(id);
  };
  const listEl = getEl('list');
  const messagesEl = getEl('messages');
  const intervals = [];
  const storage = new Map();

  const scope = {
    Date: clock.DateClass,
    Math, Number, String, Array, Map, Set, Object, JSON, Intl, RegExp, Promise, Error,
    tasks,
    selected,
    draft: null,
    followup: null,
    serverMessages,
    messageNodes: new Map(),
    optimisticBySession: new Map(),
    listSignature: '',
    finalOnly: false,
    finalOnlyKey: 'codex-session-board-final-only:',
    list: listEl,
    messages: messagesEl,
    $: getEl,
    boardPath: (p) => p,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    hostIcon: () => makeEl('span'),
    usageText: () => '',
    selectedProvider: () => {
      const t = scope.tasks.find((x) => x.session_id === scope.selected);
      return t?.provider || 'codex';
    },
    providerName: () => 'Codex',
    assistantLabel(label, _p, proc) { label.textContent = proc ? '过程记录' : 'Codex'; },
    renderMarkdown(el, src) { el.textContent = src; },
    renderComposer() {},
    empty: (text) => Object.assign(makeEl('div'), {className: 'detail-empty', textContent: text}),
    conversationScroller: {beforeRender() {}, afterRender() {}},
    navigateToTask() {},
    matchMedia: () => ({matches: false}),
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
    },
    document: {
      createElement: makeEl,
      createTextNode: (text) => ({nodeType: 3, tagName: '#TEXT', textContent: String(text), parentNode: null}),
      getElementById: (id) => elements.get(id) || listEl.querySelector('#' + id) || null,
      querySelectorAll: () => [],
    },
    setTimeout() { return 1; },
    clearTimeout() {},
    setInterval(fn, ms) {
      const handle = {
        fn,
        ms,
        unreffed: false,
        cleared: false,
        unref() { this.unreffed = true; return this; },
      };
      intervals.push(handle);
      return handle;
    },
    clearInterval(handle) {
      if (handle && typeof handle === 'object') handle.cleared = true;
    },
  };

  vm.createContext(scope);
  vm.runInContext(legacy(
    'task-row.js',
    'task-list.js',
    'task-view.js',
    'messages.js',
    'outbox.js',
    'conversation.js',
    'live-updates.js',
  ), scope);

  return {scope, clock, getEl, listEl, messagesEl, intervals};
}

const EXPECTED_TOOLTIP = '已超过 3 分钟未产生新步骤，可能正在等待耗时后台命令或系统权限弹窗';

test('1. staleWaitDuration and runningStaleSeconds handle thresholds, timestamps, extraLastMs, and exclusions', () => {
  const nowSec = 1780000000;
  const {scope} = createUIHarness({nowMs: nowSec * 1000});

  assert.equal(vm.runInContext('STALE_RUNNING_SECONDS', scope), 180);

  // Duration formatting (full vs compact)
  assert.equal(scope.staleWaitDuration(180), '3分钟');
  assert.equal(scope.staleWaitDuration(180, true), '3分');
  assert.equal(scope.staleWaitDuration(12 * 60), '12分钟');
  assert.equal(scope.staleWaitDuration(12 * 60, true), '12分');
  assert.equal(scope.staleWaitDuration(59 * 60 + 50), '59分钟');
  assert.equal(scope.staleWaitDuration(3600), '1小时');
  assert.equal(scope.staleWaitDuration(3600, true), '1小时');
  assert.equal(scope.staleWaitDuration(79 * 60), '1小时19分');
  assert.equal(scope.staleWaitDuration(79 * 60, true), '1小时19分');
  assert.equal(scope.staleWaitDuration(120 * 60), '2小时');

  // Healthy running (< 180s) -> 0
  assert.equal(scope.runningStaleSeconds({status: 'running', last_activity_at: nowSec - 30}, nowSec * 1000), 0);
  assert.equal(scope.runningStaleSeconds({status: 'running', last_activity_at: nowSec - 179}, nowSec * 1000), 0);

  // Stalled running (>= 180s)
  assert.equal(scope.runningStaleSeconds({status: 'running', last_activity_at: nowSec - 180}, nowSec * 1000), 180);
  assert.equal(scope.runningStaleSeconds({status: 'running', last_activity_at: nowSec - 79 * 60}, nowSec * 1000), 79 * 60);

  // Uses max(last_activity_at, updated_at, turn_started_at)
  assert.equal(
    scope.runningStaleSeconds({
      status: 'running',
      last_activity_at: nowSec - 600,
      updated_at: nowSec - 600,
      turn_started_at: nowSec - 45,
    }, nowSec * 1000),
    0,
  );

  // extraLastMs resets timer immediately when newer than task timestamps
  assert.equal(
    scope.runningStaleSeconds(
      {status: 'running', last_activity_at: nowSec - 600},
      nowSec * 1000,
      (nowSec - 15) * 1000,
    ),
    0,
  );
  // Older extraLastMs does not artificially inflate elapsed time
  assert.equal(
    scope.runningStaleSeconds(
      {status: 'running', last_activity_at: nowSec - 30},
      nowSec * 1000,
      (nowSec - 900) * 1000,
    ),
    0,
  );

  // Exclusions: waiting on approval / question / input / status_pending / completed / missing or bogus epoch
  for (const excluded of [
    {status: 'completed', last_activity_at: nowSec - 3600},
    {status: 'running', needs_approval: true, last_activity_at: nowSec - 1800},
    {status: 'running', pending_approvals: 2, last_activity_at: nowSec - 1800},
    {status: 'running', awaiting: 'question', last_activity_at: nowSec - 1800},
    {status: 'running', needs_input: true, last_activity_at: nowSec - 1800},
    {status: 'running', status_pending: true, last_activity_at: nowSec - 1800},
    {status: 'running'},
    {status: 'running', updated_at: 1},
  ]) {
    assert.equal(
      scope.runningStaleSeconds(excluded, nowSec * 1000),
      0,
      `must not mark stalled: ${JSON.stringify(excluded)}`,
    );
  }
});

test('2. Healthy running session shows normal blue running state with no stalled classes or pill', () => {
  const nowSec = 1780000000;
  const task = {
    session_id: 'sess-healthy',
    provider: 'codex',
    project_name: 'SessionBoard',
    title: '健康运行中',
    status: 'running',
    last_activity_at: nowSec - 30,
  };
  const h = createUIHarness({
    nowMs: nowSec * 1000,
    tasks: [task],
    selected: task.session_id,
    serverMessages: [
      {role: 'user', text: '跑测试'},
      {role: 'assistant', phase: 'commentary', text: '正在执行测试', reply_source: 'cli', timestamp: new Date((nowSec - 30) * 1000).toISOString()},
    ],
  });

  h.scope.renderList();
  h.scope.showTask();
  h.scope.renderConversation();

  const row = h.listEl.querySelector('a.task');
  const spin = row.querySelector('.spin-dot');
  const tag = row.querySelector('.state-tag');
  assert.ok(spin);
  assert.equal(spin.classList.contains('stalled'), false);
  assert.equal(tag.classList.contains('stalled'), false);
  assert.equal(tag.textContent, '正在执行');
  assert.equal(tag.title, '');

  const detailStatus = h.getEl('detail-status');
  assert.equal(detailStatus.textContent, '正在执行');
  assert.equal(detailStatus.classList.contains('running'), true);
  assert.equal(detailStatus.classList.contains('stalled'), false);
  assert.equal(detailStatus.title, '');

  const liveProc = h.messagesEl.children[1];
  assert.equal(liveProc.dataset.live, '1');
  assert.equal(liveProc.dataset.stalled, undefined);
  const pillStalled = liveProc.querySelector('.process-pill-stalled');
  assert.ok(pillStalled);
  assert.equal(pillStalled.hidden, true);
});

test('3. Stalled running session renders coordinated amber indicators across sidebar, detail header, and live process pill', () => {
  const nowSec = 1780000000;
  const task = {
    session_id: 'sess-stalled',
    provider: 'antigravity',
    project_name: 'SessionBoard',
    title: '卡在系统权限弹窗',
    status: 'running',
    last_activity_at: nowSec - 79 * 60,
  };
  const h = createUIHarness({
    nowMs: nowSec * 1000,
    tasks: [task],
    selected: task.session_id,
    serverMessages: [
      {role: 'user', text: '第一轮'},
      {role: 'assistant', phase: 'commentary', text: '上一轮步骤', reply_source: 'app', timestamp: new Date((nowSec - 90 * 60) * 1000).toISOString()},
      {role: 'assistant', phase: 'final_answer', text: '第一轮结束', reply_source: 'app'},
      {role: 'user', text: '第二轮执行命令'},
      {role: 'assistant', phase: 'commentary', text: '运行后台构建命令', reply_source: 'cli', timestamp: new Date((nowSec - 79 * 60) * 1000).toISOString()},
    ],
  });

  h.scope.renderList();
  h.scope.showTask();
  h.scope.renderConversation();

  // Surface A: Sidebar row
  const row = h.listEl.querySelector('a.task');
  const spin = row.querySelector('.spin-dot');
  const tag = row.querySelector('.state-tag');
  assert.ok(spin.classList.contains('stalled'), 'sidebar spinner gets .stalled');
  assert.ok(tag.classList.contains('stalled'), 'sidebar state-tag gets .stalled');
  assert.equal(tag.textContent, '已等待 1小时19分');
  assert.equal(tag.title, EXPECTED_TOOLTIP);

  // Surface B: Detail header status
  const detailStatus = h.getEl('detail-status');
  assert.equal(detailStatus.className, 'status running stalled');
  assert.equal(detailStatus.textContent, '正在执行 · 已等待 1小时19分无新输出');
  assert.equal(detailStatus.title, EXPECTED_TOOLTIP);

  // Surface C: Earlier completed process group stays clean; live process pill shows stalled badge
  const oldProc = h.messagesEl.children[1];
  assert.equal(oldProc.dataset.live, undefined);
  assert.equal(oldProc.dataset.stalled, undefined);
  assert.equal(oldProc.querySelector('.process-pill-stalled').hidden, true);

  const liveProc = h.messagesEl.children[4];
  assert.equal(liveProc.dataset.live, '1');
  assert.equal(liveProc.dataset.stalled, '1');
  const pillStalled = liveProc.querySelector('.process-pill-stalled');
  assert.equal(pillStalled.hidden, false);
  assert.equal(pillStalled.textContent, '已等待 1小时19分无新输出');
  assert.equal(pillStalled.title, EXPECTED_TOOLTIP);

  // Sub-hour formatting check: 12 minutes -> sidebar compact "12分", detail & pill "12分钟"
  task.last_activity_at = nowSec - 12 * 60;
  h.scope.serverMessages[4].timestamp = new Date((nowSec - 12 * 60) * 1000).toISOString();
  h.scope.renderList();
  h.scope.showTask();
  h.scope.renderConversation();

  const updatedLiveProc = h.messagesEl.children[4];
  assert.equal(h.listEl.querySelector('.state-tag.stalled').textContent, '已等待 12分');
  assert.equal(detailStatus.textContent, '正在执行 · 已等待 12分钟无新输出');
  assert.equal(updatedLiveProc.querySelector('.process-pill-stalled').textContent, '已等待 12分钟无新输出');

  // Fresh streamed message resets timer immediately even before task.last_activity_at updates
  h.scope.serverMessages.push({
    role: 'assistant',
    phase: 'commentary',
    text: '终于有了新输出',
    reply_source: 'cli',
    timestamp: new Date((nowSec - 5) * 1000).toISOString(),
  });
  h.scope.renderList();
  h.scope.showTask();
  h.scope.renderConversation();

  const liveAfterStream = h.messagesEl.children[4];
  assert.equal(liveAfterStream, updatedLiveProc, 'appending to live process group updates cached node in place');
  assert.equal(h.listEl.querySelector('.state-tag').classList.contains('stalled'), false);
  assert.equal(h.listEl.querySelector('.state-tag').textContent, '正在执行');
  assert.equal(detailStatus.classList.contains('stalled'), false);
  assert.equal(detailStatus.textContent, '正在执行');
  assert.equal(detailStatus.title, '');
  assert.equal(liveAfterStream.dataset.stalled, undefined);
  assert.equal(liveAfterStream.querySelector('.process-pill-stalled').hidden, true);

  // Completion also guarantees no stalled state remains
  task.last_activity_at = nowSec - 20 * 60;
  h.scope.serverMessages.pop();
  task.status = 'completed';
  h.scope.renderList();
  h.scope.showTask();
  h.scope.renderConversation();

  const completedProc = h.messagesEl.children[4];
  assert.equal(h.listEl.querySelector('.state-tag').classList.contains('stalled'), false);
  assert.equal(detailStatus.classList.contains('stalled'), false);
  assert.equal(detailStatus.title, '');
  assert.equal(completedProc.dataset.live, undefined);
  assert.equal(completedProc.dataset.stalled, undefined);
  assert.equal(completedProc.querySelector('.process-pill-stalled').hidden, true);
});

test('4. Waiting sessions (question / approval / needs_input / status_pending) never show stalled even after 30 minutes', () => {
  const nowSec = 1780000000;
  const cases = [
    {label: 'awaiting question', patch: {awaiting: 'question'}, expectedSidebar: '待回答', expectedDetail: '待回答'},
    {label: 'needs_approval', patch: {needs_approval: true}, expectedSidebar: '待审批', expectedDetail: '待审批'},
    {label: 'pending_approvals', patch: {pending_approvals: 2}, expectedSidebar: null, expectedDetail: '待审批（2）'},
    {label: 'needs_input', patch: {needs_input: true}, expectedSidebar: '等待你处理', expectedDetail: '等待你处理'},
    {label: 'status_pending', patch: {status_pending: true}, expectedSidebar: '状态待核对', expectedDetail: '状态待核对'},
  ];

  for (const c of cases) {
    const task = {
      session_id: 'sess-wait-' + c.label,
      provider: 'claude',
      project_name: 'SessionBoard',
      title: c.label,
      status: 'running',
      last_activity_at: nowSec - 30 * 60,
      ...c.patch,
    };
    const h = createUIHarness({
      nowMs: nowSec * 1000,
      tasks: [task],
      selected: task.session_id,
      serverMessages: [
        {role: 'user', text: '继续'},
        {role: 'assistant', phase: 'commentary', text: '等待中', reply_source: 'cli'},
      ],
    });
    h.scope.renderList();
    h.scope.showTask();
    h.scope.renderConversation();

    const row = h.listEl.querySelector('a.task');
    const tag = row.querySelector('.state-tag');
    assert.equal(tag.classList.contains('stalled'), false, `${c.label}: sidebar tag must not be stalled`);
    assert.equal(row.querySelector('.spin-dot.stalled'), null, `${c.label}: sidebar must not have stalled spinner`);
    if (c.expectedSidebar !== null) {
      assert.equal(tag.textContent, c.expectedSidebar, `${c.label}: sidebar label`);
    }

    const detailStatus = h.getEl('detail-status');
    assert.equal(detailStatus.classList.contains('stalled'), false, `${c.label}: detail status must not be stalled`);
    assert.equal(detailStatus.textContent, c.expectedDetail, `${c.label}: detail label`);
    assert.equal(detailStatus.title, '', `${c.label}: detail tooltip must be clear`);

    const liveProc = h.messagesEl.children[1];
    assert.equal(liveProc.dataset.stalled, undefined, `${c.label}: process pill must not be stalled`);
    assert.equal(liveProc.querySelector('.process-pill-stalled').hidden, true, `${c.label}: stalled pill hidden`);
  }
});

test('5. 30s ticker updates sidebar, detail header, and cached live process pill on minute ticks with zero fetches, unreffed timer, and row-edit protection', () => {
  const nowSec = 1780000000;
  const task = {
    session_id: 'sess-tick',
    provider: 'codex',
    project_name: 'SessionBoard',
    title: '长耗时命令',
    status: 'running',
    last_activity_at: nowSec - 170, // 2m50s -> not stalled yet
  };
  let fetchCalls = 0;
  const h = createUIHarness({
    nowMs: nowSec * 1000,
    tasks: [task],
    selected: task.session_id,
    serverMessages: [
      {role: 'user', text: '启动长命令'},
      {role: 'assistant', phase: 'commentary', text: '等待输出', reply_source: 'cli'},
    ],
  });
  h.scope.fetch = async () => { fetchCalls++; return {ok: true, text: async () => '{}'}; };

  // Verify 30s interval registered & unreffed so Node tests never hang
  const ticker = h.intervals.find((iv) => iv.ms === 30000);
  assert.ok(ticker, '30_000 ms ticker must be registered');
  assert.equal(ticker.unreffed, true, 'module-level setInterval must call .unref?.()');

  h.scope.renderList();
  h.scope.showTask();
  h.scope.renderConversation();

  assert.equal(h.listEl.querySelector('.state-tag').textContent, '正在执行');
  assert.equal(h.getEl('detail-status').textContent, '正在执行');
  assert.equal(h.messagesEl.children[1].dataset.stalled, undefined);

  // Advance clock by 20s -> now 3m10s (190s >= 180s), fire 30s tick
  h.clock.advance(20 * 1000);
  ticker.fn();

  assert.equal(fetchCalls, 0, '30s ticker must not hit server');
  assert.equal(h.listEl.querySelector('.state-tag.stalled').textContent, '已等待 3分');
  assert.equal(h.getEl('detail-status').textContent, '正在执行 · 已等待 3分钟无新输出');
  assert.equal(h.messagesEl.children[1].dataset.stalled, '1');
  assert.equal(h.messagesEl.children[1].querySelector('.process-pill-stalled').textContent, '已等待 3分钟无新输出');

  // Advance clock by 60s -> now 4m10s, fire 30s tick -> minute increments cleanly on cached nodes
  h.clock.advance(60 * 1000);
  ticker.fn();

  assert.equal(h.listEl.querySelector('.state-tag.stalled').textContent, '已等待 4分');
  assert.equal(h.getEl('detail-status').textContent, '正在执行 · 已等待 4分钟无新输出');
  assert.equal(h.messagesEl.children[1].querySelector('.process-pill-stalled').textContent, '已等待 4分钟无新输出');

  // Inline row title editing draft must survive 30s minute ticks
  h.scope.startRowTitleEdit(task.session_id);
  const input = h.listEl.querySelector('.row-title-input');
  assert.ok(input, 'inline row title input mounted');
  input.value = '正在输入的自定义标题';
  input.dispatch('input');

  h.clock.advance(60 * 1000); // 5m10s
  ticker.fn();
  const stillInput = h.listEl.querySelector('.row-title-input');
  assert.ok(stillInput, 'minute tick must not unmount inline row title editor');
  assert.equal(stillInput.value, '正在输入的自定义标题');
  // Detail header & live process pill still advance to 5分钟!
  assert.equal(h.getEl('detail-status').textContent, '正在执行 · 已等待 5分钟无新输出');
  assert.equal(h.messagesEl.children[1].querySelector('.process-pill-stalled').textContent, '已等待 5分钟无新输出');

  // When no sessions are running, ticker is a no-op
  h.scope.cancelRowTitleEdit(true);
  task.status = 'completed';
  h.scope.renderList();
  h.scope.showTask();
  h.scope.renderConversation();
  let listCalls = 0, showCalls = 0, convCalls = 0;
  h.scope.renderList = () => { listCalls++; };
  h.scope.showTask = () => { showCalls++; };
  h.scope.renderConversation = () => { convCalls++; };
  ticker.fn();
  assert.equal(listCalls, 0);
  assert.equal(showCalls, 0);
  assert.equal(convCalls, 0);
});

test('6. Dashboard CSS styles amber stalled indicators across sidebar, detail header, and process pill', () => {
  const html = page();
  assert.match(html, /\.spin-dot\.stalled\{[^}]*#FDE68A[^}]*#D97706/);
  assert.match(html, /\.state-tag\.stalled\{[^}]*#B45309[^}]*#FFFBEB/);
  assert.match(html, /\.status\.running\.stalled\{[^}]*#B45309/);
  assert.match(html, /\.process-pill-stalled\{[^}]*#FEF3C7[^}]*#B45309/);
  assert.match(html, /\.message\.process\[data-stalled="1"\][^{]*\.process-summary\{[^}]*#FFFBEB[^}]*#FCD34D/);
});
