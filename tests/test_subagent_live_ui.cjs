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
  };
}

function createHarness({nowMs = 1780000000 * 1000, tasks = [], selected = null, serverMessages = [], sessionsPayload = null} = {}) {
  const clock = makeFakeDate(nowMs);
  const elements = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) elements.set(id, makeEl('div', id));
    return elements.get(id);
  };
  const listEl = getEl('list');
  const messagesEl = getEl('messages');
  const storage = new Map();
  let nextPayload = sessionsPayload;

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
    shownStamp: 'stamp-1',
    syncFailed: false,
    lastMessagesAt: nowMs,
    lastSelectedRunning: null,
    antigravityStatus: null,
    list: listEl,
    messages: messagesEl,
    $: getEl,
    boardPath: (p) => p,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    hostIcon: () => makeEl('span'),
    usageText: () => '',
    selectedProvider: () => {
      const t = scope.tasks.find((x) => x.session_id === scope.selected);
      return t?.provider || 'antigravity';
    },
    providerName: () => 'Antigravity',
    assistantLabel(label, _p, proc) { label.textContent = proc ? '过程记录' : 'Antigravity'; },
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
    fetchBoardJson: async () => nextPayload,
    refreshMessages: async () => {},
    refreshFollowup: async () => {},
    refreshQuestions: async () => {},
    showSync() {},
    prefetchConversations() {},
    setTimeout() { return 1; },
    clearTimeout() {},
    setInterval() { return {unref() {}}; },
    clearInterval() {},
  };

  scope.showSvgVisualFailure = () => {};
  vm.createContext(scope);
  vm.runInContext(legacy(
    'task-row.js',
    'task-list.js',
    'task-view.js',
    'messages.js',
    'outbox.js',
    'conversation.js',
    'refresh.js',
  ), scope);

  return {
    scope,
    clock,
    getEl,
    listEl,
    messagesEl,
    setPayload(p) { nextPayload = p; },
  };
}

test('1. Fresh subagent_activity_at prevents false stall and displays subagent status across sidebar, header, pill, and expanded process tail', () => {
  const nowSec = 1780000000;
  const parentOld = nowSec - 9 * 60; // 9 minutes ago
  const subFresh = nowSec - 5;       // 5 seconds ago
  const task = {
    session_id: '3a251904-cdab-436c-aaa1-95cb4a2b51bf',
    provider: 'antigravity',
    project_name: '热点网站',
    title: '热点网站运营专家',
    status: 'running',
    updated_at: parentOld,
    last_activity_at: parentOld,
    subagent_activity_at: subFresh,
    active_subagents: [
      {
        id: '36055185',
        name: 'daily-ops-20261124',
        summary: '调用 run_command：登录生产核查服务状态',
        updated_at: subFresh,
      },
    ],
  };

  const h = createHarness({
    nowMs: nowSec * 1000,
    tasks: [task],
    selected: task.session_id,
    serverMessages: [
      {role: 'user', text: '执行今日巡检'},
      {role: 'assistant', phase: 'commentary', text: '调用 `swarm_wait`', reply_source: 'app', timestamp: new Date(parentOld * 1000).toISOString()},
    ],
  });

  // runningStaleSeconds respects subagent_activity_at -> 0 (not stalled)
  assert.equal(h.scope.runningStaleSeconds(task, nowSec * 1000), 0);

  h.scope.renderList();
  h.scope.showTask();
  h.scope.renderConversation();

  // Sidebar: normal blue running, NO .stalled badge
  const row = h.listEl.querySelector('a.task');
  assert.equal(row.querySelector('.spin-dot').classList.contains('stalled'), false);
  const tag = row.querySelector('.state-tag');
  assert.equal(tag.classList.contains('stalled'), false);
  assert.equal(tag.textContent, '正在执行');

  // Detail header: shows active subagent name + tooltip
  const detailStatus = h.getEl('detail-status');
  assert.equal(detailStatus.className, 'status running');
  assert.equal(detailStatus.textContent, '正在执行 · 子代理 daily-ops-20261124');
  assert.equal(detailStatus.title, 'daily-ops-20261124：调用 run_command：登录生产核查服务状态');

  // Conversation live process block: collapsed pill shows subagent + summary
  const liveProc = h.messagesEl.children[1];
  assert.equal(liveProc.dataset.live, '1');
  assert.equal(liveProc.dataset.stalled, undefined);
  const pillText = liveProc.querySelector('.process-summary-text').textContent;
  assert.match(pillText, /正在执行第 1 步 · 子代理 daily-ops-20261124：调用 run_command：登录生产核查服务状态/);

  // Expanded .process-details has .subagent-live-list right after .process-list
  const details = liveProc.querySelector('.process-details');
  details.open = true;
  const procList = details.querySelector('.process-list');
  const subList = details.querySelector('.subagent-live-list');
  assert.ok(subList, '.subagent-live-list must be rendered inside .process-details');
  assert.equal(details.children.indexOf(subList), details.children.indexOf(procList) + 1,
    '.subagent-live-list must appear right after .process-list');
  const subRows = subList.querySelectorAll('.subagent-live-row');
  assert.equal(subRows.length, 1);
  assert.equal(subRows[0].querySelector('.subagent-live-name').textContent, '子代理 · daily-ops-20261124');
  assert.equal(subRows[0].querySelector('.subagent-live-summary').textContent, '调用 run_command：登录生产核查服务状态');
  assert.ok(subRows[0].querySelector('.spin-dot'));
  assert.match(subRows[0].querySelector('.subagent-live-time').textContent, /^\[(?:今天|昨天|\d{2}-\d{2}) \d{2}:\d{2}\]$/);

  // Multiple active subagents update header & pill count
  task.active_subagents.push({
    id: '99887766',
    name: 'r18-verifier',
    summary: '调用 read_file：report.md',
    updated_at: subFresh - 10,
  });
  h.scope.showTask();
  h.scope.renderConversation();
  assert.equal(detailStatus.textContent, '正在执行 · 子代理 daily-ops-20261124 等 2 个');
  assert.match(liveProc.querySelector('.process-summary-text').textContent, /（共 2 个）/);
  assert.equal(details.querySelectorAll('.subagent-live-row').length, 2);
});

test('2. Genuine stall: when BOTH parent and subagent_activity_at are >= 180s old, amber stalled warning activates accurately', () => {
  const nowSec = 1780000000;
  const parentOld = nowSec - 11 * 60;
  const subOld = nowSec - 6 * 60; // 6 minutes silent
  const task = {
    session_id: 'sess-real-stall',
    provider: 'antigravity',
    project_name: '热点网站',
    title: '卡住的子代理',
    status: 'running',
    updated_at: parentOld,
    last_activity_at: parentOld,
    subagent_activity_at: subOld,
    active_subagents: [
      {
        id: '36055185',
        name: 'daily-ops-20261124',
        summary: '调用 run_command：ssh prod',
        updated_at: subOld,
      },
    ],
  };

  const h = createHarness({
    nowMs: nowSec * 1000,
    tasks: [task],
    selected: task.session_id,
    serverMessages: [
      {role: 'user', text: '巡检'},
      {role: 'assistant', phase: 'commentary', text: '调用 `swarm_wait`', reply_source: 'app', timestamp: new Date(parentOld * 1000).toISOString()},
    ],
  });

  assert.equal(h.scope.runningStaleSeconds(task, nowSec * 1000), 6 * 60);

  h.scope.renderList();
  h.scope.showTask();
  h.scope.renderConversation();

  assert.equal(h.listEl.querySelector('.state-tag.stalled').textContent, '已等待 6分');
  const detailStatus = h.getEl('detail-status');
  assert.equal(detailStatus.className, 'status running stalled');
  assert.equal(detailStatus.textContent, '正在执行 · 已等待 6分钟无新输出');
  assert.match(detailStatus.title, /daily-ops-20261124/);
  assert.equal(h.messagesEl.children[1].dataset.stalled, '1');
});

test('3. Standalone .subagent-live-card renders when last message is final_answer and cleans up on completion', () => {
  const nowSec = 1780000000;
  const task = {
    session_id: 'sess-standalone',
    provider: 'claude',
    project_name: 'SessionBoard',
    title: 'Claude 子代理',
    status: 'running',
    updated_at: nowSec - 10,
    last_activity_at: nowSec - 10,
    subagent_activity_at: nowSec - 2,
    active_subagents: [
      {id: 'agent-11', name: 'Explore', summary: '调用 Grep：active_subagents', updated_at: nowSec - 2},
    ],
  };

  const h = createHarness({
    nowMs: nowSec * 1000,
    tasks: [task],
    selected: task.session_id,
    serverMessages: [
      {role: 'user', text: '排查代码'},
      {role: 'assistant', phase: 'final_answer', text: '我派了子代理去检索代码库。', reply_source: 'app'},
    ],
  });

  h.scope.renderConversation();
  const card = h.messagesEl.querySelector('.subagent-live-card');
  assert.ok(card, 'standalone .subagent-live-card must render when last group is not a live process block');
  assert.equal(card.dataset.live, '1', 'must have data-live="1" so final-only-mode keeps it visible');
  assert.equal(card.querySelector('.subagent-live-name').textContent, '子代理 · Explore');
  assert.equal(card.querySelector('.subagent-live-summary').textContent, '调用 Grep：active_subagents');

  // Clearing active_subagents removes standalone card
  task.active_subagents = [];
  task.status = 'completed';
  h.scope.renderConversation();
  assert.equal(h.messagesEl.querySelector('.subagent-live-card'), null);
});

test('4. refreshOnce() re-renders conversation when active_subagents changes even with unchanged content_stamp', async () => {
  const nowSec = 1780000000;
  const parentOld = nowSec - 540;
  const sid = 'sess-refresh-sub';
  const baseTask = {
    session_id: sid,
    provider: 'antigravity',
    project_name: '热点网站',
    title: '热点网站运营专家',
    status: 'running',
    content_stamp: 'stamp-same',
    updated_at: parentOld,
    last_activity_at: nowSec - 10,
    subagent_activity_at: nowSec - 10,
    active_subagents: [
      {id: '36055185', name: 'daily-ops-20261124', summary: '调用 run_command：步骤一', updated_at: nowSec - 10},
    ],
  };

  const h = createHarness({
    nowMs: nowSec * 1000,
    tasks: [baseTask],
    selected: sid,
    serverMessages: [
      {role: 'user', text: '巡检'},
      {role: 'assistant', phase: 'commentary', text: '调用 `swarm_wait`', reply_source: 'app', timestamp: new Date(parentOld * 1000).toISOString()},
    ],
  });
  h.scope.shownStamp = 'stamp-same';
  h.scope.renderConversation();

  // First refresh establishes lastSelectedRunning with step 1
  h.setPayload({sessions: [baseTask]});
  await h.scope.refreshOnce();
  assert.equal(
    h.messagesEl.querySelector('.subagent-live-summary').textContent,
    '调用 run_command：步骤一',
  );

  // Second refresh: content_stamp UNCHANGED, but active_subagents summary changed!
  const updatedTask = {
    ...baseTask,
    last_activity_at: nowSec - 2,
    subagent_activity_at: nowSec - 2,
    active_subagents: [
      {id: '36055185', name: 'daily-ops-20261124', summary: '调用 edit_file：official-feeds.mjs', updated_at: nowSec - 2},
    ],
  };
  h.setPayload({sessions: [updatedTask]});
  await h.scope.refreshOnce();
  assert.equal(
    h.messagesEl.querySelector('.subagent-live-summary').textContent,
    '调用 edit_file：official-feeds.mjs',
    'refreshOnce() must re-render conversation immediately when active_subagents changes',
  );
});

test('5. Built dashboard HTML includes CSS for .subagent-live-list and .subagent-live-row', () => {
  const html = page();
  assert.match(html, /\.subagent-live-list\{/);
  assert.match(html, /\.subagent-live-row\{/);
  assert.match(html, /\.subagent-live-name\{/);
  assert.match(html, /\.subagent-live-summary\{/);
});
