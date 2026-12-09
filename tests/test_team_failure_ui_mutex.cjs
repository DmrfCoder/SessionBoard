'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const root = path.resolve(__dirname, '..');

function makeEl(tag = 'div', id = '') {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    nodeType: 1,
    tagName: String(tag).toUpperCase(),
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
    scrollLeft: 0,
    scrollTop: 0,
    listeners,
    get childNodes() { return this.children; },
    get firstChild() { return this.children[0] || null; },
    get nextSibling() {
      const siblings = this.parentNode?.children;
      return siblings ? (siblings[siblings.indexOf(this) + 1] || null) : null;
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
    setAttribute(k, v) {
      attrs.set(k, String(v));
      if (k === 'id') this.id = String(v);
      if (k === 'class') this.className = String(v);
    },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    append(...nodes) {
      for (const n of nodes) this.insertBefore(n, null);
    },
    prepend(...nodes) {
      for (const n of [...nodes].reverse()) this.insertBefore(n, this.firstChild);
    },
    insertBefore(node, ref) {
      if (!node) return node;
      if (typeof node === 'string') node = {nodeType: 3, tagName: '#TEXT', textContent: node, parentNode: null, remove() {}};
      if (node.parentNode) node.remove();
      node.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, node);
      else this.children.push(node);
      return node;
    },
    remove() {
      const siblings = this.parentNode?.children;
      if (siblings) {
        const idx = siblings.indexOf(this);
        if (idx >= 0) siblings.splice(idx, 1);
      }
      this.parentNode = null;
    },
    replaceChildren(...nodes) {
      for (const old of [...this.children]) old?.remove?.();
      this.children = [];
      this.append(...nodes);
    },
    contains(target) {
      return target === this || this.children.some((c) => c && typeof c.contains === 'function' && c.contains(target));
    },
    addEventListener(ev, fn) { (listeners.get(ev) || (listeners.set(ev, []), listeners.get(ev))).push(fn); },
    querySelectorAll(selector) {
      const out = [];
      const parts = String(selector).split(',').map((s) => s.trim()).filter(Boolean);
      const walk = (node) => {
        for (const ch of node.children || []) {
          if (ch.nodeType === 1) {
            const matched = parts.some((part) => {
              const cls = /^(\w*)\.([\w-]+)$/.exec(part);
              if (cls) return (!cls[1] || ch.tagName === cls[1].toUpperCase()) && ch.classList.contains(cls[2]);
              const idm = /^#([\w-]+)$/.exec(part);
              if (idm) return ch.id === idm[1];
              return ch.tagName === part.toUpperCase();
            });
            if (matched) out.push(ch);
            walk(ch);
          }
        }
      };
      walk(this);
      return out;
    },
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
  };
  return el;
}

function createHarness() {
  const els = new Map();
  const getEl = (id) => {
    if (!els.has(id)) els.set(id, makeEl('div', id));
    return els.get(id);
  };
  const convWrap = getEl('conversation');
  const convHost = makeEl('div', 'conv-host');
  convHost.append(convWrap);

  const messagesEl = makeEl('div', 'messages');
  els.set('messages', messagesEl);
  els.set('send', makeEl('button', 'send'));
  els.set('prompt', makeEl('textarea', 'prompt'));
  els.set('photo-picker', makeEl('input', 'photo-picker'));
  els.set('open-app', makeEl('a', 'open-app'));
  els.set('copy-screen', makeEl('button', 'copy-screen'));
  els.set('settings-panel', makeEl('div', 'settings-panel'));
  els.set('settings-toggle', makeEl('button', 'settings-toggle'));
  els.set('model-select', makeEl('select', 'model-select'));
  els.set('effort-select', makeEl('select', 'effort-select'));
  els.set('relay-state', makeEl('span', 'relay-state'));
  els.set('followup-state', makeEl('div', 'followup-state'));
  els.set('detail-id', makeEl('span', 'detail-id'));
  els.set('confirmation-review', makeEl('div', 'confirmation-review'));
  els.set('confirmation-review-text', makeEl('span', 'confirmation-review-text'));
  els.set('approval', makeEl('div', 'approval'));
  els.set('approval-detail', makeEl('div', 'approval-detail'));
  els.set('approve', makeEl('button', 'approve'));
  els.set('decline', makeEl('button', 'decline'));
  els.set('approval-error', makeEl('div', 'approval-error'));
  els.set('quote-preview', makeEl('div', 'quote-preview'));
  els.set('quote-preview-text', makeEl('span', 'quote-preview-text'));
  els.set('retry-turn', makeEl('button', 'retry-turn'));
  els.set('reopen-question', makeEl('button', 'reopen-question'));
  els.set('queued-panel', makeEl('div', 'queued-panel'));
  els.set('queued-list', makeEl('div', 'queued-list'));
  els.set('queued-count', makeEl('span', 'queued-count'));

  const sandbox = {
    console,
    Date,
    Math,
    JSON,
    Map,
    Set,
    Array,
    Number,
    String,
    Boolean,
    RegExp,
    Error,
    Promise,
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval: () => {},
    encodeURIComponent,
    document: {
      createElement: (tag) => makeEl(tag),
      createTextNode: (t) => ({nodeType: 3, tagName: '#TEXT', textContent: String(t), remove() {}}),
      body: makeEl('body'),
      querySelector: () => null,
      querySelectorAll: () => [],
      activeElement: null,
    },
    $: getEl,
    messages: messagesEl,
    tasks: [],
    selected: 'team-1',
    draft: null,
    busy: false,
    finalOnly: false,
    followup: null,
    serverMessages: [],
    queuedMessages: [],
    pendingPhotos: [],
    questionGroups: [],
    quote: null,
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    interruptBusy: false,
    interruptNotice: '',
    busySlow: false,
    messageNodes: new Map(),
    optimisticBySession: new Map(),
    optimisticItems: () => [],
    currentQueuedItems: () => [],
    conversationScroller: {beforeRender() {}, afterRender() {}, latest() {}},
    hostIcon: () => makeEl('span'),
    boardPath: (p) => p,
    providerName: (h) => ({codex: 'Codex', antigravity: 'Antigravity', claude: 'Claude'}[h] || h || ''),
    selectedProvider: () => 'codex',
    localBoard: () => true,
    antigravityUsesCli: () => true,
    hookQueuedProvider: () => false,
    renderSettings: () => {},
    renderAntigravityTransportControl: () => {},
    syncRetryTurnButton: () => {},
    syncQuestionReopenButton: () => {},
    renderTeamGateRulingBar: () => {},
    renderTeamGateRulingState: () => {},
    renderTeamMentionBar: () => {},
    reconcileTeamGateFromMessages: () => false,
    readJson: async (res) => res._json,
    fetch: async () => ({ok: true, _json: {ok: true}}),
    refresh: async () => {},
    showTask: () => {},
    renderList: () => {},
    activeSubagentsOf: () => [],
    runningStaleSeconds: () => 0,
    liveTurnMetricsInfo: () => ({text: '已用时 20秒', title: '已用时 20秒'}),
    liveThinkingCardNode: (metricsText) => {
      const card = makeEl('div');
      card.className = 'message assistant live-thinking-card';
      card.textContent = `正在处理当前消息 | ${metricsText}`;
      return card;
    },
    updateLiveThinkingCard: (node, metricsText) => {
      node.textContent = `正在处理当前消息 | ${metricsText}`;
    },
    messageNode: (item, key) => {
      const node = makeEl('div');
      node.className = 'message ' + (item.role || 'assistant');
      node.dataset.key = key;
      node.textContent = item.text || '';
      return node;
    },
    empty: (txt) => {
      const node = makeEl('div');
      node.className = 'empty';
      node.textContent = txt;
      return node;
    },
    refreshQueued: () => {},
    refreshFollowup: async () => {},
    readFoldExpanded: () => false,
    writeFoldExpanded: () => {},
    currentApprovalAttempt: () => null,
    confirmationBySession: new Map(),
    renderQueuedPanel: () => false,
    syncSettingChips: () => {},
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);

  const gateEditorSrc = fs.readFileSync(path.join(root, 'web/src/settings/final-gate.js'), 'utf8');
  vm.runInContext(gateEditorSrc.replace(/^export /gm, ''), sandbox);
  const researchEditorSrc = fs.readFileSync(path.join(root, 'web/src/settings/research-route.js'), 'utf8');
  vm.runInContext(researchEditorSrc.replace(/^export /gm, ''), sandbox);
  sandbox.Tatai = {
    teamGate: {defaults: sandbox.defaultFinalGate, renderEditor: sandbox.renderFinalGateEditor},
    teamResearchRoute: {defaults: sandbox.defaultResearchRoute, renderEditor: sandbox.renderResearchRouteEditor},
  };

  vm.runInContext(legacy('teams.js', 'composer.js', 'conversation.js'), sandbox);
  return {sandbox, getEl, messagesEl};
}

function makeTeamTask(overrides = {}) {
  return {
    session_id: 'team-1',
    provider: 'codex',
    status: 'running',
    prompt_at: 990,
    team: {
      enabled: true,
      name: '研发编队',
      mode: 'pipeline',
      status: 'running',
      active_role_id: 'qa',
      active_role_name: '验收官',
      active_role_host: 'codex',
      stage_index: 1,
      total_stages: 2,
      roles: [
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'codex'},
        {id: 'qa', mention: 'qa', name: '验收官', host: 'codex'},
      ],
      ...(overrides.team || {}),
    },
    ...overrides,
    team: {
      enabled: true,
      name: '研发编队',
      mode: 'pipeline',
      status: 'running',
      active_role_id: 'qa',
      active_role_name: '验收官',
      active_role_host: 'codex',
      stage_index: 1,
      total_stages: 2,
      roles: [
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'codex'},
        {id: 'qa', mention: 'qa', name: '验收官', host: 'codex'},
      ],
      ...(overrides.team || {}),
    },
  };
}

test('Case 1: non-stale failed team followup suppresses running indicators, enables retry, and flips flow & send button', () => {
  const {sandbox, getEl, messagesEl} = createHarness();
  const errMsg = '角色「验收官」执行结束但未返回任何有效内容，协同流程已终止';
  const task = makeTeamTask({status: 'running', prompt_at: 990});
  sandbox.tasks = [task];
  sandbox.selected = task.session_id;
  sandbox.followup = {status: 'failed', stopped: false, error: errMsg, updated_at: 1000};
  sandbox.serverMessages = [
    {role: 'user', text: '请开始', timestamp: 990},
    {role: 'assistant', text: '交接给验收官', team_meta: {kind: 'handoff'}},
    {role: 'assistant', text: errMsg, team_meta: {kind: 'error'}},
  ];

  assert.equal(sandbox.teamFollowupTerminalState(task, sandbox.followup), 'failed');
  assert.equal(sandbox.conversationIsRunning(task, sandbox.followup.status), false);

  const retryInfo = sandbox.retryableTurnError(task);
  assert.ok(retryInfo, 'retryableTurnError should return team_failed descriptor');
  assert.equal(retryInfo.source, 'team_failed');
  assert.equal(retryInfo.mode, 'retry_team');
  assert.match(retryInfo.error, /未返回任何有效内容/);

  const model = sandbox.buildTeamFlowModel(task, sandbox.serverMessages);
  assert.equal(model.tone, 'failed');
  assert.match(model.headline, /协同异常/);
  assert.match(model.headline, /未返回任何有效内容/);
  assert.equal(model.activeRoles.length, 0);

  sandbox.renderConversation();
  assert.equal(messagesEl.querySelector('.live-thinking-card'), null, 'live thinking card must not render');
  const orchGroup = messagesEl.querySelector('.team-orchestration-group');
  assert.ok(orchGroup, 'team orchestration group should render');
  assert.equal(orchGroup.classList.contains('is-live'), false, 'orchestration fold must not pulse as live');
  const flowBar = getEl('team-flow-bar');
  assert.equal(flowBar.dataset.tone, 'failed');
  assert.equal(getEl('send').dataset.mode, 'send');
  assert.equal(getEl('send').textContent, '发送');
  assert.equal(getEl('send').classList.contains('stop-mode'), false);
  assert.equal(getEl('followup-state').classList.contains('error'), true);
});

test('Case 2: stale failed followup does not suppress running indicators for a new turn', () => {
  const {sandbox, getEl, messagesEl} = createHarness();
  const task = makeTeamTask({status: 'running', prompt_at: 1010});
  sandbox.tasks = [task];
  sandbox.selected = task.session_id;
  sandbox.followup = {status: 'failed', stopped: false, error: '旧失败', updated_at: 1000};
  sandbox.serverMessages = [{role: 'user', text: '新一轮', timestamp: 1010}];

  assert.equal(sandbox.isStaleFollowup(task, sandbox.followup), true);
  assert.equal(sandbox.teamFollowupTerminalState(task, sandbox.followup), null);
  assert.equal(sandbox.conversationIsRunning(task, null), true);

  const model = sandbox.buildTeamFlowModel(task, sandbox.serverMessages);
  assert.equal(model.tone, 'running');

  sandbox.renderConversation();
  assert.ok(messagesEl.querySelector('.live-thinking-card'), 'live thinking card should render when followup is stale');
  assert.equal(getEl('team-flow-bar').dataset.tone, 'running');
  assert.equal(getEl('send').dataset.mode, 'interrupt');
  assert.equal(getEl('send').classList.contains('stop-mode'), true);
});

test('Case 3: stopped team followup yields stopped tone, suppresses running, and returns null retry', () => {
  const {sandbox, getEl, messagesEl} = createHarness();
  const task = makeTeamTask({status: 'running', prompt_at: 990});
  sandbox.tasks = [task];
  sandbox.selected = task.session_id;
  sandbox.followup = {status: 'failed', stopped: true, updated_at: 1000};
  sandbox.serverMessages = [{role: 'user', text: '请开始', timestamp: 990}];

  assert.equal(sandbox.teamFollowupTerminalState(task, sandbox.followup), 'stopped');
  assert.equal(sandbox.conversationIsRunning(task, sandbox.followup.status), false);
  assert.equal(sandbox.retryableTurnError(task), null);

  const model = sandbox.buildTeamFlowModel(task, sandbox.serverMessages);
  assert.equal(model.tone, 'stopped');
  assert.equal(model.headline, '已停止本轮协同');

  sandbox.renderConversation();
  assert.equal(messagesEl.querySelector('.live-thinking-card'), null);
  assert.equal(getEl('team-flow-bar').dataset.tone, 'stopped');
  assert.equal(getEl('send').dataset.mode, 'send');
  assert.equal(getEl('send').classList.contains('stop-mode'), false);
  assert.equal(getEl('followup-state').classList.contains('error'), false);
  assert.match(getEl('followup-state').textContent, /已停止本轮多模型协同/);

  sandbox.followup = {status: 'canceled', updated_at: 1000};
  assert.equal(sandbox.teamFollowupTerminalState(task, sandbox.followup), 'stopped');
  assert.equal(sandbox.conversationIsRunning(task, sandbox.followup.status), false);
});

test('Case 4: worktree_deploy_running keeps conversationIsRunning true and suppresses retry', () => {
  const {sandbox, getEl, messagesEl} = createHarness();
  const task = makeTeamTask({
    status: 'completed',
    prompt_at: 990,
    worktree_deploy_running: true,
    team: {status: 'completed'},
  });
  sandbox.tasks = [task];
  sandbox.selected = task.session_id;
  sandbox.followup = {status: 'failed', stopped: false, error: '之前失败', updated_at: 1000};
  sandbox.serverMessages = [{role: 'user', text: '部署', timestamp: 990}];

  assert.equal(sandbox.conversationIsRunning(task, sandbox.followup.status), true);
  assert.equal(sandbox.retryableTurnError(task), null);

  sandbox.renderConversation();
  assert.ok(messagesEl.querySelector('.live-thinking-card'), 'worktree deploy live view must be preserved');
  assert.equal(getEl('send').dataset.mode, 'interrupt');
  assert.equal(getEl('send').classList.contains('stop-mode'), true);
});
