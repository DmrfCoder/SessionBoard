'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const {test} = require('node:test');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const root = path.resolve(__dirname, '..');
const teamsSrc = fs.readFileSync(path.join(root, 'web/src/legacy/teams.js'), 'utf8');
const composerSrc = fs.readFileSync(path.join(root, 'web/src/legacy/composer.js'), 'utf8');

function makeEl(tag = 'div') {
  const listeners = {};
  const el = {
    tagName: tag.toUpperCase(),
    className: '',
    textContent: '',
    hidden: false,
    open: false,
    disabled: false,
    value: '',
    title: '',
    scrollLeft: 0,
    dataset: {},
    children: [],
    style: {},
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, f) { if (f === undefined ? !this._set.has(c) : f) this._set.add(c); else this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
    append(...nodes) {
      this.children.push(...nodes);
      if (this.tagName === 'SELECT') {
        for (const n of nodes) {
          if (n && n.selected) this.value = n.value;
        }
      }
    },
    prepend(...nodes) { this.children.unshift(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    contains(target) {
      return target === this || (this.children || []).some((ch) => ch && typeof ch.contains === 'function' && ch.contains(target));
    },
    setAttribute(k, v) { this[k] = v; },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    dispatch(ev, options = {}) {
      let result;
      const event = {target: this, preventDefault() {}, ...options};
      for (const fn of listeners[ev] || []) result = fn(event);
      if (typeof this[`on${ev}`] === 'function') result = this[`on${ev}`](event);
      return result;
    },
    click() { return this.dispatch('click'); },
    remove() { this._removed = true; },
  };
  return el;
}

function findElement(node, predicate) {
  if (!node || typeof node !== 'object') return null;
  return predicate(node) ? node : (node.children || []).map((child) => findElement(child, predicate)).find(Boolean);
}

function findAllElements(node, predicate, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (predicate(node)) out.push(node);
  for (const child of node.children || []) findAllElements(child, predicate, out);
  return out;
}

function makeConversationEl(tag) {
  const el = makeEl(tag);
  Object.defineProperties(el, {
    firstChild: {get() { return this.children[0] || null; }},
    nextSibling: {get() {
      const siblings = this.parentNode?.children;
      return siblings?.[siblings.indexOf(this) + 1] || null;
    }},
  });
  const hasClass = el.classList.contains.bind(el.classList);
  el.classList.contains = (name) => hasClass(name) || el.className.split(/\s+/).includes(name);
  el.insertBefore = function (node, next) {
    if (node === next) return;
    if (node.parentNode) node.remove();
    const index = next ? this.children.indexOf(next) : this.children.length;
    assert.ok(index >= 0);
    node.parentNode = this;
    this.children.splice(index, 0, node);
  };
  el.remove = function () {
    const siblings = this.parentNode?.children;
    if (siblings) siblings.splice(siblings.indexOf(this), 1);
    this.parentNode = null;
  };
  el.append = (...nodes) => nodes.forEach((node) => el.insertBefore(node, null));
  el.prepend = (...nodes) => {
    const first = el.firstChild;
    nodes.forEach((node) => el.insertBefore(node, first));
  };
  el.querySelectorAll = (selector) => findAllElements(el, (node) => node !== el && selector.split(',').some((part) => {
    const key = /^\[data-scroll-key="([^"]+)"\]$/.exec(part.trim());
    if (key) return node.dataset.scrollKey === key[1];
    const cls = /^(\w*)\.([\w-]+)$/.exec(part.trim());
    return cls && (!cls[1] || node.tagName === cls[1].toUpperCase()) && node.classList.contains(cls[2]);
  }));
  el.querySelector = (selector) => el.querySelectorAll(selector)[0] || null;
  el.click = () => {
    el.dispatch('click');
    if (el.tagName === 'SUMMARY' && el.parentNode?.tagName === 'DETAILS') {
      el.parentNode.open = !el.parentNode.open;
      el.parentNode.dispatch('toggle');
    }
  };
  return el;
}

function collectButtons(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (node.tagName === 'BUTTON') out.push(node);
  for (const ch of node.children || []) collectButtons(ch, out);
  return out;
}

function collectText(node) {
  if (!node) return '';
  if (typeof node === 'string') return node;
  if (node.nodeType === 3) return node.textContent || '';
  return [node.textContent || '', ...(node.children || []).map(collectText)].join(' ');
}

const orchestrationDiagnostics = [
  {event:'hook_policy_diagnostic'}, {event:'readonly_host_failover'},
  {kind:'aiden_model_fallback'}, {kind:'aiden_gemini_fallback'}, {kind:'quota_fallback'},
];

test('probe and diagnostic events do not supersede an accepted progress followup', () => {
  const scope = vm.createContext({selected: 'probe-followup'});
  vm.runInContext(legacy('followups.js'), scope);
  const accepted = {createdAt: 1797000000, baselineCount: 0, requestId: 'progress-query'};
  const later = {role: 'assistant', phase: 'final_answer', timestamp: accepted.createdAt + 2};
  for (const team_meta of orchestrationDiagnostics) {
    const diagnostic = {...later, team_meta};
    assert.equal(scope.acceptedOutboxWasSuperseded('probe-followup', accepted, [diagnostic]), false);
    scope.followup={status:'completed',client_request_id:accepted.requestId};
    assert.equal(scope.acceptedOutboxWasSuperseded('probe-followup', accepted, [diagnostic]), false);
    scope.followup=null;
  }
  for (const kind of ['probe_wait_start', 'probe_wait_done', 'probe_wait_rejected']) {
    for (const role of ['system', 'assistant']) {
      for (const metadata of [{team_meta: {kind}}, {kind}, {kind, team_meta: {kind: 'role_reply'}}]) {
        assert.equal(scope.acceptedOutboxWasSuperseded('probe-followup', accepted,
          [{...later, role, ...metadata}]), false);
      }
    }
  }
  assert.equal(scope.acceptedOutboxWasSuperseded('probe-followup', accepted,
    [{...later, team_meta: {kind: 'role_reply', is_intermediate: true}}]), false);
  assert.equal(scope.acceptedOutboxWasSuperseded('probe-followup', accepted,
    [{...later, team_meta: {kind: 'role_reply', is_intermediate: false, probe_wait: {label: '盯盘'}}}]), true);
  assert.equal(scope.acceptedOutboxWasSuperseded('probe-followup', accepted,
    [{role: 'user', timestamp: later.timestamp}]), true);
});

test('list refresh keeps a ruling across stale snapshots and yields to a newer fuse', async () => {
  const sid = 'gate-session';
  const fuseError = '终验门禁熔断，待人工裁决。缺少移动端截图。';
  const warning = (round, promptAt = 100) => ({
    session_id: sid, status: 'completed', prompt_at: promptAt, last_error: fuseError, content_stamp: 'fuse',
    team: {enabled: true, status: 'idle', final_gate_state: {status: 'fuse_warning', round}},
  });
  const original = warning(3);
  const nodes = new Map();
  const bar = makeEl('section');
  bar.hidden = true;
  nodes.set('team-gate-ruling-bar', bar);
  const $ = (id) => {
    if (!nodes.has(id)) nodes.set(id, makeEl('div'));
    return nodes.get(id);
  };
  const polls = [], posts = [], snapshots = [];
  let rowLabel;
  const ctx = vm.createContext({
    $, selected: sid, draft: null, tasks: [original], serverMessages: [], syncFailed: false,
    shownStamp: 'fuse', lastMessagesAt: Date.now(), messageNodes: new Map(),
    document: {createElement: makeEl},
    uiText: (_key, fallback) => fallback,
    currentComputerEpoch: () => '1:local',
    activeComputerScope: () => '',
    boardSnapshotCache: {save: (_scope, snapshot) => snapshots.push(structuredClone(snapshot.tasks[0]))},
    fetchBoardJson: () => new Promise(resolve => polls.push(task => resolve({sessions: [task]}))),
    fetch: () => new Promise(resolve => posts.push(resolve)),
    readJson: async response => response.data,
    renderList: () => { rowLabel = ctx.taskStatusLabel(ctx.tasks[0]); },
    showTask: () => ctx.renderTeamGateRulingBar(ctx.tasks[0]),
    refreshQuestions() {}, refreshMessages() {}, refreshFollowup() {}, showSync() {}, prefetchConversations() {},
  });
  vm.runInContext(legacy('teams.js', 'task-row.js', 'refresh.js'), ctx);
  const action = name => findElement(bar, el => el.dataset?.gateAction === name);
  const poll = task => {
    const pending = ctx.refreshOnce();
    polls.shift()(task);
    return pending;
  };
  const assertRuling = () => {
    assert.equal(rowLabel, '终验待裁决');
    assert.equal(bar.hidden, false);
  };
  await poll(original);
  assertRuling();
  const stalePoll = ctx.refreshOnce();
  const accepting = action('accept').click();
  assert.equal(bar.hidden, true);
  assert.equal(rowLabel, '已完成');
  posts.shift()({ok: true, data: {team: {
    ...original.team, final_gate_state: {status: 'accepted', round: 3, accepted_at: 123},
  }}});
  await accepting;
  assert.equal(snapshots.at(-1).team.final_gate_state.accepted_at, 123);
  polls.shift()(warning(3));
  await stalePoll;
  assert.equal(bar.hidden, true);
  assert.equal(rowLabel, '已完成');
  assert.equal(ctx.tasks[0].last_error, undefined);
  assert.equal(snapshots.at(-1).team.final_gate_state.status, 'accepted');
  assert.equal(snapshots.at(-1).last_error, undefined);
  await poll(warning(4));
  assertRuling();
  assert.equal(ctx.tasks[0].team.final_gate_state.round, 4);

  const reworking = action('rework').click();
  await poll({...warning(4), title: '轮询更新的标题'});
  assert.equal(bar.hidden, true);
  assert.equal(ctx.tasks[0].status, 'running');
  assert.equal(snapshots.at(-1).team.final_gate_state.status, 'fuse_warning', 'do not persist an unconfirmed click');
  posts.shift()({ok: false, data: {error: '返修提交失败'}});
  await reworking;
  assertRuling();
  assert.equal(ctx.tasks[0].status, 'completed');
  assert.equal(ctx.tasks[0].title, '轮询更新的标题');
  assert.equal(ctx.tasks[0].last_error, fuseError);
  assert.match(collectText(bar), /返修提交失败/);

  const superseded = action('accept').click();
  await poll(warning(4, 120)); // The round number is reused by a new turn.
  assertRuling();
  posts.shift()({ok: true, data: {team: {...original.team, final_gate_state: {status: 'accepted', round: 4}}}});
  await superseded;
  assertRuling();
  assert.equal(ctx.tasks[0].prompt_at, 120);
});

const fetchCalls = [];
const sandbox = {
  console,
  URL,
  Date,
  dateTime: new Intl.DateTimeFormat('zh-CN'),
  Set,
  Map,
  Array,
  Object,
  JSON,
  Error,
  Promise,
  setTimeout,
  clearTimeout,
  document: {
    createElement: (tag) => makeEl(tag),
    createTextNode: (t) => ({nodeType: 3, textContent: String(t)}),
    body: makeEl('body'),
  },
  hostIcon: (h) => makeEl('span'),
  boardPath: (path) => path,
  uiText: (key, fallback) => fallback,
  providerName: (h) => ({codex: 'Codex', antigravity: 'Antigravity', claude: 'Claude'}[h] || h || ''),
  readJson: async (res) => res._json,
  fetch: async (url, opts) => {
    fetchCalls.push({url, opts: opts ? {...opts, body: opts.body ? JSON.parse(opts.body) : null} : {}});
    return {ok: true, _json: {ok: true}};
  },
  tasks: [],
  selected: 'team-1',
  draft: null,
  busy: false,
  followup: null,
  serverMessages: [],
  queuedMessages: [],
  $: () => null,
  refresh: async () => {},
  showTask: () => {},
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
vm.runInContext(teamsSrc, sandbox);
vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/task-row.js'), 'utf8'), sandbox);
vm.runInContext(composerSrc, sandbox);
vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/message-cache.js'), 'utf8'), sandbox);
vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/messages.js'), 'utf8'), sandbox);

test('dynamic mention bar tracks sticky defaults and restores the configured entry', () => {
  const nodes = new Map(['composer-card', 'team-mention-menu', 'prompt'].map(id => [id, makeEl()]));
  const ctx = vm.createContext({...sandbox, $: id => nodes.get(id)});
  vm.runInContext(teamsSrc, ctx);
  const team = {enabled: true, mode: 'dynamic', entry_role: '2-2', coordinator_role: '2-2',
    default_role: '3-1', sticky_role_id: 'architect', sticky_role_mention: '3-1', roles: [
      {id: 'lead', mention: '2-2', name: '主控'},
      {id: 'architect', mention: '3-1', name: '架构师', host: 'codex', model: 'test-model', prompt: '职责提示'},
      {id: 'disabled', mention: '1-2', enabled: false},
    ]};
  const bar = nodes.get('team-mention-menu');
  const render = value => {
    ctx.renderTeamMentionBar({team: value});
    return collectButtons(bar);
  };
  const [lead, architect] = render(team);
  assert.equal(bar.children[0].textContent, '当前默认 @3-1（点击 @ 可切换）：');
  assert.equal(lead.dataset.defaultTarget, undefined);
  assert.equal(architect.className, 'team-mention-item');
  assert.equal(architect.dataset.defaultTarget, 'true');
  assert.equal(architect.dataset.stickyTarget, 'true');
  assert.equal(architect.children.at(-1).className, 'team-mention-default-badge');
  assert.equal(architect.children.at(-1).textContent, '当前默认');
  assert.equal(architect.title, '架构师 · Codex / test-model\n职责提示\n当前默认处理角色，点击其他 @ 角色可切换');
  for (const field of ['sticky_role_id', 'sticky_role_mention', 'default_role']) {
    assert.notEqual(ctx.sessionTeamStateSignature(team), ctx.sessionTeamStateSignature({...team, [field]: null}));
  }
  assert.equal(render({...team, sticky_role_id: 'legacy-id'})[1].dataset.stickyTarget, 'true');
  assert.equal(render({...team, sticky_role_mention: null})[1].dataset.stickyTarget, 'true');
  const restored = {...team, sticky_role_id: null, sticky_role_mention: null, default_role: '2-2'};
  const restoredChips = render(restored);
  assert.equal(bar.children[0].textContent, '协同成员（输入 @ 或点击插入）：');
  assert.equal(restoredChips[0].dataset.defaultTarget, 'true');
  assert.equal(restoredChips[0].dataset.stickyTarget, undefined);
  assert.equal(restoredChips[0].children.at(-1).textContent, '默认');
  assert.equal(restoredChips[1].dataset.defaultTarget, undefined);
  assert.equal(render({...restored, default_role: null})[0].dataset.defaultTarget, 'true');
  assert.equal(render({...restored, default_role: null, entry_role: null})[0].dataset.defaultTarget, 'true');
  const invalid = {...team, sticky_role_id: 'disabled', sticky_role_mention: '1-2', default_role: '2-2'};
  assert.equal(render(invalid)[0].dataset.defaultTarget, 'true');
  assert.equal(bar.children[0].textContent, '协同成员（输入 @ 或点击插入）：');
  for (const chip of render({...team, mode: 'pipeline'})) {
    assert.equal(chip.dataset.defaultTarget, undefined);
    assert.equal(chip.dataset.stickyTarget, undefined);
    assert.equal(findAllElements(chip, el => el.className === 'team-mention-default-badge').length, 0);
  }
  assert.equal(bar.children[0].textContent, '流水线成员（输入 @ 或点击插入）：');
});

test('sticky composer placeholder is confined to idle dynamic team input', () => {
  const nodes = new Map();
  const getEl = id => {
    if (!nodes.has(id)) nodes.set(id, makeEl());
    return nodes.get(id);
  };
  const ctx = vm.createContext({...sandbox, $: getEl, questionGroups: [], pendingPhotos: []});
  vm.runInContext(composerSrc, ctx);
  ctx.currentQueuedItems = () => [];
  const task = {session_id: 'sticky-composer', provider: 'codex', status: 'completed',
    team: {enabled: true, status: 'idle', mode: 'dynamic', sticky_role_mention: '@3-1'}};
  const render = value => {
    ctx.renderClaudeComposer(value, getEl('send'));
    return getEl('prompt').placeholder;
  };
  assert.equal(render(task), '当前默认由 @3-1 处理，输入消息继续追问（输入 @ 可切换）…');
  assert.equal(render({...task, team: {...task.team, sticky_role_mention: null}}), '输入消息，继续追问…');
  assert.equal(render({...task, team: {...task.team, mode: 'pipeline'}}), '输入消息，继续追问…');
  assert.equal(render({...task, status: 'running'}), '协同执行中，发送将自动排队…');
  ctx.currentQueuedItems = () => [{}];
  assert.equal(render(task), '继续输入可追加下一条排队消息…');
  ctx.currentQueuedItems = () => [];
  ctx.followup = {confirmation_pending: true};
  assert.equal(render(task), '请先确认上方需求，可先写好下一条…');
  ctx.followup = null;
  ctx.questionGroups = [{}];
  assert.equal(render(task), '可回答上方问题，也可以输入追问…');
  ctx.questionGroups = [];
  assert.match(render({...task, team: {...task.team, status: 'paused_checkpoint', checkpoint: {kind: 'design_confirm'}}}), /^待确认：/);
  ctx.followup = {status: 'waiting_session'};
  assert.equal(render(task), '输入消息，继续追问…');
});

test('external recovery verification has dedicated checkpoint, composer and headline copy', () => {
  const ctx = vm.createContext({document: sandbox.document});
  vm.runInContext(teamsSrc, ctx);
  for (const [mention, roleId, roleName] of [[undefined, undefined, undefined], ['coder', 'next-coder', undefined], ['coder', 'next-coder', '编码工程师']]) {
    const checkpoint = {
      kind: 'recovery_human_verify', checkpoint_id: 'cp-verify',
      next_role_mention: mention, next_role_id: roleId, next_role_name: roleName,
      blocked_role_id: 'stale-role', blocked_role_name: '过期阻塞角色',
      // Stale channel metadata must not turn this pause into a desktop connection prompt.
      blocked_role_mention: 'stale',
    };
    const task = {session_id: 'team-verify', status: 'completed',
      team: {enabled: true, status: 'paused_checkpoint', checkpoint}};
    ctx.tasks = [task];
    const action = mention ? '已核验，交由 @coder 继续' : '已核验，继续执行';
    for (const kind of ['checkpoint', 'recovery_human_verify']) {
      for (const detail of [
        {text: '页面已有提交，请核对回执', reason: '重启前结果未知', expected: '页面已有提交，请核对回执'},
        {reason: '重启前结果未知', expected: '重启前结果未知'},
        {expected: '服务重启时检测到显式外部操作结果不明，请核对当前状态后继续。'},
      ]) {
        const item = {text: detail.text, team_meta: {...checkpoint, kind,
          checkpoint_kind: kind === 'checkpoint' ? checkpoint.kind : undefined, reason: detail.reason}};
        const card = ctx.renderTeamEventCard(item, task.session_id);
        assert.match(card.className, /team-checkpoint-card is-warning/);
        assert.equal(findElement(card, node => node.className === 'team-checkpoint-title').textContent, '外部操作结果待核验');
        assert.equal(findElement(card, node => node.className === 'team-checkpoint-body').children[1].textContent, detail.expected);
        assert.equal(collectButtons(card).length, 1);
        assert.equal(collectButtons(card)[0].textContent, action);
        assert.doesNotMatch(collectText(card), /阶段「」|@下一角色|连接桌面端/);
      }
    }
    const summary = ctx.teamStateSummaryText(task);
    assert.equal(summary, `检测到显式外部操作在重启时结果不明；核验后点击上方「${action}」恢复，或在下方补充说明继续。`);
    const flow = ctx.buildTeamFlowModel(task, []);
    assert.equal(flow.headline, '已暂停：待核验外部操作回执');
    const paused = flow.nodes.find(node => node.state === 'paused');
    assert.ok(paused);
    assert.equal(paused.subtext, '外部操作待核验');
    assert.equal(paused.role_name, roleName || '外部核验');
    assert.equal(paused.mention, mention || '');
    assert.equal(paused.role_id, roleId || '');
    assert.doesNotMatch([paused.subtext, paused.role_name, paused.mention].join(' '), /桌面端|下一角色|过期阻塞角色|stale/);
    assert.doesNotMatch(summary + flow.headline, /阶段「」|@下一角色|连接桌面端/);
  }
});

test('service restart recovery appears only for the current paused checkpoint', () => {
  const ctx = vm.createContext({document: sandbox.document});
  vm.runInContext(teamsSrc, ctx);
  const checkpoint = {kind: 'service_restart', checkpoint_id: 'cp-restart', next_role_mention: 'coder'};
  const item = {
    text: '正在等待宿主通道就绪',
    team_meta: {kind: 'checkpoint', checkpoint_kind: 'service_restart', checkpoint_id: 'cp-restart'},
  };
  const task = {session_id: 'team-restart', status: 'completed', team: {enabled: true, checkpoint}};
  ctx.tasks = [task];

  for (const status of ['paused_checkpoint', 'stopped', 'failed', 'completed', 'running']) {
    task.team.status = status;
    const card = ctx.renderTeamEventCard(item, task.session_id);
    const summary = ctx.teamStateSummaryText(task);
    const flow = ctx.buildTeamFlowModel(task, [item]);
    if (status === 'paused_checkpoint') {
      assert.match(card.className, /team-checkpoint-card is-warning/);
      assert.match(collectText(card), /服务重启自动恢复中/);
      assert.equal(collectButtons(card)[0]?.textContent, '立即恢复继续');
      assert.match(summary, /自动从.*续跑/);
      assert.match(flow.headline, /重启恢复中/);
      assert.ok(flow.nodes.some((node) => node.subtext === '重启恢复中 · 自动续跑'));
    } else {
      assert.equal(card.hidden, true, status);
      assert.equal(collectText(card), '', status);
      assert.doesNotMatch(summary, /自动从.*续跑/, status);
      assert.doesNotMatch(flow.headline, /重启恢复中/, status);
      assert.ok(!flow.nodes.some((node) => node.subtext === '重启恢复中 · 自动续跑'), status);
    }
  }

  task.team.status = 'paused_checkpoint';
  for (const activeCheckpoint of [null, {...checkpoint, checkpoint_id: 'cp-new'}, {...checkpoint, kind: 'stage_confirm'}]) {
    task.team.checkpoint = activeCheckpoint;
    assert.equal(ctx.renderTeamEventCard(item, task.session_id).hidden, true);
  }
  assert.equal(ctx.renderTeamEventCard(item, 'hidden-deploy-session').hidden, true);
});

{
  const task = {session_id: 'team-1', status: 'completed',
    team: {enabled: true, status: 'idle', final_gate_state: {status: 'fuse_warning'}}};
  const list = makeEl();
  const row = makeEl();
  const empty = makeEl();
  const listEnv = vm.createContext({list, tasks: [task], selected: task.session_id, listSignature: ''});
  vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/task-list.js'), 'utf8'), listEnv);
  assert.equal(listEnv.isTaskPending(task), true);
  vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/task-row.js'), 'utf8'), listEnv);
  Object.assign(listEnv, {
    isListVisible: () => false,
    listTools: () => [],
    listRows: () => listEnv.visibleTasks().map(() => row),
    emptyListNode: () => empty,
  });
  vm.runInContext("statusFilter = 'pending'", listEnv);
  assert.equal(listEnv.isTaskPending(task), true);
  listEnv.renderList();
  assert.deepEqual(list.children, [row]);
  const previousRender = list.children;
  listEnv.renderList();
  assert.equal(list.children, previousRender);

  task.team.final_gate_state.status = 'accepted';
  assert.equal(listEnv.isTaskPending(task), false);
  listEnv.renderList();
  assert.deepEqual(list.children, [empty]);
}

(async () => {
  {
    const nodes = new Map();
    const getEl = (id) => {
      if (!nodes.has(id)) nodes.set(id, makeEl());
      return nodes.get(id);
    };
    const task = {session_id: 'queue-team', status: 'completed', provider: 'codex',
      team: {enabled: true, status: 'running'}};
    const requests = [];
    let followupState = {};
    const itemId = 'queued-team-1';
    const scope = vm.createContext({
      ...sandbox,
      AbortController,
      $: getEl,
      document: {...sandbox.document, querySelectorAll: () => []},
      tasks: [task],
      selected: task.session_id,
      queuedMessages: [],
      pendingPhotos: [],
      questionGroups: [],
      optimisticBySession: new Map(),
      promptDrafts: {save() {}},
      renderPendingPhotos() {},
      schedulePromptResize() {},
      conversationScroller: {latest() {}},
      newRequestId: () => itemId,
      quote: null,
      chosenModel: '',
      chosenEffort: '',
      settingsSignature: '',
      interruptBusy: false,
      hookQueuedProvider: () => false,
      fetchBoardJson: async () => followupState,
      fetch: async (url, {body}) => {
        const payload = JSON.parse(body);
        requests.push([url, payload]);
        assert.equal(url, '/api/sessions/queue-team/followup');
        const text = payload.prompt || '改后追问';
        const queued = !payload.cancel && !payload.send_now;
        followupState = {
          queued,
          queued_messages: queued ? [{request_id: itemId, text}] : [],
          mid_turn: !!payload.send_now,
          dispatched: !!payload.send_now,
          followup: {status: 'running'},
          outbox: payload.cancel ? [] : [{requestId: itemId, state: queued ? 'queued' : 'sent', text}],
        };
        return {ok: true, _json: followupState};
      },
    });
    vm.runInContext(legacy('composer.js', 'outbox.js', 'conversation.js', 'followups.js', 'composer-bindings.js'), scope);
    scope.renderConversation = () => {};
    scope.showTask = () => scope.renderQueuedPanel(task);
    const sendFollowup = scope.sendFollowup;
    let sent;
    scope.sendFollowup = (item) => {
      assert.equal(item.willQueue, true);
      assert.equal(getEl('queued-panel').hidden, false);
      assert.match(getEl('queued-list').children[0].className, /is-pending/);
      sent = sendFollowup(item);
    };

    const action = getEl('send');
    scope.renderClaudeComposer(task, action);
    assert.equal(action.dataset.mode, 'interrupt');
    assert.equal(action.textContent, '停止');
    scope.pendingPhotos = [{}];
    scope.renderClaudeComposer(task, action);
    assert.equal(action.dataset.mode, 'send');
    assert.equal(action.disabled, false);
    scope.pendingPhotos = [];
    getEl('prompt').value = '追加排队追问';
    scope.renderClaudeComposer(task, action);
    assert.equal(action.textContent, '发送');
    assert.equal(action.disabled, false);
    getEl('form').dispatch('submit');
    assert.ok(sent);
    await sent;

    const [item] = scope.optimisticItems(task.session_id);
    assert.equal(item.state, 'queued');
    assert.equal(item.error, '');
    assert.equal(requests[0][0], '/api/sessions/queue-team/followup');
    assert.equal(requests[0][1].prompt, '追加排队追问');
    assert.equal(getEl('queued-count').textContent, '1');
    assert.equal(getEl('queued-sub').textContent, '本轮结束后自动发送（如需插队请先停止当前任务）');
    const actions = collectButtons(getEl('queued-list'));
    assert.deepEqual(actions.map((btn) => [btn.dataset.queuedAct, btn.disabled]), [
      ['edit', false], ['delete', false],
    ]);
    actions[0].click();
    assert.equal(findElement(getEl('queued-list'), (el) => el.tagName === 'TEXTAREA').value, '追加排队追问');
    await scope.saveEditedQueuedMessage(itemId, '改后追问');
    assert.equal(requests[1][1].edit_queued, itemId);
    assert.match(collectText(getEl('queued-list')), /改后追问/);

    scope.followup = null;
    task.team.status = 'paused_checkpoint';
    scope.renderQueuedPanel(task);
    assert.deepEqual(collectButtons(getEl('queued-list')).map(btn => btn.dataset.queuedAct), ['edit', 'delete']);

    task.team.status = 'running';
    task.supports_mid_turn_followup = true;
    scope.renderQueuedPanel(task);
    const sendNow = collectButtons(getEl('queued-list')).find(btn => btn.dataset.queuedAct === 'send-now');
    assert.equal(sendNow.title, '直接追问（不停止当前任务）');
    await sendNow.click();
    assert.deepEqual(requests.slice(2), [['/api/sessions/queue-team/followup', {send_now: itemId}]]);
    assert.equal(scope.queuedMessages.length, 0);
    assert.equal(getEl('queued-panel').hidden, true);
  }

  for (const [mode, text] of [
    ['single', '已切回单模型模式 · 后续消息直接由单模型回复'],
    ['team', '已重新开启多 Agent 协作'],
  ]) {
    const divider = sandbox.messageNode({role: 'assistant', phase: 'final_answer', text,
      team_meta: {kind: 'mode_divider', mode}});
    assert.equal(divider.className, 'team-mode-divider');
    assert.equal(divider.children[0].textContent, text);
  }

  const previews = [];
  sandbox.tasks = [{session_id: 'team-1', cwd: '/tmp/workspace'}];
  sandbox.openFilePreview = (...args) => previews.push(args);
  const encoded = '"\\345\\206\\267 folder/\\"资料\\".md"';
  const removed = '\\345\\206\\267.txt (已删除/还原)';
  const literal = '名称\\123.txt';
  const files = [encoded, removed, literal, '已删除说明.md', ...Array.from({length: 21}, (_, i) => 'test-' + i)];
  const handoff = sandbox.renderTeamEventCard({team_meta: {kind: 'handoff', changed_files: files}}, 'team-1');
  const fileBar = handoff.children.at(-1);
  const [summary, fileList] = fileBar.children;
  assert.equal(fileBar.tagName, 'DETAILS');
  assert.equal(fileBar.open, false);
  assert.equal(summary.tagName, 'SUMMARY');
  assert.equal(summary.textContent, '工作区变更 · 25 个文件');
  assert.equal(fileList.className, 'team-files-list');
  assert.equal(collectButtons(fileList).length, 24);
  assert.equal(fileList.children.at(-1).textContent, '另有 1 个文件');
  assert.equal(fileList.children[0].textContent, '冷 folder/"资料".md');
  assert.equal(fileList.children[1].textContent, '冷.txt (已删除/还原)');
  assert.equal(fileList.children[1].disabled, true);
  assert.equal(fileList.children[2].textContent, literal);
  fileList.children[0].click();
  fileList.children[1].click();
  fileList.children[3].click();
  assert.deepEqual(previews, [['team-1', '冷 folder/"资料".md', '/tmp/workspace'],
    ['team-1', '已删除说明.md', '/tmp/workspace']]);
  assert.equal(sandbox.renderChangedFilesBar([], 'team-1'), null);

  // 1. Failed team status must NOT be hidden behind `task.status === 'running'` and must NEVER fabricate `'成员（Codex）'`
  const failedTask = {
    session_id: 'team-1',
    provider: 'antigravity',
    status: 'running',
    team: {
      enabled: true,
      name: '实机交互闭环组',
      mode: 'pipeline',
      status: 'failed',
      active_role_id: null,
      active_role_name: null,
      active_role_host: null,
      last_error: 'Codex 启动超时',
      roles: [
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'antigravity'},
        {id: 'verifier', mention: 'verifier', name: '实机验收官', host: 'codex'},
      ],
    },
  };
  const failedText = sandbox.teamStateSummaryText(failedTask);
  assert.match(failedText, /多模型协同异常.*Codex 启动超时/);
  assert.doesNotMatch(failedText, /成员.*Codex/);

  const runningGate = {...failedTask, team: {...failedTask.team, status: 'running',
    phase_label: '终验门禁核对中', active_role_id: '__final_gate__', active_role_name: '终验门禁',
    active_role_host: 'codex', active_harness: 'cli', active_task_brief: '独立冷上下文核对'}};
  assert.equal(sandbox.taskStatusLabel(runningGate), '终验门禁核对中');
  assert.match(sandbox.teamStateSummaryText(runningGate), /终验门禁核对中.*独立冷上下文/);
  const gateFlow = sandbox.buildTeamFlowModel(runningGate, []);
  assert.equal(gateFlow.headline, '终验门禁核对中');
  assert.equal(gateFlow.nodes.find((entry) => entry.state === 'active').subtext, '终验门禁核对中');
  const fuseTask = {...runningGate, status: 'completed', title: '终验样例', updated_at: 1760000000,
    last_error: '终验门禁熔断，待人工裁决。', team: {...runningGate.team, status: 'idle',
      final_gate_state: {status: 'fuse_warning'}}};
  const fuseRow = sandbox.taskRow(fuseTask);
  assert.ok(findElement(fuseRow, (element) => element.className === 'ask-dot'));
  assert.ok(findElement(fuseRow, (element) => element.className === 'status-icon approval'));
  assert.equal(findElement(fuseRow, (element) => element.className === 'state-tag approval').textContent, '终验待裁决');
  assert.doesNotMatch(collectText(fuseRow), /出错结束/);
  for (const [gate_verdict, css, title, expected] of [
    ['PASS', 'pass', '终验通过', /终验通过.*gpt-6.2-sol.*超高/],
    ['REJECT', 'reject', '自动复核未通过 · 已退回补充', /自动复核未通过 · 已退回补充.*第 1\/2 次.*漏测 Android/],
    ['FUSE_WARNING', 'fuse', '自动复核未通过 · 附提醒', /自动复核未通过 · 附提醒.*漏测 Android/],
    ['ERROR', 'error', '自动复核暂不可用', /自动复核暂不可用.*CLI 超时/],
  ]) {
    const card = sandbox.renderTeamEventCard({team_meta: {kind: 'gate', gate_verdict, round: 1,
      max_rejections: 2, model: 'gpt-6.2-sol', effort: 'xhigh', summary: '实测汇总',
      error: 'CLI 超时', hard_issues: [{reason: '漏测 Android'}]}}, 'team-1');
    assert.equal(card.className, 'team-gate-card is-' + css);
    assert.equal(findElement(card, (element) => element.className === 'team-gate-title').textContent, title);
    assert.match(collectText(card), expected);
  }
  const secondRejection = sandbox.renderTeamEventCard(
    {team_meta: {kind: 'gate', gate_verdict: 'REJECT', round: 2, max_rejections: 2}}, 'team-1');
  assert.match(collectText(secondRejection), /第 2\/2 次/);

  // 2. Plan card renders stages and per-role mandates
  const planCard = sandbox.renderTeamEventCard({
    role: 'assistant',
    text: '已按提示词解析分工计划',
    team_meta: {
      kind: 'plan',
      stages: [
        {role_id: 'verifier', role_name: '实机验收官', mention: 'verifier', host: 'codex', phase_label: '实机审查 / 问题发现', mandate: '用 GPT 操作浏览器审查'},
        {role_id: 'coder', role_name: '编码工程师', mention: 'coder', host: 'antigravity', phase_label: '方案与实现', mandate: '第一性原理抽象优化'},
        {role_id: 'verifier', role_name: '实机验收官', mention: 'verifier', host: 'codex', phase_label: '复验闭环门禁', mandate: '用 GPT 操作浏览器审查'},
      ],
    },
  }, 'team-1');
  assert.equal(planCard.className, 'team-plan-card');
  const planText = collectText(planCard);
  assert.match(planText, /第 1 棒/);
  assert.match(planText, /第 3 棒/);
  assert.match(planText, /复验闭环门禁/);
  assert.match(planText, /第一性原理抽象优化/);

  // 3. Plan A `harness_unavailable` checkpoint card shows 2 buttons and sends `harness_override: 'cli'`
  const pausedTask = {
    session_id: 'team-1',
    provider: 'antigravity',
    status: 'completed',
    team: {
      enabled: true,
      name: '实机交互闭环组',
      mode: 'pipeline',
      status: 'paused_checkpoint',
      checkpoint: {
        checkpoint_id: 'cp-123',
        auto_resume_until: (Date.now() + 1000) / 1000,
        kind: 'harness_unavailable',
        blocked_role_id: 'verifier',
        blocked_role_name: '实机验收官',
        blocked_role_mention: 'verifier',
        can_fallback_cli: true,
      },
    },
  };
  sandbox.tasks = [pausedTask];
  const pauseSummary = sandbox.teamStateSummaryText(pausedTask);
  assert.match(pauseSummary, /协同已暂停.*实机验收官.*桌面原生通道未连接/);

  const cpCard = sandbox.renderTeamEventCard({
    role: 'assistant',
    text: 'Codex 桌面原生桥接未连接',
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'harness_unavailable',
      checkpoint_id: 'cp-123',
      blocked_role_id: 'verifier',
      blocked_role_name: '实机验收官',
      blocked_role_mention: 'verifier',
      can_fallback_cli: true,
    },
  }, 'team-1');
  assert.match(cpCard.className, /team-checkpoint-card is-warning/);
  assert.match(collectText(cpCard), /30 分钟内恢复连接会自动继续/);
  const activeCheckpoint = pausedTask.team.checkpoint;
  activeCheckpoint.auto_resume_until = Date.now() / 1000 - 1;
  const expiredCard = sandbox.renderTeamEventCard({
    team_meta: {kind: 'checkpoint', checkpoint_kind: 'harness_unavailable', checkpoint_id: 'cp-123'},
  }, 'team-1');
  assert.doesNotMatch(collectText(expiredCard), /30 分钟内恢复连接会自动继续/);
  const btns = collectButtons(cpCard);
  assert.equal(btns.length, 2);
  assert.equal(btns[0].textContent, '已打开桌面端，重试继续');
  assert.equal(btns[1].textContent, '本轮改用命令行通道继续');

  fetchCalls.length = 0;
  btns[1].click();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, '/api/sessions/team-1/team');
  assert.deepEqual(fetchCalls[0].opts.body, {
    action: 'continue_checkpoint',
    note: '',
    harness_override: 'cli',
    checkpoint_id: 'cp-123',
  });

  // 4. Failed team session triggers dedicated `retry_team` action instead of generic single-host retry
  const completedFailedTask = {...failedTask, status: 'completed'};
  sandbox.tasks = [completedFailedTask];
  sandbox.followup = {status: 'failed', error: 'Codex 启动超时'};
  const retryInfo = sandbox.retryableTurnError(completedFailedTask);
  assert.ok(retryInfo);
  assert.equal(retryInfo.source, 'team_failed');
  assert.equal(retryInfo.mode, 'retry_team');

  fetchCalls.length = 0;
  sandbox.retryFailedTurn();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, '/api/sessions/team-1/team');
  assert.deepEqual(fetchCalls[0].opts.body, {action: 'retry'});

  // 5. Inline `@` mention autocomplete popover: trigger, filter, ArrowDown + Enter insertion, email non-trigger
  const elsById = {};
  const cardEl = makeEl('div');
  cardEl.id = 'composer-card';
  const promptEl = makeEl('textarea');
  promptEl.id = 'prompt';
  promptEl.setSelectionRange = (s, e) => { promptEl.selectionStart = s; promptEl.selectionEnd = e; };
  promptEl.focus = () => {};
  elsById['composer-card'] = cardEl;
  elsById['prompt'] = promptEl;
  const origAppend = cardEl.append.bind(cardEl);
  cardEl.append = (...nodes) => {
    for (const n of nodes) if (n?.id) elsById[n.id] = n;
    return origAppend(...nodes);
  };
  sandbox.$ = (id) => elsById[id] || null;
  sandbox.tasks = [{
    session_id: 'team-1',
    provider: 'antigravity',
    status: 'completed',
    team: {
      enabled: true,
      mode: 'pipeline',
      roles: [
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'antigravity', model: 'gemini-4-carbon-high'},
        {id: 'planner', mention: 'planner', name: '方案架构师', host: 'antigravity', model: 'gemini-4-neon-high'},
        {id: 'designer', mention: 'designer', name: '实机验收官', host: 'codex', model: ''},
      ],
    },
  }];

  // Email address must NOT trigger popover
  promptEl.value = 'contact user@example.com';
  promptEl.selectionStart = promptEl.value.length;
  sandbox.updateTeamMentionPopover();
  assert.equal(elsById['team-mention-popover']?.hidden ?? true, true);

  // Typing `@` on line 2 opens popover with all 3 roles
  promptEl.value = '1. 请审查\n2. 请 @';
  promptEl.selectionStart = promptEl.value.length;
  promptEl.selectionEnd = promptEl.value.length;
  sandbox.updateTeamMentionPopover();
  const pop = elsById['team-mention-popover'];
  assert.ok(pop && !pop.hidden);
  assert.equal(collectButtons(pop).length, 3);

  // ArrowDown selects 2nd role (`@planner`), Enter inserts `@planner ` right at cursor and prevents form submit
  let prevented = false;
  assert.equal(sandbox.handleTeamMentionKeydown({key: 'ArrowDown', preventDefault() { prevented = true; }}), true);
  assert.equal(prevented, true);
  prevented = false;
  assert.equal(sandbox.handleTeamMentionKeydown({key: 'Enter', shiftKey: false, isComposing: false, preventDefault() { prevented = true; }}), true);
  assert.equal(prevented, true);
  assert.equal(promptEl.value, '1. 请审查\n2. 请 @planner ');
  assert.equal(pop.hidden, true);

  // Typing `@cod` filters down to `@coder` (mention) and `@designer` (host: codex)
  promptEl.value = '3. @cod';
  promptEl.selectionStart = promptEl.value.length;
  promptEl.selectionEnd = promptEl.value.length;
  sandbox.updateTeamMentionPopover();
  assert.equal(collectButtons(pop).length, 2);
  assert.equal(sandbox.handleTeamMentionKeydown({key: 'Escape', preventDefault() {}}), true);
  assert.equal(pop.hidden, true);

  const levelRoles = [
    {id: 'junior', mention: '1-2', name: '校招执行', level: '1-2'},
    {id: 'developer', mention: '2-1', name: '独立研发', level: '2-1'},
    {id: 'specialist', mention: '2-2', name: '方向骨干', level: '2-2'},
    {id: 'architect', mention: '3-1', name: '高级架构师', level: '3-1'},
    {id: 'operator', mention: 'operator', name: '桌面操作员', level: '1-2', optional: true},
  ];
  const levelTask = {
    session_id: 'tiered-dev',
    team: {enabled: true, mode: 'dynamic', status: 'idle', roles: levelRoles},
  };
  const plainTask = sandbox.tasks[0];
  sandbox.tasks = [levelTask];
  sandbox.selected = levelTask.session_id;
  const roleBadges = (node) => findAllElements(node, (el) => el.className === 'team-level-badge').map((el) => el.dataset.level);
  const actionBadges = (node) => findAllElements(node, (el) => el.className?.split(/\s+/).includes('team-action-badge')).map((el) => el.textContent);
  for (const [query, expectedBadges, activate, inserted] of [
    ['@1', ['1-2'], (buttons) => buttons[0].click(), '@1-2 '],
    ['@2-', ['2-1', '2-2'], () => {
      sandbox.handleTeamMentionKeydown({key: 'ArrowDown', preventDefault() {}});
      sandbox.handleTeamMentionKeydown({key: 'Enter', preventDefault() {}});
    }, '@2-2 '],
    ['＠3-', ['3-1'], (buttons) => buttons[0].click(), '@3-1 '],
  ]) {
    promptEl.value = `请 ${query}`;
    promptEl.selectionStart = promptEl.selectionEnd = promptEl.value.length;
    sandbox.updateTeamMentionPopover();
    assert.equal(pop.hidden, false);
    assert.deepEqual(roleBadges(pop), expectedBadges);
    activate(collectButtons(pop));
    assert.equal(promptEl.value, `请 ${inserted}`);
    assert.equal(pop.hidden, true);
  }

  const levelMentionBar = makeEl('div');
  elsById['team-mention-menu'] = levelMentionBar;
  sandbox.renderTeamMentionBar(levelTask);
  assert.deepEqual(roleBadges(levelMentionBar), ['1-2', '2-1', '2-2', '3-1', '1-2']);
  for (const [index, prefix] of [[0, ''], [2, '@2-'], [3, '@3']]) {
    promptEl.value = `请 ${prefix}`;
    promptEl.selectionStart = promptEl.selectionEnd = promptEl.value.length;
    collectButtons(levelMentionBar)[index].click();
    assert.equal(promptEl.value, `请 @${levelRoles[index].mention} `);
  }
  delete elsById['team-mention-menu'];
  sandbox.tasks = [plainTask];
  sandbox.selected = plainTask.session_id;

  // 6. Real-time multi-role task flow diagram (`buildTeamFlowModel` & `renderTeamFlowBar`)
  const flowTask = {
    session_id: 'team-1',
    provider: 'antigravity',
    status: 'running',
    team: {
      enabled: true,
      name: '日常开发',
      mode: 'dynamic',
      status: 'running',
      active_role_id: 'operator',
      active_role_name: '电脑操作员',
      active_role_host: 'codex',
      active_harness: 'app',
      active_task_brief: '打开页面并截取桌面与移动端截图',
      revision_count: 0,
      roles: [
        {id: 'lead', mention: 'lead', name: '主控架构师', host: 'antigravity', enabled: true, can_delegate: true},
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'antigravity', enabled: true},
        {id: 'reviewer', mention: 'reviewer', name: '代码审查官', host: 'codex', enabled: false},
        {id: 'operator', mention: 'operator', name: '电脑操作员', host: 'codex', enabled: true},
      ],
    },
  };
  const flowMsgs = [
    {role: 'user', text: '帮我实机检查并优化页面'},
    {
      role: 'assistant',
      text: '先请电脑操作员截图',
      turn_metrics: {duration_ms: 12000},
      team_meta: {kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead', host: 'antigravity', actual_harness: 'app'},
    },
    {role: 'assistant', text: '打开页面并截图', team_meta: {kind: 'handoff', from_mention: 'lead', to_mention: 'operator'}},
  ];
  const model = sandbox.buildTeamFlowModel(flowTask, flowMsgs);
  assert.equal(model.tone, 'running');
  assert.match(model.headline, /电脑操作员.*桌面原生.*打开页面并截取/);
  const nodeStates = model.nodes.filter((n) => n.type === 'node').map((n) => [n.mention, n.state]);
  // `@lead` done -> `@operator` active -> `@coder` standby (disabled `@reviewer` hidden!)
  assert.equal(JSON.stringify(nodeStates), JSON.stringify([['lead', 'done'], ['operator', 'active'], ['coder', 'standby']]));

  // 7. Per-role token consumption & share aggregation (`buildTeamFlowModel` + `renderTeamFlowBar`)
  const doneTask = {
    session_id: 'team-2',
    provider: 'antigravity',
    status: 'completed',
    team: {
      enabled: true,
      name: '日常开发',
      mode: 'dynamic',
      status: 'idle',
      revision_count: 0,
      roles: [
        {id: 'lead', mention: 'lead', name: '主控架构师', host: 'antigravity', color: '#2563eb', enabled: true, can_delegate: true},
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'antigravity', color: '#059669', enabled: true},
      ],
    },
  };
  const tokenMsgs = [
    {role: 'user', text: '完成功能并汇总'},
    {
      role: 'assistant',
      text: '派发编码任务',
      turn_metrics: {duration_ms: 10000, tokens: 200000},
      team_meta: {kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead', host: 'antigravity', color: '#2563eb'},
    },
    {
      role: 'assistant',
      text: '编码并测试通过',
      turn_metrics: {duration_ms: 41000, tokens: 1200000},
      team_meta: {kind: 'role_reply', role_id: 'coder', role_name: '编码工程师', mention: 'coder', host: 'antigravity', color: '#059669'},
    },
    {
      role: 'assistant',
      text: '最终汇总交付',
      turn_metrics: {duration_ms: 15000, tokens: 400000},
      team_meta: {kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead', host: 'antigravity', color: '#2563eb'},
    },
  ];
  const tokModel = sandbox.buildTeamFlowModel(doneTask, tokenMsgs);
  assert.equal(tokModel.tone, 'done');
  assert.equal(tokModel.totalTokens, 1800000);
  assert.equal(tokModel.roleTokenStats.length, 2);
  // Sorted descending by tokens: coder 1.2M (66.7%), lead 600K (33.3%, 2 hops)
  assert.equal(tokModel.roleTokenStats[0].role_id, 'coder');
  assert.equal(tokModel.roleTokenStats[0].tokens, 1200000);
  assert.equal(tokModel.roleTokenStats[0].hops, 1);
  assert.ok(Math.abs(tokModel.roleTokenStats[0].share - (1200000 / 1800000) * 100) < 0.01);
  assert.equal(tokModel.roleTokenStats[1].role_id, 'lead');
  assert.equal(tokModel.roleTokenStats[1].tokens, 600000);
  assert.equal(tokModel.roleTokenStats[1].hops, 2);
  assert.ok(Math.abs(tokModel.roleTokenStats[1].share - (600000 / 1800000) * 100) < 0.01);
  const doneNodes = tokModel.nodes.filter((n) => n.type === 'node' && n.state === 'done');
  assert.match(doneNodes[1].subtext, /41s.*1\.2M tok/);

  // Single-role round -> 100%
  const singleModel = sandbox.buildTeamFlowModel(doneTask, [
    {role: 'user', text: '直接回答'},
    {
      role: 'assistant',
      text: '直接完成',
      turn_metrics: {duration_ms: 5000, tokens: 50000},
      team_meta: {kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead', host: 'antigravity', color: '#2563eb'},
    },
  ]);
  assert.equal(singleModel.totalTokens, 50000);
  assert.equal(singleModel.roleTokenStats.length, 1);
  assert.equal(singleModel.roleTokenStats[0].share, 100);

  // Verify DOM rendering of renderTeamFlowBar
  const flowBar = makeEl('section');
  flowBar.id = 'team-flow-bar';
  const prevDollar = sandbox.$;
  sandbox.$ = (id) => (id === 'team-flow-bar' ? flowBar : prevDollar(id));
  sandbox.serverMessages = tokenMsgs;
  sandbox.renderTeamFlowBar(doneTask);
  assert.ok(flowBar && !flowBar.hidden);
  const collectByClass = (root, cls, acc = []) => {
    if (!root) return acc;
    if (String(root.className || '').split(/\s+/).includes(cls)) acc.push(root);
    for (const ch of root.children || []) collectByClass(ch, cls, acc);
    return acc;
  };
  const flowToggle = (bar) => collectByClass(bar, 'team-flow-toggle')[0];
  const expandFlowBar = (bar) => flowToggle(bar).click();
  expandFlowBar(flowBar);
  sandbox.$ = prevDollar;
  {
    const gemini = 'gemini-4-neon';
    const codex = 'gpt-6.2-sol';
    const roles = doneTask.team.roles.map((role) => ({...role, model: gemini}));
    const modelTask = {...doneTask, team: {...doneTask.team, roles}};
    const switched = {...tokenMsgs.at(-1), team_meta: {...tokenMsgs.at(-1).team_meta, host: 'codex', model: codex}};
    const modelMsgs = [...tokenMsgs, switched];
    const metrics = sandbox.buildTeamFlowModel(modelTask, modelMsgs);
    assert.deepEqual(Array.from(metrics.roleTokenStats, (stat) =>
      [stat.role_id, stat.host, Array.from(stat.models), stat.tokens, stat.hops]), [
      ['coder', 'antigravity', [gemini], 1200000, 1],
      ['lead', 'antigravity', [gemini], 600000, 2],
      ['lead', 'codex', [codex], 400000, 1],
    ]);
    assert.equal(new Set(metrics.roleTokenStats.map((stat) => stat.agg_key)).size, 3);
    assert.deepEqual(Array.from(metrics.modelTokenStats, (stat) => [stat.host, stat.tokens, stat.share]), [
      ['antigravity', 1800000, (1800000 / 2200000) * 100],
      ['codex', 400000, (400000 / 2200000) * 100],
    ]);
    assert.deepEqual(Array.from(metrics.modelDurationStats, (stat) => [stat.host, stat.duration_ms, stat.share]), [
      ['antigravity', 66000, (66000 / 81000) * 100],
      ['codex', 15000, (15000 / 81000) * 100],
    ]);
    const geminiHigh = 'gemini-4-neon-high';
    const sameHost = {...switched, team_meta: {...switched.team_meta, host: 'antigravity', model: geminiHigh}};
    const merged = sandbox.buildTeamFlowModel(modelTask, [...modelMsgs, sameHost]);
    const originalIcon = sandbox.hostIcon;
    sandbox.hostIcon = (host) => Object.assign(makeEl('span'), {className: 'host-icon', host});
    const tones = new Map(merged.roleTokenStats.map((stat) => [stat.agg_key, stat.color]));
    for (const [metric, rows, rollup, values] of [
      ['token', merged.roleTokenStats, merged.modelTokenStats, ['2.2M tok (84.6%)', '400K tok (15.4%)']],
      ['duration', merged.roleDurationStats, merged.modelDurationStats, ['1.4 分钟 (84.4%)', '0.3 分钟 (15.6%)']],
    ]) {
      const group = sandbox.renderTeamFlowMetricGroup(rows, metric, tones, rollup);
      assert.equal(collectByClass(group, 'team-flow-token-model').length, 0);
      assert.doesNotMatch(collectText(group), /gemini-4-neon|gpt-6\.2-sol/);
      const items = collectByClass(group, 'team-flow-' + metric + '-item');
      assert.equal(items.length, 3);
      assert.deepEqual(items.map((item) => item.children[1].host), ['antigravity', 'antigravity', 'codex']);
      assert.ok(items.every((item) => item.children[1].classList.contains('team-flow-token-host-icon')));
      assert.ok(items.every((item) => item.children[1].title === item.title));
      assert.ok(items[1].title.includes(`${gemini}, ${geminiHigh}`));
      assert.ok(items[2].title.includes(codex));
      assert.equal(collectByClass(items[1], 'team-flow-token-hops')[0].textContent, '×3');
      const pills = collectByClass(group, 'team-flow-model-pill');
      assert.deepEqual(pills.map((pill) => pill.children[0].host), ['antigravity', 'codex']);
      assert.ok(pills.every((pill) => pill.children[0].classList.contains('team-flow-token-host-icon')));
      assert.ok(pills.every((pill) => pill.children[0].title === pill.title));
      assert.deepEqual(pills.map((pill) => collectText(pill).trim()), values);
      assert.ok(pills[0].title.endsWith(` · ${gemini}, ${geminiHigh} · ${values[0]}`));
      assert.ok(pills[1].title.endsWith(` · ${codex} · ${values[1]}`));
    }
    const noModelGroup = sandbox.renderTeamFlowMetricGroup([], 'token', tones, singleModel.modelTokenStats);
    const [noModelPill] = collectByClass(noModelGroup, 'team-flow-model-pill');
    assert.equal(singleModel.modelTokenStats[0].models.length, 0);
    assert.equal(noModelPill.children[0].host, 'antigravity');
    assert.equal(noModelPill.title, 'Antigravity · 50K tok (100%)');
    sandbox.hostIcon = originalIcon;

    const liveTask = {...modelTask, team: {...modelTask.team, status: 'running',
      active_roles: [
        {role_id: 'lead', slot_id: 'lead#1', host: 'codex', model: codex},
        {role_id: 'lead', slot_id: 'lead#2', host: 'antigravity', model: gemini},
      ]}};
    const originalSelected = sandbox.selected;
    const originalMetrics = sandbox.currentTurnMetrics;
    sandbox.selected = liveTask.session_id;
    sandbox.currentTurnMetrics = {active_roles: [{role_id: 'lead', slot_id: 'lead#1', tokens: 100000, duration_ms: 4000}]};
    const liveStats = sandbox.buildTeamFlowModel(liveTask, modelMsgs);
    assert.deepEqual(Array.from(liveStats.roleTokenStats, (stat) => [Array.from(stat.models), stat.tokens, !!stat.active]), [
      [[gemini], 1200000, false], [[gemini], 600000, false], [[codex], 500000, true],
    ]);
    assert.equal(liveStats.modelDurationStats[1].duration_ms, 19000);
    sandbox.currentTurnMetrics = originalMetrics;
    sandbox.selected = originalSelected;
  }
  const chips = collectByClass(flowBar, 'team-flow-chip');
  assert.ok(chips.some((c) => c.textContent === '共 1.8M tok'), 'missing total tokens chip');
  const segs = collectByClass(flowBar, 'team-flow-token-seg');
  assert.equal(segs.length, 2);
  const items = collectByClass(flowBar, 'team-flow-token-item');
  assert.equal(items.length, 2);
  const itemTexts = items.map((el) => el.children.map((c) => c.textContent).join(' '));
  assert.match(itemTexts[0], /编码工程师.*1\.2M tok \(66\.7%\)/);
  assert.match(itemTexts[1], /主控架构师.*600K tok \(33\.3%\).*×2/);
  assert.equal(tokModel.totalDurationMs, 66000);
  assert.equal(chips.find((chip) => chip.className.includes('is-duration')).textContent, '共 1.1 分钟');
  assert.match(doneNodes[1].title, /本棒耗时 0\.7 分钟（占 62\.1%）/);
  assert.equal(singleModel.roleDurationStats[0].share, 100);
  assert.deepEqual(collectByClass(flowBar, 'team-flow-metric-label').map((el) => el.textContent), ['Token', '耗时']);

  // 8. Flow bar horizontal scroll must NOT reset to 0 on re-renders, updates, touch drag, or session round-trip
  sandbox.$ = (id) => (id === 'team-flow-bar' ? flowBar : prevDollar(id));
  const trackEl = flowBar._flowTrack;
  assert.ok(trackEl, 'persistent flow track slot must exist');
  trackEl.scrollLeft = 260;
  trackEl.dispatch('scroll');

  // Re-render identical state (e.g. poll / SSE tick): track node and scrollLeft stay untouched
  sandbox.renderTeamFlowBar(doneTask);
  assert.equal(flowBar._flowTrack, trackEl);
  assert.equal(trackEl.scrollLeft, 260, 'identical re-render must preserve scrollLeft');

  // Re-render when a new hop/token update arrives: track node stays persistent and preserves scrollLeft
  const extendedMsgs = [
    ...tokenMsgs,
    {
      role: 'assistant',
      text: '真机测试通过',
      turn_metrics: {duration_ms: 8000, tokens: 100000},
      team_meta: {kind: 'role_reply', role_id: 'qa', role_name: 'App 测试员', mention: 'qa', host: 'codex', color: '#ea580c'},
    },
  ];
  sandbox.serverMessages = extendedMsgs;
  sandbox.renderTeamFlowBar(doneTask);
  assert.equal(flowBar._flowTrack, trackEl);
  assert.equal(trackEl.scrollLeft, 260, 'live node update must preserve user scrollLeft');

  // Active touch drag defers DOM update until touchend, then preserves final scrollLeft
  trackEl.dispatch('touchstart');
  trackEl.scrollLeft = 340;
  trackEl.dispatch('scroll');
  const updatedTask = {...doneTask, team: {...doneTask.team, revision_count: 1}};
  sandbox.renderTeamFlowBar(updatedTask);
  assert.equal(trackEl.scrollLeft, 340, 'touching track must not snap back');
  trackEl.dispatch('touchend');
  assert.equal(trackEl.scrollLeft, 340, 'touchend flush must preserve final scrollLeft');

  // Switching to another session and back restores each session's remembered scrollLeft
  const otherTask = {...doneTask, session_id: 'team-3'};
  sandbox.renderTeamFlowBar(otherTask);
  expandFlowBar(flowBar);
  assert.equal(trackEl.scrollLeft, 0, 'new unseen session starts at scrollLeft 0');
  trackEl.scrollLeft = 120;
  trackEl.dispatch('scroll');
  sandbox.renderTeamFlowBar(updatedTask);
  assert.equal(trackEl.scrollLeft, 340, 'returning to team-2 restores remembered scrollLeft');
  sandbox.renderTeamFlowBar(otherTask);
  assert.equal(trackEl.scrollLeft, 120, 'returning to team-3 restores its own scrollLeft');
  sandbox.$ = prevDollar;

  // All viewport defaults, per-session overrides, and the actual viewport event bindings.
  const viewportBar = makeEl('section');
  const viewportPrompt = makeEl('textarea');
  const viewportEvents = makeEl();
  const previousTasks = sandbox.tasks;
  const previousSelected = sandbox.selected;
  sandbox.$ = (id) => id === 'team-flow-bar' ? viewportBar : id === 'prompt' ? viewportPrompt : prevDollar(id);
  sandbox.addEventListener = viewportEvents.addEventListener;
  sandbox.document.addEventListener = () => {};
  sandbox.schedulePromptResize = () => {};
  vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/viewport-bindings.js'), 'utf8'), sandbox);
  const setViewport = (width, coarse = false) => {
    sandbox.innerWidth = width;
    sandbox.matchMedia = (query) => {
      if (query === '(max-width: 1024px)') return {matches: width <= 1024};
      assert.equal(query, '(max-width: 1366px) and (pointer: coarse)');
      return {matches: width <= 1366 && coarse};
    };
  };
  const viewportToggle = () => flowToggle(viewportBar);
  const assertFlowCollapsed = (collapsed, compact) => {
    assert.equal(viewportBar.classList.contains('is-compact-viewport'), compact);
    assert.equal(viewportBar.classList.contains('is-collapsed'), collapsed);
    assert.equal(viewportToggle()['aria-expanded'], String(!collapsed));
    assert.equal(viewportToggle().textContent, collapsed ? '展开编排' : '收起');
    assert.equal(viewportBar._flowTrack.hidden, collapsed);
    assert.equal(viewportBar._flowSummary.hidden, collapsed);
    assert.equal(vm.runInContext('teamFlowCollapsed', sandbox), collapsed);
  };
  const viewportTask = {...doneTask, session_id: 'team-viewport'};
  const manualViewportTask = {...doneTask, session_id: 'team-viewport-override'};
  sandbox.tasks = [viewportTask, manualViewportTask];
  sandbox.selected = viewportTask.session_id;
  sandbox.serverMessages = tokenMsgs;
  for (const [width, coarse, compact] of [
    [390, false, true], [820, false, true], [1024, false, true], [1180, true, true],
    [1366, true, true], [1180, false, false], [1440, false, false],
  ]) {
    setViewport(width, coarse);
    viewportEvents.dispatch('resize');
    assertFlowCollapsed(true, compact);
  }
  delete sandbox.matchMedia;
  sandbox.innerWidth = 820;
  viewportEvents.dispatch('orientationchange');
  assertFlowCollapsed(true, true);
  delete sandbox.innerWidth;
  viewportEvents.dispatch('resize');
  assertFlowCollapsed(true, false);

  setViewport(1440);
  viewportEvents.dispatch('resize');
  assertFlowCollapsed(true, false);
  viewportToggle().click();
  assertFlowCollapsed(false, false);
  viewportToggle().click();
  assertFlowCollapsed(true, false);
  viewportBar._flowHead.click();
  assertFlowCollapsed(false, false);
  viewportToggle().click();
  assertFlowCollapsed(true, false);

  setViewport(390);
  sandbox.selected = manualViewportTask.session_id;
  sandbox.renderTeamFlowBar(manualViewportTask);
  assertFlowCollapsed(true, true);
  viewportBar._flowHead.dispatch('click', {target: {closest: (selector) => selector.includes('button') ? viewportToggle() : null}});
  assertFlowCollapsed(true, true);
  viewportToggle().click();
  assertFlowCollapsed(false, true);
  const collapseButton = viewportToggle();
  let propagationStopped = false;
  collapseButton.dispatch('click', {stopPropagation() { propagationStopped = true; }});
  if (!propagationStopped) viewportBar._flowHead.dispatch('click', {target: collapseButton});
  assertFlowCollapsed(true, true);
  assert.equal(propagationStopped, true);
  const headline = collectByClass(viewportBar, 'team-flow-headline')[0];
  viewportBar._flowHead.dispatch('click', {target: headline});
  assertFlowCollapsed(false, true);
  viewportBar._flowHead.click();
  assertFlowCollapsed(false, true);
  sandbox.selected = viewportTask.session_id;
  sandbox.renderTeamFlowBar(viewportTask);
  assertFlowCollapsed(true, true);
  sandbox.selected = manualViewportTask.session_id;
  sandbox.renderTeamFlowBar(manualViewportTask);
  assertFlowCollapsed(false, true);
  setViewport(1440);
  viewportEvents.dispatch('resize');
  assertFlowCollapsed(false, false);
  setViewport(390);
  viewportEvents.dispatch('orientationchange');
  assertFlowCollapsed(false, true);
  viewportToggle().click();
  assertFlowCollapsed(true, true);
  setViewport(1440);
  viewportEvents.dispatch('resize');
  assertFlowCollapsed(true, false);

  setViewport(820);
  const anonymousTeam = {...doneTask, session_id: ''};
  sandbox.renderTeamFlowBar(anonymousTeam);
  assertFlowCollapsed(true, true);
  viewportBar._flowHead.click();
  assertFlowCollapsed(false, true);
  sandbox.renderTeamFlowBar(viewportTask);
  assertFlowCollapsed(true, true);
  sandbox.renderTeamFlowBar(anonymousTeam);
  assertFlowCollapsed(false, true);

  delete sandbox.matchMedia;
  delete sandbox.innerWidth;
  sandbox.$ = prevDollar;
  sandbox.tasks = previousTasks;
  sandbox.selected = previousSelected;

  // Latest-turn duration totals include all completed instances but no invalid times or imported messages.
  for (const [ms, formatted] of [
    [undefined, ''], [NaN, ''], [Infinity, ''], [0, ''], [-1000, ''],
    [2999, '<0.1 分钟'], [3000, '0.1 分钟'], [30000, '0.5 分钟'], [120000, '2 分钟'], [972000, '16.2 分钟'],
  ]) assert.equal(sandbox.formatFlowMinutes(ms), formatted);
  const durationReply = (role_id, role_name, duration_ms, tokens, extra = {}) => ({
    role: 'assistant', turn_metrics: {duration_ms, tokens}, team_meta: {kind: 'role_reply', role_id, role_name, ...extra},
  });
  const durationTask = {...doneTask, session_id: 'team-duration-stats'};
  const durationMsgs = [
    durationReply('old', '上一轮', 600000, 9000),
    {role: 'user', text: '测量本轮耗时'},
    durationReply('lead', '主控架构师', 120000, 200),
    durationReply('coder', '编码工程师', 30000, 250, {instance_index: 1}),
    durationReply('coder', '编码工程师', 30000, 350, {instance_index: 2}),
    durationReply('beta', 'Beta', 60000, 500),
    durationReply('alpha', 'Alpha', undefined, 300, {turn_metrics: {duration_ms: 60000}}),
    durationReply('qa', '测试员', 2400, 0),
    durationReply('invalid', '非法耗时', 'bad', 0),
    durationReply('negative', '负耗时', -1000, 0),
    durationReply('imported', '历史消息', 60000, 100, {imported_baseline: true}),
  ];
  const timeModel = sandbox.buildTeamFlowModel(durationTask, durationMsgs);
  assert.equal(timeModel.totalDurationMs, 302400);
  assert.deepEqual(Array.from(timeModel.roleDurationStats, (stat) => [stat.role_id, stat.duration_ms, stat.hops]), [
    ['lead', 120000, 1], ['coder', 60000, 2], ['alpha', 60000, 1], ['beta', 60000, 1], ['qa', 2400, 1],
  ]);
  assert.equal(timeModel.roleDurationStats[1].share, (60000 / 302400) * 100);
  const timeNodes = timeModel.nodes.filter((node) => node.state === 'done');
  assert.match(timeNodes[1].title, /本棒耗时 0\.5 分钟（占 9\.9%）/);

  const timeBar = makeEl('section');
  sandbox.$ = (id) => id === 'team-flow-bar' ? timeBar : prevDollar(id);
  sandbox.serverMessages = durationMsgs;
  sandbox.renderTeamFlowBar(durationTask);
  expandFlowBar(timeBar);
  const durationChip = () => collectByClass(timeBar, 'is-duration')[0];
  assert.equal(durationChip().textContent, '共 5 分钟');
  assert.match(durationChip().title, /5\.04 分钟（5m2s）/);
  assert.equal(collectByClass(timeBar, 'team-flow-duration-bar').length, 1);
  const timeSegments = collectByClass(timeBar, 'team-flow-duration-seg');
  assert.equal(timeSegments.length, 5);
  assert.equal(timeSegments[1].style.width, '19.84%');
  const timeItems = collectByClass(timeBar, 'team-flow-duration-item');
  assert.match(collectText(timeItems[1]), /编码工程师.*1 分钟 \(19\.8%\).*×2/);
  assert.match(timeItems[1].title, /2 棒 · 1 分钟 · 1m \(19\.8%\)/);
  assert.match(collectText(timeItems[4]), /测试员.*<0\.1 分钟 \(0\.8%\)/);
  const timeTone = timeSegments[2].dataset.tone;
  assert.equal(timeTone, collectByClass(timeBar, 'team-flow-token-seg').find((el) => el.title.startsWith('Alpha')).dataset.tone);

  const previousSummary = timeBar._flowSummary.children[1];
  sandbox.renderTeamFlowBar({...durationTask, team: {...durationTask.team, revision_count: 1}});
  assert.equal(timeBar._flowSummary.children[1], previousSummary);
  sandbox.serverMessages = durationMsgs.map((message) => {
    if (message.team_meta?.role_id === 'lead') return {...message, turn_metrics: {duration_ms: 90000, tokens: 200}};
    if (message.team_meta?.instance_index === 2) return {...message, turn_metrics: {duration_ms: 60000, tokens: 350}};
    return message;
  });
  sandbox.renderTeamFlowBar(durationTask);
  assert.equal(durationChip().textContent, '共 5 分钟');
  assert.match(collectText(collectByClass(timeBar, 'team-flow-duration-item')[0]), /编码工程师.*1\.5 分钟 \(29\.8%\)/);

  sandbox.serverMessages = durationMsgs.map((message) => ({...message, turn_metrics: {...message.turn_metrics, tokens: 0}}));
  sandbox.renderTeamFlowBar(durationTask);
  assert.ok(!timeBar._flowSummary.hidden);
  assert.equal(collectByClass(timeBar, 'team-flow-token-bar').length, 0);
  assert.equal(collectByClass(timeBar, 'team-flow-duration-list').length, 1);
  assert.deepEqual(collectByClass(timeBar, 'team-flow-metric-label').map((el) => el.textContent), ['耗时']);
  sandbox.$ = prevDollar;

  // 9. Multi-computer team catalog isolation & forced refresh on computer switch / modal open
  let activeComp = 'mac-old';
  let compEpoch = '1:mac-old';
  const catalogByComp = {
    'mac-old': {
      presets: [{id: 'daily-dev', name: '日常开发', mode: 'dynamic', coordinator_role: 'lead', max_hops: 10, max_revisions: 2, max_role_cycles: 4, roles: [
        {id: 'lead', mention: 'lead', name: '主控架构师', host: 'antigravity', harness: 'auto', model: 'gemini-4-neon-xhigh', effort: 'xhigh', enabled: true},
      ]}],
      roles: [],
      host_hints: {},
    },
    'mac-work': {
      presets: [{id: 'daily-dev', name: '日常开发', mode: 'dynamic', coordinator_role: 'lead', max_hops: 20, max_revisions: 2, max_role_cycles: 6, roles: [
        {id: 'lead', mention: 'lead', name: '主控架构师', host: 'antigravity', harness: 'auto', model: 'gemini-4-neon-xhigh', effort: 'xhigh', enabled: true},
        {id: 'qa', mention: 'qa', name: 'App 测试员', host: 'codex', harness: 'cli', model: 'gpt-6.2-sol', effort: 'medium', enabled: true, optional: true},
      ]}],
      roles: [{id: 'qa', mention: 'qa', name: 'App 测试员', host: 'codex', harness: 'cli', model: 'gpt-6.2-sol', effort: 'medium'}],
      host_hints: {},
    },
  };
  const prevFetch = sandbox.fetch;
  sandbox.currentActiveComputerId = () => activeComp;
  sandbox.currentComputerEpoch = () => compEpoch;
  sandbox.isCurrentComputerEpoch = (e) => e === compEpoch;
  sandbox.fetch = async (url, opts) => {
    if (url === '/api/teams/catalog') {
      return {ok: true, _json: JSON.parse(JSON.stringify(catalogByComp[activeComp]))};
    }
    return prevFetch(url, opts);
  };

  // Load on mac-old first
  const catOld = await sandbox.loadTeamCatalog();
  assert.equal(catOld.presets[0].roles.length, 1);

  // Switch to mac-work: even calling loadTeamCatalog(false) MUST detect computer switch and load mac-work's catalog with @qa
  activeComp = 'mac-work';
  compEpoch = '2:mac-work';
  sandbox.resetTeamCatalogForActiveComputer();
  const catWork = await sandbox.loadTeamCatalog(false);
  assert.equal(catWork.presets[0].roles.length, 2, 'switching computers must load target computer catalog');
  assert.ok(catWork.presets[0].roles.some((r) => r.mention === 'qa'), 'mac-work catalog must include @qa');

  // Desktop Mac edits preset after iPad already loaded: openSessionTeamModal must force-refresh live catalog
  catalogByComp['mac-work'].presets[0].roles.push({
    id: 'reviewer', mention: 'reviewer', name: '代码审查官', host: 'antigravity', harness: 'app', model: 'gemini-4-neon-high', effort: 'high', enabled: false, optional: true,
  });
  sandbox.tasks = [{session_id: 'single-1', provider: 'antigravity', status: 'completed'}];
  sandbox.Option = function Option(text, value) { return {tagName: 'OPTION', textContent: text, value, selected: false}; };
  await sandbox.openSessionTeamModal('single-1');
  const modalText = collectText(sandbox.document.body);
  assert.match(modalText, /App 测试员/);
  assert.match(modalText, /代码审查官/);
  sandbox.closeSessionTeamModal();
  const draftTeam = {...catalogByComp['mac-work'].presets[0]};
  sandbox.draft = {host: 'team', team: draftTeam, teamCustomized: false};
  const draftEditor = sandbox.buildCompactTeamEditor(draftTeam, () => {});
  const draftRoute = findElement(draftEditor, (element) => element.dataset?.researchRouteEditor === '1');
  assert.ok(draftRoute);
  const draftMode = findElement(draftRoute, (element) => element.name === 'research-route-mode');
  draftMode.value = 'custom';
  draftMode.dispatch('change');
  const draftModel = findElement(draftRoute, (element) => element.name === 'research-route-model');
  draftModel.value = 'gemini-4-neon-medium';
  draftModel.dispatch('input');
  assert.equal(sandbox.draft.teamCustomized, true);
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox.draft.team.research_route)), {
    mode: 'custom', host: 'antigravity', harness: 'auto', model: 'gemini-4-neon-medium', effort: 'medium',
  });
  sandbox.draft = null;
  sandbox.tasks = [{session_id: 'existing-team', provider: 'antigravity', status: 'completed', is_team_root: true,
    team: {enabled: true, ...catalogByComp['mac-work'].presets[0], research_route: draftTeam.research_route,
      final_gate: {enabled: true, host: 'claude', harness: 'cli', model: 'opus', effort: 'high', max_rejections: 3}}}];
  await sandbox.openSessionTeamModal('existing-team');
  assert.ok(collectButtons(sandbox.document.body.children.at(-1))
    .find(button => button.textContent === '退出多 Agent 模式'), 'an idle container can leave team mode');
  const editor = findElement(sandbox.document.body.children.at(-1), (element) => element.className === 'tm-final-gate-editor');
  assert.ok(editor);
  assert.equal(sandbox.defaultFinalGate().effort, 'low');
  assert.equal(sandbox.defaultFinalGate().max_rejections, 1);
  const effortField = findElement(editor, (element) => element.name === 'final-gate-effort');
  assert.deepEqual(
    effortField.children.map((opt) => [opt.value, opt.textContent]),
    [['low', '低（推荐）'], ['medium', '中'], ['high', '高'], ['xhigh', '超高']],
  );
  const gateHint = findElement(editor, (element) => element.className === 'tm-static-hint');
  assert.equal(
    gateHint.textContent,
    '主控结单前，以独立只读命令行核对核心需求是否漏做及终态结果是否达标。仅实质缺口触发自动返修；纯口径或人工前置提醒直接放行并附在回复下方。',
  );
  const modelField = findElement(editor, (element) => element.name === 'final-gate-model');
  assert.equal(modelField.value, 'opus');
  modelField.value = 'sonnet';
  modelField.dispatch('input');
  const gateToggle = findElement(editor, (element) => element.name === 'final-gate-enabled');
  gateToggle.checked = false;
  gateToggle.dispatch('change');
  assert.equal(modelField.disabled, true);
  const sessionRoute = findElement(sandbox.document.body.children.at(-1),
    (element) => element.dataset?.researchRouteEditor === '1');
  const hostField = findElement(sessionRoute, (element) => element.name === 'research-route-host');
  assert.equal(hostField.value, 'antigravity');
  hostField.value = 'codex';
  hostField.dispatch('change');
  const save = collectButtons(sandbox.document.body.children.at(-1)).find((button) => button.textContent === '保存编队变更');
  save.click();
  const saveRequest = fetchCalls.find((entry) => entry.url === '/api/sessions/existing-team/team');
  assert.equal(saveRequest.opts.body.action, 'update');
  assert.deepEqual(saveRequest.opts.body.team.final_gate, {enabled: false, host: 'claude',
    harness: 'cli', model: 'sonnet', effort: 'high', max_rejections: 3});
  assert.deepEqual(saveRequest.opts.body.team.research_route, {...draftTeam.research_route, host: 'codex'});
  await sandbox.openSessionTeamModal('existing-team');
  sandbox.selected = 'existing-team';
  const exit = collectButtons(sandbox.document.body.children.at(-1))
    .find(button => button.textContent === '退出多 Agent 模式');
  await exit.click();
  assert.deepEqual(fetchCalls.find((entry) => entry.opts.body?.action === 'disable').opts.body, {action: 'disable'});
  assert.equal(sandbox.fullReload, true);
  sandbox.fetch = prevFetch;

  // Stage 3 checklist and gate rendering through the normal flow-bar entry point.
  const detail = makeEl('section');
  const conv = makeEl('section');
  conv.id = 'conversation';
  conv.parentElement = detail;
  detail.append(conv);
  detail.insertBefore = (element, before) => {
    assert.ok(detail.children.includes(before));
    detail.children.splice(detail.children.indexOf(before), 0, element);
  };
  const messages = makeEl('div');
  const gateCard = makeEl('div');
  gateCard.dataset.scrollKey = 'server-1';
  let jumped = null;
  gateCard.scrollIntoView = (option) => { jumped = option; };
  messages.append(gateCard);
  sandbox.$ = (id) => id === 'messages' ? messages : detail.children.find((element) => element.id === id);
  const checklistTask = {...doneTask, session_id: 'checklist-1', goal_ledger: {epoch: 1, ledger_version: 1, items: [
    {item_key: 'pass', status: 'passed', text: '服务器启动', evidence: '探针 HTTP 200', source: 'lead'},
    {item_key: 'fail', status: 'failed', text: '并发压测', evidence: '<b>未达到阈值</b>', source: 'user'},
    {item_key: 'pending', status: 'pending', text: '移动端截图', source: 'user'},
    {item_key: 'waived', status: 'waived', text: '附加场景', source: 'user'},
  ].map(item => ({...item, kind: 'north_star'}))}, team: {...doneTask.team}};
  sandbox.tasks = [checklistTask];
  sandbox.selected = checklistTask.session_id;
  sandbox.serverMessages = [{role: 'user', text: '验收'}];
  sandbox.renderTeamFlowBar(checklistTask);
  expandFlowBar(sandbox.$('team-flow-bar'));
  const checklist = sandbox.$('team-acceptance-bar');
  assert.deepEqual(detail.children.map((element) => element.id), ['team-flow-bar', 'team-acceptance-bar', 'conversation']);
  assert.equal(checklist._acceptanceToggle['aria-expanded'], 'false');
  assert.match(collectText(checklist), /1\/4 总目标达标.*1 未达标.*1 待实测/);
  assert.ok(findElement(checklist, (element) => element.className === 'team-acceptance-count is-fail'));
  checklist._acceptanceToggle.click();
  assert.equal(checklist._acceptanceToggle['aria-expanded'], 'true');
  assert.match(collectText(checklist), /自动.*服务器启动.*探针 HTTP 200/);
  assert.match(collectText(checklist), /<b>未达到阈值<\/b>/);
  assert.ok(!findElement(checklist, (element) => element.tagName === 'B'));
  const scoped = (id) => findElement(checklist, (element) => element.dataset?.acceptanceFocus === id);
  const submitFor = (field) => findElement(checklist, (element) => element.tagName === 'FORM' && element.children.includes(field));
  let finishAdd;
  let nextError = '';
  const actions = [];
  sandbox.fetch = async (url, options) => {
    assert.equal(url, '/api/sessions/checklist-1/goals');
    const payload = JSON.parse(options.body);
    actions.push(payload);
    if (nextError) {
      const error = nextError;
      nextError = '';
      return {ok: false, _json: {error}};
    }
    const rows = checklistTask.goal_ledger.items.map((item) => ({...item}));
    if (payload.action === 'add') {
      await new Promise((resolve) => { finishAdd = resolve; });
      rows.push({item_key: 'new', kind: payload.kind, status: 'pending', text: payload.text, source: 'user'});
    } else {
      const item = rows.find((row) => row.item_key === payload.item_key);
      if (payload.action === 'waive') Object.assign(item, {status: 'waived', evidence: payload.reason});
      if (payload.action === 'reopen') Object.assign(item, {status: 'pending', evidence: ''});
      if (payload.action === 'delete') rows.splice(rows.indexOf(item), 1);
    }
    return {ok: true, _json: {ok: true, goal_ledger: {...checklistTask.goal_ledger, ledger_version: checklistTask.goal_ledger.ledger_version + 1, items: rows}, team: checklistTask.team}};
  };
  const textInput = scoped('add-input');
  textInput.value = '验证续写';
  textInput.dispatch('input');
  const addForm = submitFor(textInput);
  const addRequest = addForm.dispatch('submit');
  assert.equal(scoped('add').disabled, true);
  await addForm.dispatch('submit');
  assert.equal(actions.length, 1, '重复提交必须被禁用');
  finishAdd();
  await addRequest;
  assert.equal(sandbox.tasks[0], checklistTask);
  assert.equal(checklistTask.goal_ledger.items.at(-1).text, '验证续写');
  assert.match(collectText(checklist), /1\/5 总目标达标.*2 待实测.*验证续写/);
  assert.equal(scoped('add-input').value, '');

  scoped('waive-fail').click();
  const reasonInput = scoped('waive-input-fail');
  reasonInput.value = '用户确认延后';
  reasonInput.dispatch('input');
  await submitFor(reasonInput).dispatch('submit');
  assert.deepEqual(actions.at(-1), {action: 'waive', item_key: 'fail', reason: '用户确认延后'});
  assert.match(collectText(checklist), /已豁免.*用户确认延后/);
  scoped('waive-pending').click();
  await submitFor(scoped('waive-input-pending')).dispatch('submit');
  assert.equal(actions.at(-1).reason, '');
  nextError = '请求未授权';
  await scoped('reopen-pass').click();
  assert.equal(findElement(checklist, (el) => el.role === 'alert').textContent, '请求未授权');
  await scoped('reopen-pass').click();
  assert.equal(checklistTask.goal_ledger.items.find((row) => row.item_key === 'pass').status, 'pending');
  await scoped('delete-new').click();
  assert.equal(checklistTask.goal_ledger.items.some((row) => row.item_key === 'new'), false);
  sandbox.renderTeamFlowBar({...doneTask, session_id: 'other-checklist'});
  assert.equal(checklist._acceptanceToggle['aria-expanded'], 'false');
  assert.equal(checklist._acceptancePanel, null);
  sandbox.renderTeamFlowBar(checklistTask);
  assert.equal(checklist._acceptanceToggle['aria-expanded'], 'true');
  sandbox.Tatai.shareGuest = {active: true, share: {mode: 'view'}};
  sandbox.renderTeamFlowBar(checklistTask);
  assert.doesNotMatch(collectText(checklist), /输入目标条目|编辑|重开|删除|新主题归档/);
  assert.match(collectText(checklist), /用户确认延后/);
  delete sandbox.Tatai.shareGuest;
  sandbox.renderTeamFlowBar({session_id: 'single-no-checklist'});
  assert.equal(checklist.hidden, true);

  // A legacy snapshot reaches the selected view before the fresh session list.
  const legacyTask = {
    session_id: 'legacy-cache', status: 'completed',
    team: {enabled: true, status: 'idle', roles: [{id: 'lead', name: '主控架构师'}]},
  };
  const mentionBar = makeEl('div');
  const detailLookup = sandbox.$;
  sandbox.$ = (id) => id === 'team-mention-menu' ? mentionBar : detailLookup(id) || elsById[id];
  sandbox.tasks = [legacyTask];
  sandbox.selected = legacyTask.session_id;
  sandbox.tasksHydratedFromCache = true;
  const legacySummary = sandbox.teamStateSummaryText(legacyTask);
  assert.match(legacySummary, /协同编队/);
  assert.doesNotMatch(legacySummary, /undefined|智能主控|顺序流水线/);
  sandbox.renderTeamMentionBar(legacyTask);
  assert.match(collectText(mentionBar), /@lead 主控架构师/);
  assert.doesNotMatch(collectText(mentionBar), /undefined/);
  assert.match(sandbox.buildTeamFlowModel(legacyTask, []).nodes.at(-1).title, /主控架构师 \(@lead\)/);
  promptEl.value = '@lea';
  promptEl.selectionStart = promptEl.selectionEnd = promptEl.value.length;
  sandbox.updateTeamMentionPopover();
  assert.match(collectText(pop), /@lead 主控架构师/);
  collectButtons(pop)[0].click();
  assert.equal(promptEl.value, '@lead ');
  sandbox.insertTeamMentionAtCursor({name: '无标识角色'});
  assert.equal(promptEl.value, '@lead ');

  const syncedTask = {
    ...legacyTask,
    goal_ledger: {epoch: 1, ledger_version: 1, slim: true, counts: {north_star_open: 1}},
  };
  sandbox.tasks = [syncedTask];
  let finishGoalLoad;
  sandbox.fetch = (url, options) => {
    assert.equal(url, '/api/sessions/legacy-cache/goals');
    assert.equal(options.cache, 'no-store');
    return new Promise(resolve => { finishGoalLoad = resolve; });
  };
  sandbox.renderTeamFlowBar(syncedTask);
  checklist._acceptanceToggle.click();
  assert.match(collectText(checklist), /同步中…/);
  assert.doesNotMatch(collectText(checklist), /暂无目标条目/);
  assert.equal(checklist._acceptancePanel['aria-busy'], 'true');
  finishGoalLoad({ok: true, _json: {ok: true, goal_ledger: {
    ...syncedTask.goal_ledger, slim: false,
    items: [{kind: 'north_star', item_key: 'server', status: 'pending', text: '服务器启动'}],
  }}});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(checklist._acceptancePanel['aria-busy'], 'false');
  assert.match(collectText(checklist), /服务器启动/);
  assert.doesNotMatch(collectText(checklist), /同步中…|暂无目标条目/);
  sandbox.tasksHydratedFromCache = false;
  sandbox.$ = detailLookup;

  const gateStates = {
    running: '终验核对中', pass: '终验已通过', reject: '终验打回 1/2 返修中',
    fuse_warning: '终验熔断 · 待裁决', accepted: '已人工采纳', error: '终验暂不可用',
  };
  for (const [state, label] of Object.entries(gateStates)) {
    const gateInfo = {status: state, host: 'codex', model: 'gpt-6.2-sol', effort: 'xhigh', round: 1, max_rejections: 2};
    checklistTask.team.final_gate_state = gateInfo;
    checklistTask.team.status = ['running', 'reject'].includes(state) ? 'running' : 'idle';
    checklistTask.status = checklistTask.team.status === 'running' ? 'running' : 'completed';
    const event = {role: 'assistant', team_meta: {kind: 'gate', gate_verdict: state.toUpperCase(), ...gateInfo}};
    sandbox.serverMessages = state === 'running' ? [{role: 'user', text: '验收'}] : [{role: 'user', text: '验收'}, event];
    const flowModel = sandbox.buildTeamFlowModel(checklistTask, sandbox.serverMessages);
    const gateIndex = flowModel.nodes.findIndex((node) => node.role_id === '__final_gate__');
    const standbyIndex = flowModel.nodes.findIndex((node) => node.type === 'divider' && node.label === '待命');
    assert.ok(gateIndex >= 0 && standbyIndex > gateIndex, '终验门禁位于待命分隔符前');
    assert.equal(flowModel.nodes[gateIndex].gateStatus, state);
    sandbox.renderTeamFlowBar(checklistTask);
    const flow = sandbox.$('team-flow-bar');
    const chip = collectByClass(flow, 'team-flow-gate-chip').at(0);
    const gateNode = collectByClass(flow, 'team-flow-gate-node').at(0);
    assert.ok(chip.textContent.startsWith(label), state);
    assert.equal(gateNode.tagName, state === 'running' ? 'DIV' : 'BUTTON');
    if (state === 'error') {
      assert.equal(flowModel.headline, '本轮报告已送达');
      const headText = collectText(flow._flowHead);
      assert.equal((headText.match(/终验暂不可用/g) || []).length, 1);
      assert.doesNotMatch(collectText(flow), /终验门禁暂不可用/);
    }
    if (state === 'fuse_warning') {
      assert.equal(flowModel.headline, '本轮已暂停 · 待人工裁决');
    }
    if (state === 'pass') {
      assert.equal(flowModel.headline, '本轮协同已完成');
      gateNode.click();
      assert.equal(jumped.block, 'center');
      assert.ok(gateCard.classList.contains('team-gate-highlight'));
      assert.match(sandbox.teamStateSummaryText(checklistTask), /终验已通过/);
      const eventOnly = {...checklistTask, team: {...checklistTask.team, final_gate_state: null}};
      assert.equal(sandbox.buildTeamFlowModel(eventOnly, sandbox.serverMessages).gate.status, 'pass');
    }
    if (state === 'reject') {
      assert.equal(sandbox.taskStatusLabel(checklistTask), '终验打回返修');
      assert.match(sandbox.teamStateSummaryText(checklistTask), /终验第 1\/2 次打回返修中/);
    }
    if (state === 'accepted') {
      assert.equal(flowModel.headline, '本轮协同已完成');
      assert.equal(flowModel.tone, 'done');
      assert.equal(flowModel.nodes[gateIndex].state, 'done');
      assert.equal(collectByClass(gateNode, 'team-flow-node-mark')[0].textContent, '✓');
      assert.equal(sandbox.teamStateSummaryText(checklistTask), '本轮协同已完成 · 已人工采纳结果');
    }
  }

  {
    const {fetch, $, showTask, refresh, tasks, selected, serverMessages} = sandbox;
    const card = makeEl('div');
    card.id = 'composer-card';
    const form = makeEl('form');
    form.id = 'form';
    card.append(form);
    const inner = makeEl('div');
    inner.className = 'composer-inner';
    inner.append(card);
    const detailId = makeEl('div');
    card.closest = (selector) => selector === '.composer-inner' ? inner : null;
    inner.insertBefore = (element, before) => inner.children.splice(inner.children.indexOf(before), 0, element);
    sandbox.$ = (id) => id === 'detail-id' ? detailId : findElement(inner, (el) => el.id === id) || $(id);

    const gate = {status: 'fuse_warning', round: 3, stagnation_stop_loss: true,
      summary: '原始回执共 8 条，省略 2 条。移动端缺少实测。',
      hard_issues: ['安卓', '平板', '窄屏', '深色', '弱网', '重连', '并发'].map((name) => (
        {item_text: name, reason: '<b>缺少截图</b>', category: 'unmet_criterion', action_required: 'needs_execution'})),
    };
    const fuseError = '终验门禁熔断，待人工裁决。移动端缺少实测。';
    const rulingTask = {...fuseTask, provider: 'codex', last_error: fuseError, team: {...fuseTask.team, final_gate_state: gate}};
    const originalTeam = rulingTask.team;
    sandbox.tasks = [rulingTask];
    sandbox.selected = rulingTask.session_id;
    sandbox.serverMessages = [{role: 'user', text: '验收'}, {role: 'assistant', team_meta: {...gate, kind: 'gate', gate_verdict: 'FUSE_WARNING'}}];
    sandbox.showTask = () => sandbox.renderTeamGateRulingBar(rulingTask);
    sandbox.renderTeamGateRulingBar(rulingTask);
    const bar = sandbox.$('team-gate-ruling-bar');
    assert.deepEqual(inner.children, [bar, card]);
    assert.equal(bar.hidden, false);
    assert.equal(bar.role, 'region');
    assert.match(collectText(bar), /终验门禁熔断 · 待人工裁决.*止损熔断.*移动端缺少实测.*安卓：<b>缺少截图<\/b>.*等共 7 项/);
    assert.doesNotMatch(collectText(bar), /原始回执共|弱网/);
    assert.equal(collectByClass(bar, 'team-gate-ruling-issue').length, 3);
    assert.equal(findElement(bar, (el) => el.tagName === 'B'), undefined);
    const cachedGate = sandbox.slimTaskForCache(rulingTask).team.final_gate_state;
    assert.equal(cachedGate.hard_issues.length, 6);
    assert.equal(cachedGate.hard_issue_count, 7);
    assert.equal(cachedGate.summary, gate.summary);
    assert.equal(cachedGate.stagnation_stop_loss, true);
    assert.equal(cachedGate.hard_issues[0].action_required, 'needs_execution');

    const fuseCard = sandbox.renderGateCard(sandbox.serverMessages[1].team_meta);
    let fuseScroll = null;
    fuseCard.scrollIntoView = (opts) => { fuseScroll = opts; };
    messages.querySelectorAll = (selector) => selector === '.team-gate-card.is-fuse' ? [gateCard, fuseCard] : [];
    collectByClass(bar, 'team-gate-ruling-locate')[0].click();
    assert.equal(fuseScroll.behavior, 'smooth');
    assert.ok(fuseCard.classList.contains('team-gate-highlight'));
    assert.ok(!gateCard.classList.contains('team-gate-highlight'));
    delete messages.querySelectorAll;
    jumped = null;
    collectByClass(bar, 'team-gate-ruling-locate')[0].click();
    assert.equal(jumped.block, 'center');
    clearTimeout(messages._teamGateHighlightTimer);

    const sent = [];
    let refreshes = 0;
    let messagesRefreshed = 0;
    let listRenders = 0;
    sandbox.refresh = () => { refreshes++; };
    sandbox.refreshMessages = () => { messagesRefreshed++; };
    sandbox.renderList = () => { listRenders++; };
    let resolveRequest;
    sandbox.fetch = (url, opts) => {
      assert.equal(url, '/api/sessions/team-1/team');
      sent.push(JSON.parse(opts.body));
      return new Promise((resolve) => { resolveRequest = resolve; });
    };
    const action = (name) => findElement(bar, (el) => el.dataset?.gateAction === name);
    const accept = action('accept');
    const rework = action('rework');
    const failed = accept.click();
    assert.equal(bar.hidden, true);
    assert.equal(sandbox.taskStatusLabel(rulingTask), '已完成');
    assert.equal(sandbox.teamGateNeedsRuling(rulingTask), false);
    assert.equal(rulingTask.last_error, undefined);
    assert.equal(listRenders, 1);
    assert.equal(accept.disabled, true);
    assert.equal(rework.disabled, true);
    rework.click();
    assert.equal(sent.length, 1);
    resolveRequest({ok: false, _json: {error: '终验状态已变化，请刷新后重试'}});
    await failed;
    assert.equal(bar.hidden, false);
    assert.equal(rulingTask.team, originalTeam);
    assert.equal(rulingTask.last_error, fuseError);
    assert.equal(sandbox.taskStatusLabel(rulingTask), '终验待裁决');
    const error = collectByClass(bar, 'team-gate-ruling-error')[0];
    assert.equal(error.hidden, false);
    assert.match(error.textContent, /终验状态已变化/);
    assert.equal(action('accept').disabled, false);
    const accepting = action('accept').click();
    const accepted = {...gate, status: 'accepted', accepted_at: 1760000000};
    resolveRequest({ok: true, _json: {team: {...rulingTask.team, final_gate_state: accepted}}});
    await accepting;
    assert.equal(rulingTask.team.final_gate_state.status, 'accepted');
    assert.equal(sandbox.slimTaskForCache(rulingTask).team.final_gate_state.accepted_at, 1760000000);
    assert.equal(bar.hidden, true);
    assert.equal(sandbox.taskStatusLabel(rulingTask), '已完成');
    assert.equal(sandbox.teamGateNeedsRuling(rulingTask), false);
    const acceptedRow = sandbox.taskRow(rulingTask);
    assert.ok(!findElement(acceptedRow, (el) => el.className.includes('approval') || el.className === 'ask-dot'));
    const acceptedCard = sandbox.renderGateCard({gate_verdict: 'ACCEPTED', round: 3, summary: '已解除待裁决状态'});
    assert.equal(acceptedCard.className, 'team-gate-card is-accepted');
    assert.match(collectText(acceptedCard), /已人工采纳当前结果.*第 3 轮.*已解除待裁决状态/);
    assert.equal(messagesRefreshed, 1);
    assert.equal(listRenders, 4);

    sandbox.applyPendingTeamGateRulings([rulingTask]); // The list confirms acceptance.
    const nextGate = {...gate, round: 4};
    rulingTask.team.final_gate_state = nextGate;
    sandbox.renderTeamGateRulingBar(rulingTask);
    const reworking = action('rework').click();
    assert.equal(bar.hidden, true);
    assert.equal(rulingTask.status, 'running');
    assert.equal(rulingTask.team.final_gate_state, null);
    assert.equal(sandbox.teamGateNeedsRuling(rulingTask), false);
    resolveRequest({ok: true, _json: {team: {...rulingTask.team, status: 'running', active_role_id: null, final_gate_state: null}}});
    await reworking;
    assert.deepEqual(sent, [{action: 'gate_accept', gate_round: 3}, {action: 'gate_accept', gate_round: 3}, {action: 'gate_rework', gate_round: 4}]);
    assert.equal(rulingTask.status, 'running');
    assert.equal(bar.hidden, true);
    assert.equal(refreshes, 1);
    assert.equal(sandbox.buildTeamFlowModel(rulingTask, sandbox.serverMessages).gate, null);

    rulingTask.team = {...rulingTask.team, status: 'idle', final_gate_state: gate};
    sandbox.renderTeamGateRulingBar(rulingTask);
    sandbox.renderShareGuestComposer(rulingTask);
    assert.equal(bar.hidden, true);
    sandbox.isShareGuest = () => true;
    sandbox.renderTeamGateRulingBar(rulingTask);
    assert.equal(bar.hidden, true);
    delete sandbox.isShareGuest;
    sandbox.renderTeamGateRulingBar(rulingTask);
    sandbox.renderTeamGateRulingBar(null);
    assert.equal(bar.hidden, true);
    vm.runInContext('pendingTeamGateRulings.clear()', sandbox);
    delete sandbox.refreshMessages;
    delete sandbox.renderList;
    Object.assign(sandbox, {fetch, $, showTask, refresh, tasks, selected, serverMessages});
  }

  for (const [effort, label] of Object.entries({minimal: '极简', low: '低', medium: '中', high: '高', xhigh: '超高', max: '极高'})) {
    const handoff = sandbox.renderTeamEventCard({team_meta: {kind: 'handoff', effort_override: effort, effective_effort: effort}}, 'team-1');
    assert.equal(collectByClass(handoff, 'msg-team-effort-tag')[0].textContent, '本单深度：' + label);
    const replyHead = makeEl();
    sandbox.decorateTeamAssistantHead(replyHead, makeEl(), {team_meta: {kind: 'role_reply', effort_override: effort, effective_effort: effort}}, false);
    assert.equal(collectByClass(replyHead, 'msg-team-effort-tag')[0].textContent, '本单深度：' + label);
  }
  const acceptanceSource = teamsSrc.slice(teamsSrc.indexOf('const teamAcceptanceBySession'), teamsSrc.indexOf('function renderTeamFlowBar'));
  assert.doesNotMatch(acceptanceSource, /innerHTML|outerHTML|insertAdjacentHTML|\.style\b|setAttribute\(['"]style|window\.prompt/);
  const styleSource = fs.readFileSync(path.join(root, 'web/src/styles/teams.css'), 'utf8');
  assert.match(styleSource, /\.tm-role-card\[data-tone="#1e3a8a"\]\{border-left-color:#1e3a8a\}/i);
  assert.match(styleSource, /\.msg-team-role-pill\[data-tone="#1e3a8a"\]\{[^}]*;color:#1e3a8a\}/i);
  assert.match(styleSource, /\.team-flow-parallel-pill\[data-tone="#1e3a8a"\]\{[^}]*;color:#1e3a8a\}/i);
  assert.match(styleSource, /\.team-flow-token-summary \[data-tone="#1e3a8a"\]\{--flow-color:#1e3a8a\}/i);
  assert.match(styleSource, /@media \(max-width: 760px\)[\s\S]*?team-acceptance-input,\.team-acceptance-select\{font-size:16px\}/);
  const handoffCard = sandbox.renderTeamEventCard({team_meta: {
    kind: 'handoff', from_host: 'antigravity', from_role: '主控架构师', from_mention: 'lead',
    to_host: 'codex', to_role: '编码工程师', to_mention: 'coder',
  }}, 'team-1');
  const [fromParty, handoffArrow, toParty] = handoffCard.children[0].children;
  assert.equal(handoffArrow.className, 'team-handoff-arrow');
  for (const [party, title] of [[fromParty, '主控架构师 (@lead)'], [toParty, '编码工程师 (@coder)']]) {
    assert.equal(party.className, 'team-handoff-party');
    assert.equal(party.children.length, 2);
    assert.equal(party.children[1].textContent, title);
  }
  assert.match(styleSource, /\.team-handoff-party\{display:inline-flex;[^}]*min-width:0;max-width:100%/);

  // Wave 2 (1): Parallel `active_roles` summary, flow diagram, role pills, `并行 ×N` handoff badge, & message-cache
  const parallelTask = {
    session_id: 'team-parallel',
    provider: 'antigravity',
    status: 'running',
    team: {
      enabled: true,
      name: '并行协作组',
      mode: 'dynamic',
      status: 'running',
      active_role_id: 'reviewer',
      active_role_name: '代码审查官',
      active_role_host: 'codex',
      active_roles: [
        {role_id: 'reviewer', role_name: '代码审查官', mention: 'reviewer', color: '#7c3aed', host: 'codex', harness: 'cli', worker_sid: 'w-rev', brief: '审查安全边界'},
        {role_id: 'ops', role_name: '运维巡检', mention: 'ops', color: '#059669', host: 'claude', harness: 'cli', worker_sid: 'w-ops', brief: '检查服务日志'},
        {role_id: 'qa', role_name: 'App 测试员', mention: 'qa', color: '#ea580c', host: 'codex', harness: 'app', worker_sid: 'w-qa', brief: '验证移动端页面'},
      ],
      roles: [
        {id: 'lead', mention: 'lead', name: '主控架构师', host: 'antigravity', color: '#2563eb', enabled: true, can_delegate: true},
        {id: 'reviewer', mention: 'reviewer', name: '代码审查官', host: 'codex', color: '#7c3aed', enabled: true},
        {id: 'ops', mention: 'ops', name: '运维巡检', host: 'claude', color: '#059669', enabled: true},
        {id: 'qa', mention: 'qa', name: 'App 测试员', host: 'codex', color: '#ea580c', enabled: true},
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'antigravity', color: '#0284c7', enabled: true},
      ],
    },
  };
  assert.equal(sandbox.teamStateSummaryText(parallelTask), '并行执行中（3 个角色）：@reviewer · @ops · @qa');
  const parallelFlowModel = sandbox.buildTeamFlowModel(parallelTask, [
    {role: 'user', text: '并发排查'},
    {role: 'assistant', text: '并行派单', team_meta: {kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead', host: 'antigravity'}},
  ]);
  assert.equal(parallelFlowModel.headline, '并行执行中（3 个角色）：@reviewer · @ops · @qa');
  assert.equal(parallelFlowModel.progressText, '3 角色并行');
  assert.equal(parallelFlowModel.activeRoles.length, 3);
  const pActiveNodes = parallelFlowModel.nodes.filter((n) => n.type === 'node' && n.state === 'active');
  assert.deepEqual([...pActiveNodes.map((n) => n.mention)], ['reviewer', 'ops', 'qa']);
  const pStandbyNodes = parallelFlowModel.nodes.filter((n) => n.type === 'node' && n.state === 'standby');
  assert.deepEqual([...pStandbyNodes.map((n) => n.mention)], ['coder']);
  const parallelArrows = parallelFlowModel.nodes.filter((n) => n.type === 'arrow' && n.parallel);
  assert.equal(parallelArrows.length, 2);

  const pFlowBar = makeEl('section');
  pFlowBar.id = 'team-flow-bar';
  const prevDollarP = sandbox.$;
  sandbox.$ = (id) => (id === 'team-flow-bar' ? pFlowBar : prevDollarP(id));
  sandbox.serverMessages = [{role: 'user', text: '并发排查'}];
  sandbox.renderTeamFlowBar(parallelTask);
  expandFlowBar(pFlowBar);
  sandbox.$ = prevDollarP;
  assert.match(collectText(pFlowBar), /并行执行中（3 个角色）/);
  const pPills = collectByClass(pFlowBar, 'team-flow-parallel-pill');
  assert.equal(pPills.length, 3);
  assert.deepEqual(pPills.map((p) => p.dataset.tone), ['#7c3aed', '#059669', '#ea580c']);
  assert.match(collectText(pPills[0]), /代码审查官 @reviewer/);
  assert.match(collectText(pPills[1]), /运维巡检 @ops/);
  assert.match(collectText(pPills[2]), /App 测试员 @qa/);
  assert.equal(collectByClass(pFlowBar, 'team-flow-arrow').filter((a) => String(a.className).includes('is-parallel')).length, 2);

  const parallelHandoff = sandbox.renderTeamEventCard({
    team_meta: {
      kind: 'handoff',
      from_host: 'antigravity', from_role: '主控架构师', from_mention: 'lead',
      to_host: 'codex', to_role: '代码审查官', to_mention: 'reviewer',
      parallel_batch_id: 'batch-99',
      parallel_size: 3,
      effort_override: 'medium',
      effective_effort: 'medium',
    },
  }, 'team-parallel');
  const pTag = collectByClass(parallelHandoff, 'msg-team-parallel-tag')[0];
  assert.ok(pTag);
  assert.equal(pTag.textContent, '并行 ×3');
  assert.match(pTag.title, /batch-99/);
  assert.equal(collectByClass(parallelHandoff, 'msg-team-effort-tag')[0].textContent, '本单深度：中');
  const singleHandoff = sandbox.renderTeamEventCard({
    team_meta: {kind: 'handoff', parallel_size: 1},
  }, 'team-parallel');
  assert.equal(collectByClass(singleHandoff, 'msg-team-parallel-tag').length, 0);

  // A single-agent goal card supports human prerequisites and remains read-only for guests.
  const humanChecklistTask = {
    ...doneTask,
    session_id: 'checklist-human',
    team: null,
    goal_ledger: {
      epoch: 1,
      ledger_version: 1,
      items: [
        {item_key: 'unlock', status: 'pending', text: '需先解锁实体手机并连接调试', source: 'lead', requires_human: true},
        {item_key: 'auto', status: 'passed', text: '自动化单测通过', source: 'user', requires_human: false},
      ].map(item => ({...item, kind: 'north_star'})),
    },
  };
  sandbox.$ = (id) => (id === 'messages' ? messages : detail.children.find((element) => element.id === id));
  sandbox.tasks = [humanChecklistTask];
  sandbox.selected = humanChecklistTask.session_id;
  sandbox.serverMessages = [{role: 'user', text: '验收'}];
  sandbox.renderTeamFlowBar(humanChecklistTask);
  const humanChecklist = sandbox.$('team-acceptance-bar');
  humanChecklist._acceptanceToggle.click();
  const humanBadges = collectByClass(humanChecklist, 'team-acceptance-badge');
  const humanOnlyBadges = humanBadges.filter((b) => String(b.className).includes('is-human'));
  assert.equal(humanOnlyBadges.length, 1);
  assert.equal(humanOnlyBadges[0].textContent, '需人工前置');

  const humanActions = [];
  sandbox.fetch = async (url, options) => {
    assert.equal(url, '/api/sessions/checklist-human/goals');
    const payload = JSON.parse(options.body);
    humanActions.push(payload);
    const rows = humanChecklistTask.goal_ledger.items.map((item) => ({...item}));
    if (payload.action === 'add') {
      rows.push({
        item_key: 'added-' + rows.length,
        kind: payload.kind,
        status: 'pending',
        text: payload.text,
        source: 'user',
        requires_human: Boolean(payload.requires_human),
      });
    }
    return {ok: true, _json: {ok: true, goal_ledger: {...humanChecklistTask.goal_ledger, ledger_version: humanChecklistTask.goal_ledger.ledger_version + 1, items: rows}, team: null}};
  };
  const humanToggleCb = findElement(humanChecklist, (el) => el.dataset?.acceptanceFocus === 'add-human');
  const humanTextIn = findElement(humanChecklist, (el) => el.dataset?.acceptanceFocus === 'add-input');
  assert.ok(humanToggleCb && humanToggleCb.checked === false);
  humanToggleCb.checked = true;
  humanToggleCb.dispatch('change');
  humanTextIn.value = '人工扫码登录测试账号';
  humanTextIn.dispatch('input');
  const humanForm = findElement(humanChecklist, (el) => el.tagName === 'FORM' && el.children.includes(humanTextIn));
  await humanForm.dispatch('submit');
  assert.deepEqual(JSON.parse(JSON.stringify(humanActions.at(-1))), {
    action: 'add',
    text: '人工扫码登录测试账号',
    kind: 'north_star',
    requires_human: true,
  });
  assert.equal(findElement(humanChecklist, (el) => el.dataset?.acceptanceFocus === 'add-human').checked, false);
  assert.equal(collectByClass(humanChecklist, 'team-acceptance-badge').filter((b) => String(b.className).includes('is-human')).length, 2);

  // Unchecked add sends requires_human: false
  const plainTextIn = findElement(humanChecklist, (el) => el.dataset?.acceptanceFocus === 'add-input');
  plainTextIn.value = '常规自动化检查';
  plainTextIn.dispatch('input');
  await findElement(humanChecklist, (el) => el.tagName === 'FORM' && el.children.includes(plainTextIn)).dispatch('submit');
  assert.deepEqual(JSON.parse(JSON.stringify(humanActions.at(-1))), {
    action: 'add',
    text: '常规自动化检查',
    kind: 'north_star',
    requires_human: false,
  });

  // Share guest remains read-only: human badge visible on items, add bar & human toggle hidden
  sandbox.Tatai.shareGuest = {active: true, share: {mode: 'view'}};
  sandbox.renderTeamFlowBar(humanChecklistTask);
  assert.equal(findElement(humanChecklist, (el) => el.dataset?.acceptanceFocus === 'add-human'), undefined);
  assert.equal(findElement(humanChecklist, (el) => el.dataset?.acceptanceFocus === 'add-input'), undefined);
  assert.equal(collectByClass(humanChecklist, 'team-acceptance-badge').filter((b) => String(b.className).includes('is-human')).length, 2);
  delete sandbox.Tatai.shareGuest;
  const archiveTask = {...humanChecklistTask, session_id: 'single-archive'};
  sandbox.tasks = [archiveTask];
  sandbox.selected = archiveTask.session_id;
  sandbox.renderTeamFlowBar(archiveTask);
  humanChecklist._acceptanceToggle.click();
  const archiveField = (id) => findElement(humanChecklist, (el) => el.dataset?.acceptanceFocus === id);
  const confirmBeforeArchive = sandbox.confirm;
  sandbox.confirm = () => true;
  sandbox.fetch = async (url, options) => {
    assert.equal(url, '/api/sessions/single-archive/goals');
    const action = JSON.parse(options.body);
    assert.deepEqual(action, {action: 'archive_epoch'});
    return {ok: true, _json: {ok: true, team: null, goal_ledger: {
      epoch: 2, ledger_version: archiveTask.goal_ledger.ledger_version + 1, items: [], pending_messages: [],
    }}};
  };
  await archiveField('archive').click();
  sandbox.confirm = confirmBeforeArchive;
  assert.equal(humanChecklist.hidden, false);
  assert.match(collectText(humanChecklist), /主题 #2.*暂无目标条目/);
  humanChecklist._acceptanceToggle.click();
  assert.equal(humanChecklist.hidden, false);
  humanChecklist._acceptanceToggle.click();
  sandbox.fetch = async (url, options) => {
    assert.equal(url, '/api/sessions/single-archive/goals');
    const action = JSON.parse(options.body);
    assert.deepEqual(action, {action: 'add', kind: 'north_star', text: '新主题目标', requires_human: false});
    return {ok: true, _json: {ok: true, team: null, goal_ledger: {
      ...archiveTask.goal_ledger, ledger_version: archiveTask.goal_ledger.ledger_version + 1,
      items: [{item_key: 'new-goal', kind: 'north_star', status: 'pending', text: action.text}],
    }}};
  };
  const archiveInput = archiveField('add-input');
  archiveInput.value = '新主题目标';
  archiveInput.dispatch('input');
  await findElement(humanChecklist, (el) => el.tagName === 'FORM' && el.children.includes(archiveInput)).dispatch('submit');
  assert.match(collectText(humanChecklist), /新主题目标/);

  sandbox.fetch = prevFetch;
  sandbox.$ = detailLookup;

  // Wave 2 (3): `session_rotated` badge & tooltip on `role_reply` headers and `force_fresh` handoffs
  for (const [reason, expectedTip] of [
    ['delegate_fresh', /派单指定新会话/],
    ['role_fresh_policy', /只读角色冷启动/],
    ['new_turn_high_context', /跨阶段高水位自动重置/],
    ['intra_turn_high_context', /同轮超高水位自动重置.*高水位安全线（≥65%）/],
  ]) {
    const rHead = makeEl();
    sandbox.decorateTeamAssistantHead(rHead, makeEl(), {
      team_meta: {kind: 'role_reply', role_id: 'reviewer', role_name: '代码审查官', mention: 'reviewer', host: 'codex', session_rotated: true, rotation_reason: reason},
    }, false);
    const rotTag = collectByClass(rHead, 'msg-team-rotated-tag')[0];
    assert.ok(rotTag, reason);
    assert.equal(rotTag.textContent, '新会话');
    assert.match(rotTag.title, expectedTip);
  }
  const normalHead = makeEl();
  sandbox.decorateTeamAssistantHead(normalHead, makeEl(), {
    team_meta: {kind: 'role_reply', role_id: 'coder', role_name: '编码工程师', mention: 'coder', host: 'antigravity'},
  }, false);
  assert.equal(collectByClass(normalHead, 'msg-team-rotated-tag').length, 0);

  const freshHandoff = sandbox.renderTeamEventCard({
    team_meta: {kind: 'handoff', force_fresh: true, session_rotated: true, rotation_reason: 'delegate_fresh'},
  }, 'team-1');
  const hRotTag = collectByClass(freshHandoff, 'msg-team-rotated-tag')[0];
  assert.ok(hRotTag);
  assert.equal(hRotTag.textContent, '新会话');
  assert.match(hRotTag.title, /派单指定新会话/);

  // Wave 2 (4): Role `session_policy` load/save round-trip in BOTH `teams-tab.js` (settings) AND `teams.js` (per-session modal)
  sandbox.Option = function Option(text, value) { return {tagName: 'OPTION', textContent: text, value, selected: false}; };
  sandbox.tasks = [{
    session_id: 'policy-team',
    provider: 'antigravity',
    status: 'completed',
    team: {
      enabled: true,
      id: 'daily-dev',
      name: '日常开发',
      mode: 'dynamic',
      coordinator_role: 'lead',
      entry_role: 'coder',
      roles: [
        {id: 'lead', mention: 'lead', name: '主控架构师', host: 'antigravity', harness: 'auto', enabled: true},
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'codex', harness: 'cli', session_policy: 'reuse', enabled: true, level: '2-1', optional: true},
      ],
    },
  }];
  sandbox.fetch = async (url, opts) => {
    if (url === '/api/teams/catalog') {
      return {ok: true, _json: {presets: [{id: 'daily-dev', name: '日常开发', mode: 'dynamic', roles: sandbox.tasks[0].team.roles}], roles: [], host_hints: {}}};
    }
    return prevFetch(url, opts);
  };
  fetchCalls.length = 0;
  await sandbox.openSessionTeamModal('policy-team');
  const policyModal = sandbox.document.body.children.at(-1);
  const optionalBar = findElement(policyModal, (el) => el.className === 'draft-team-optional-bar');
  assert.deepEqual(roleBadges(optionalBar), ['2-1']);
  const compactRows = findAllElements(policyModal, (el) => el.className === 'draft-role-step');
  assert.deepEqual(roleBadges(compactRows[0]), []);
  assert.deepEqual(roleBadges(compactRows[1]), ['2-1']);
  const modalPolicySelects = findAllElements(policyModal, (el) => el.dataset?.roleField === 'session_policy');
  assert.equal(modalPolicySelects.length, 2);
  assert.equal(modalPolicySelects[0].value, 'auto', 'missing session_policy defaults to auto');
  assert.equal(modalPolicySelects[1].value, 'reuse', 'existing session_policy=reuse preserved');
  assert.deepEqual(modalPolicySelects[0].children.map((o) => o.value), ['auto', 'reuse', 'fresh']);
  modalPolicySelects[0].value = 'fresh';
  modalPolicySelects[0].dispatch('change');
  const modalMinutes = findElement(policyModal, el => el.dataset?.teamField === 'stage_budget_minutes');
  const modalTokens = findElement(policyModal, el => el.dataset?.teamField === 'stage_budget_uncached_tokens');
  assert.equal(modalMinutes.value, '90');
  assert.equal(modalTokens.value, '10');
  modalMinutes.value = '0';
  modalMinutes.dispatch('input');
  modalTokens.value = '3.5';
  modalTokens.dispatch('input');
  const modalSaveBtn = collectButtons(policyModal).find((b) => b.textContent === '保存编队变更');
  modalSaveBtn.click();
  const modalSaveReq = fetchCalls.find((e) => e.url === '/api/sessions/policy-team/team');
  assert.equal(modalSaveReq.opts.body.team.entry_role, 'coder');
  assert.equal(modalSaveReq.opts.body.team.stage_budget_minutes, 0);
  assert.equal(modalSaveReq.opts.body.team.stage_budget_uncached_tokens, 3500000);
  assert.equal(modalSaveReq.opts.body.team.roles[0].session_policy, 'fresh');
  assert.equal(modalSaveReq.opts.body.team.roles[1].session_policy, 'reuse');
  assert.equal(modalSaveReq.opts.body.team.roles[1].level, '2-1');
  sandbox.closeSessionTeamModal();
  sandbox.fetch = prevFetch;

  const {createTeamsTab} = await import(pathToFileURL(path.join(root, 'web/src/settings/teams-tab.js')).href);
  let settingsCatalog = {
    presets: [{
      id: 'p1',
      name: '默认编队',
      mode: 'dynamic',
      coordinator_role: 'lead',
      roles: [
        {id: 'lead', mention: 'lead', name: '主控', host: 'codex', harness: 'cli', enabled: true},
        {id: 'reviewer', mention: 'reviewer', name: '审查', host: 'codex', harness: 'cli', session_policy: 'reuse', enabled: true, level: '2-2'},
      ],
    }],
    roles: [{id: 'qa', mention: 'qa', name: 'QA', host: 'codex', harness: 'cli', level: '1-2'}],
    host_hints: {},
  };
  const savedSettingsBodies = [];
  const fakeNet = {
    async request(url, opts = {}) {
      const reply = (payload) => ({
        ok: true,
        status: 200,
        text: async () => JSON.stringify(payload),
        json: async () => payload,
      });
      if (url === '/api/teams/catalog' && (!opts.method || opts.method === 'GET')) {
        return reply(JSON.parse(JSON.stringify(settingsCatalog)));
      }
      if (url === '/api/teams/catalog' && opts.method === 'PUT') {
        const body = JSON.parse(opts.body);
        savedSettingsBodies.push(body);
        settingsCatalog = {...settingsCatalog, roles: body.roles, presets: body.presets.map((preset) => ({
          ...preset, entry_role: preset.entry_role || preset.coordinator_role,
        }))};
        return reply({ok: true, ...settingsCatalog});
      }
      return reply({models: []});
    },
  };
  const tabDoc = {
    createElement: (tag) => makeEl(tag),
    createTextNode: (t) => ({nodeType: 3, textContent: String(t)}),
    activeElement: null,
  };
  const tabRoot = makeEl('div');
  const teamsTab = createTeamsTab({net: fakeNet, doc: tabDoc});
  await teamsTab.mount(tabRoot);
  const entrySelect = (root) => findElement(root, (el) => el.dataset?.teamField === 'entry_role');
  const entryOptions = (root) => entrySelect(root).children.map((option) => [option.value, collectText(option).trim()]);
  assert.equal(entrySelect(tabRoot).value, '');
  assert.deepEqual(entryOptions(tabRoot), [['', '同最高总控'], ['lead', '主控 (@lead)'], ['reviewer', '审查 (@reviewer) 【2-2】']]);
  assert.equal(findElement(tabRoot, (el) => el.dataset?.teamField === 'coordinator_role').value, 'lead');
  assert.match(collectText(tabRoot), /最高总控角色.*默认首接入口/);
  const indigoOption = findElement(tabRoot, (el) => el.tagName === 'OPTION' && el.value === '#1e3a8a');
  assert.equal(collectText(indigoOption).trim(), '深靛蓝');
  const tabPolicySelects = findAllElements(tabRoot, (el) => el.dataset?.roleField === 'session_policy');
  assert.equal(tabPolicySelects.length, 2);
  assert.equal(tabPolicySelects[0].value, 'auto');
  assert.equal(tabPolicySelects[1].value, 'reuse');
  assert.match(collectText(tabPolicySelects[0].children[0]), /自动分层（推荐：只读冷启/);
  const levelSelects = findAllElements(tabRoot, (el) => el.dataset?.roleField === 'level');
  assert.deepEqual(levelSelects.map((select) => select.value), ['', '2-2']);
  assert.deepEqual(levelSelects[0].children.map((option) => [option.value, collectText(option).trim()]), [
    ['', '不指定职级'],
    ['3-1', '3-1 高级架构师'],
    ['2-2', '2-2 方向骨干'],
    ['2-1', '2-1 独立研发'],
    ['1-2', '1-2 校招执行'],
  ]);
  assert.deepEqual(roleBadges(tabRoot), ['2-2']);
  assert.match(collectText(findElement(tabRoot, (el) => el.className?.includes('tm-lib-select'))), /@qa.*【1-2】/);
  tabPolicySelects[0].value = 'fresh';
  tabPolicySelects[0].dispatch('change');
  levelSelects[0].value = '3-1';
  levelSelects[0].dispatch('change');
  assert.deepEqual(roleBadges(tabRoot), ['3-1', '2-2']);
  assert.ok(findElement(tabRoot, (el) => el.tagName === 'OPTION' && /@lead.*【3-1】/.test(collectText(el))));
  const tabMinutes = findElement(tabRoot, el => el.dataset?.teamField === 'stage_budget_minutes');
  const tabTokens = findElement(tabRoot, el => el.dataset?.teamField === 'stage_budget_uncached_tokens');
  assert.equal(tabMinutes.value, '90');
  assert.equal(tabTokens.value, '10');
  for (const [input, value] of [[tabMinutes, '1441'], [tabTokens, '101']]) {
    input.value = value;
    input.dispatch('input');
  }
  tabMinutes.value = '0';
  tabMinutes.dispatch('input');
  tabTokens.value = '3.5';
  tabTokens.dispatch('input');
  entrySelect(tabRoot).value = 'reviewer';
  entrySelect(tabRoot).dispatch('change');
  findElement(tabRoot, (el) => el.dataset?.action === 'save-teams-catalog').click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(savedSettingsBodies.length, 1);
  assert.equal(savedSettingsBodies[0].presets[0].entry_role, 'reviewer');
  assert.equal(savedSettingsBodies[0].presets[0].stage_budget_minutes, 0);
  assert.equal(savedSettingsBodies[0].presets[0].stage_budget_uncached_tokens, 3500000);
  assert.equal(savedSettingsBodies[0].presets[0].roles[0].session_policy, 'fresh');
  assert.equal(savedSettingsBodies[0].presets[0].roles[1].session_policy, 'reuse');
  assert.equal(savedSettingsBodies[0].presets[0].roles[0].level, '3-1');
  assert.equal(savedSettingsBodies[0].presets[0].roles[1].level, '2-2');
  assert.equal(savedSettingsBodies[0].roles[0].session_policy, 'auto');
  assert.equal(savedSettingsBodies[0].roles[0].level, '1-2');
  const tabRootReload = makeEl('div');
  await teamsTab.mount(tabRootReload);
  const reloadedSelects = findAllElements(tabRootReload, (el) => el.dataset?.roleField === 'session_policy');
  assert.equal(reloadedSelects[0].value, 'fresh');
  assert.equal(reloadedSelects[1].value, 'reuse');
  assert.equal(entrySelect(tabRootReload).value, 'reviewer');
  assert.equal(findElement(tabRootReload, el => el.dataset?.teamField === 'stage_budget_minutes').value, '0');
  assert.equal(findElement(tabRootReload, el => el.dataset?.teamField === 'stage_budget_uncached_tokens').value, '3.5');
  const reviewerCard = findAllElements(tabRootReload, (el) => el.className === 'tm-role-card')[1];
  const reviewerEnabled = findElement(reviewerCard, (el) => el.type === 'checkbox');
  reviewerEnabled.checked = false;
  reviewerEnabled.dispatch('change');
  assert.equal(entrySelect(tabRootReload).value, '');
  assert.deepEqual(entryOptions(tabRootReload).map(([value]) => value), ['', 'lead']);
  const reloadedTokens = findElement(tabRootReload, el => el.dataset?.teamField === 'stage_budget_uncached_tokens');
  reloadedTokens.value = '0';
  reloadedTokens.dispatch('input');
  findElement(tabRootReload, (el) => el.dataset?.action === 'save-teams-catalog').click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(savedSettingsBodies[1].presets[0].entry_role, '');
  assert.equal(savedSettingsBodies[1].presets[0].stage_budget_uncached_tokens, 0);
  assert.equal(entrySelect(tabRootReload).value, '', '服务端回传最高总控时仍显示同最高总控');

  findElement(tabRootReload, el => el.dataset?.action === 'new-team-preset').click();
  assert.equal(findElement(tabRootReload, el => el.dataset?.teamField === 'stage_budget_minutes').value, '90');
  assert.equal(findElement(tabRootReload, el => el.dataset?.teamField === 'stage_budget_uncached_tokens').value, '10');
  findElement(tabRootReload, el => el.dataset?.action === 'save-teams-catalog').click();
  await new Promise(r => setTimeout(r, 15));
  assert.equal(savedSettingsBodies[2].presets[1].stage_budget_minutes, 90);
  assert.equal(savedSettingsBodies[2].presets[1].stage_budget_uncached_tokens, 10000000);

  // Wave 2 (5): Cold-cache snapshot & usage tooltip `context_source_role`
  const cacheEnv = {setTimeout};
  vm.createContext(cacheEnv);
  vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/message-cache.js'), 'utf8'), cacheEnv);
  const slimParallel = cacheEnv.slimTaskForCache(parallelTask);
  assert.equal(slimParallel.team.active_roles.length, 3);
  assert.equal(slimParallel.team.active_roles[0].mention, 'reviewer');
  const slimHuman = cacheEnv.slimTaskForCache(humanChecklistTask);
  assert.equal(slimHuman.goal_ledger.items[0].requires_human, true);
  assert.equal(slimHuman.goal_ledger.items[1].requires_human, false);

  const usageBadge = makeEl('span');
  const detailUsageEl = makeEl('span');
  const usageEnv = {
    Date,
    Intl,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    $: (id) => (id === 'detail-context-usage' ? usageBadge : id === 'detail-usage' ? detailUsageEl : null),
  };
  vm.createContext(usageEnv);
  vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/usage.js'), 'utf8'), usageEnv);
  usageEnv.renderDetailUsage({
    status: 'completed',
    last_turn_duration_ms: 9000,
    last_turn_tokens: 18000,
    context_tokens: 120000,
    context_limit: 512000,
    compaction_count: 1,
    context_source_role: 'coder',
    team: {enabled: true, status: 'idle'},
  });
  assert.equal(detailUsageEl.hidden, true);
  assert.equal(detailUsageEl.textContent, '');
  assert.equal(usageBadge.textContent, '上下文 120K/512K (23%) · 压缩 1 次');
  assert.equal(usageBadge.title, '上下文 120,000 / 512,000 Token · 已压缩 1 次 · 当前角色: coder');
  usageEnv.renderDetailUsage({context_tokens: 120000, context_limit: 512000});
  assert.equal(usageBadge.textContent, '上下文 120K/512K (23%)');
  assert.equal(usageBadge.title, '上下文 120,000 / 512,000 Token · 已压缩 0 次');

  // Verify-tier badge (`verify_mode`, with `verify_tier` fallback) on handoff cards & team assistant headers, plus light-gate badge
  for (const [tier, expectedLabel, expectedCls, expectedTip] of [
    ['targeted', '局部快测', 'is-targeted', /精准局部快测/],
    ['full', '全量回归', 'is-full', /全量回归验证/],
    ['none', '免测', 'is-none', /仅静态核对/],
  ]) {
    const vHandoff = sandbox.renderTeamEventCard({
      team_meta: {
        kind: 'handoff',
        from_host: 'antigravity', from_role: '主控架构师', from_mention: 'lead',
        to_host: 'codex', to_role: '编码工程师', to_mention: 'coder',
        verify_mode: tier,
      },
    }, 'team-1');
    const hVerify = collectByClass(vHandoff, 'msg-team-verify-tag')[0];
    assert.ok(hVerify, `handoff verify badge missing for ${tier}`);
    assert.equal(hVerify.textContent, expectedLabel);
    assert.ok(String(hVerify.className).split(/\s+/).includes(expectedCls));
    assert.match(hVerify.title, expectedTip);

    const vHead = makeEl();
    sandbox.decorateTeamAssistantHead(vHead, makeEl(), {
      team_meta: {
        kind: 'role_reply',
        role_id: 'coder', role_name: '编码工程师', mention: 'coder', host: 'codex',
        verify_mode: tier,
      },
    }, false);
    const rVerify = collectByClass(vHead, 'msg-team-verify-tag')[0];
    assert.ok(rVerify, `assistant head verify badge missing for ${tier}`);
    assert.equal(rVerify.textContent, expectedLabel);
    assert.ok(String(rVerify.className).split(/\s+/).includes(expectedCls));
    assert.match(rVerify.title, expectedTip);
  }

  // Fallback compatibility for `verify_tier`
  const fallbackHandoff = sandbox.renderTeamEventCard({
    team_meta: {kind: 'handoff', verify_tier: 'targeted'},
  }, 'team-1');
  const fallbackTag = collectByClass(fallbackHandoff, 'msg-team-verify-tag')[0];
  assert.ok(fallbackTag);
  assert.equal(fallbackTag.textContent, '局部快测');

  // Unknown or XSS-like verify_mode / verify_tier must render nothing (strict whitelist, zero raw HTML)
  const badVerifyHandoff = sandbox.renderTeamEventCard({
    team_meta: {kind: 'handoff', verify_mode: '<img src=x onerror=alert(1)>'},
  }, 'team-1');
  assert.equal(collectByClass(badVerifyHandoff, 'msg-team-verify-tag').length, 0);
  const badVerifyHead = makeEl();
  sandbox.decorateTeamAssistantHead(badVerifyHead, makeEl(), {
    team_meta: {kind: 'role_reply', role_id: 'coder', mention: 'coder', host: 'codex', verify_mode: 'unknown'},
  }, false);
  assert.equal(collectByClass(badVerifyHead, 'msg-team-verify-tag').length, 0);

  // Current and historical gate metadata share one display label.
  for (const tierMeta of [
    {},
    {gate_tier: 'light'},
    {gate_tier: 'full'},
    {gate_tier: 'light', tier_reason: 'worktree_deploy_continue_guard'},
  ]) {
    const card = sandbox.renderTeamEventCard({team_meta: {kind: 'gate', gate_verdict: 'PASS',
      model: 'gpt-6.2-sol', effort: 'medium', ...tierMeta}}, 'team-1');
    assert.equal(collectByClass(card, 'team-gate-meta')[0].textContent, 'gpt-6.2-sol · 中 · 自动复核');
  }
  const plainPassCard = sandbox.renderTeamEventCard({team_meta: {kind: 'gate', gate_verdict: 'PASS'}}, 'team-1');
  assert.equal(collectByClass(plainPassCard, 'team-gate-meta')[0].textContent, '自动复核');
  for (const snippet of [
    ' 修复  登录\n<tower-async-watch-status>内部状态</tower-async-watch-status>  超时 ',
    '修复 登录 超时 <tower-async-watch-status>未闭合状态',
    '修复 登录 超时 <tower-async-watch-paused',
    '<tower-async-watch-paused>内部暂停</tower-async-watch-paused>修复 登录 超时',
  ]) {
    const card = sandbox.renderTeamEventCard({team_meta: {kind: 'gate', gate_verdict: 'REJECT',
      target_goal_snippet: snippet}}, 'team-1');
    assert.equal(collectByClass(card, 'team-gate-goal')[0].textContent, '对照本轮目标：修复 登录 超时');
  }
  const emptyGoalCard = sandbox.renderTeamEventCard({team_meta: {kind: 'gate', gate_verdict: 'FUSE_WARNING',
    target_goal_snippet: '<tower-async-watch-status>内部状态</tower-async-watch-status>'}}, 'team-1');
  assert.equal(collectByClass(emptyGoalCard, 'team-gate-goal').length, 0);

  // Plain-language Final Gate reject / fuse cards, legacy summary sanitizer, and XSS safety
  assert.equal(
    sandbox.formatGateSummaryForUser('执行与验证角色的原始回执共 0 条，省略 0 条。必检项仍为 failed，草稿未给出测试输出。'),
    '必检项仍未通过，本次回复未给出测试输出。',
  );
  assert.equal(
    sandbox.formatGateSummaryForUser('原始回执共 3 条，省略 1 条。草稿状态仍为 failed'),
    '本次回复状态仍未通过',
  );
  assert.equal(
    sandbox.formatGateSummaryForUser('执行与验证角色的原始回执共 0 条，省略 0 条。'),
    '执行与验证角色的原始回执共 0 条，省略 0 条。',
  );

  const rejectMeta = {
    kind: 'gate',
    gate_verdict: 'REJECT',
    round: 1,
    max_rejections: 2,
    model: 'gpt-6.2-sol',
    effort: 'medium',
    gate_tier: 'light',
    same_family_fallback: true,
    target_goal_snippet: '修复登录 <img src=x onerror=alert(1)> 超时问题',
    summary: '执行与验证角色的原始回执共 0 条，省略 0 条。核心登录项仍为 failed，草稿只说明了改动位置。',
    hard_issues: [
      {action_required: 'needs_execution', item_text: '端到端冒烟', reason: '草稿未附实测日志，仍为 failed'},
      {action_required: 'needs_report_fix', item_text: '变更说明', reason: '草稿未如实写明遗留风险'},
      {action_required: 'needs_user_waiver', item_text: '真机扫码', reason: '需要用户手工扫码解锁'},
      {category: 'hidden_failure', reason: '隐藏了单测跳过情况'},
    ],
  };
  const rejectCard = sandbox.renderTeamEventCard({team_meta: rejectMeta}, 'team-1');
  assert.equal(collectByClass(rejectCard, 'team-gate-title')[0].textContent, '自动复核未通过 · 已退回补充');
  const rejectMetaLine = collectByClass(rejectCard, 'team-gate-meta')[0].textContent;
  assert.equal(rejectMetaLine, '第 1/2 次 · gpt-6.2-sol · 中 · 自动复核 · 同宿主复核');

  const rejectGoal = collectByClass(rejectCard, 'team-gate-goal')[0];
  assert.ok(rejectGoal);
  assert.equal(rejectGoal.textContent, '对照本轮目标：修复登录 <img src=x onerror=alert(1)> 超时问题');
  assert.equal(rejectGoal.children.length, 0, 'goal snippet must be plain textContent, never parsed as HTML');

  const rejectSummary = collectByClass(rejectCard, 'team-gate-summary')[0];
  assert.equal(rejectSummary.textContent, '核心登录项仍未通过，本次回复只说明了改动位置。');
  assert.equal(rejectMeta.summary, '执行与验证角色的原始回执共 0 条，省略 0 条。核心登录项仍为 failed，草稿只说明了改动位置。', 'must not mutate input metadata');
  assert.equal(rejectMeta.hard_issues[0].reason, '草稿未附实测日志，仍为 failed', 'must not mutate issue reason');

  const issueTags = collectByClass(rejectCard, 'team-gate-issue-tag');
  assert.deepEqual(issueTags.map((el) => [el.className, el.textContent]), [
    ['team-gate-issue-tag is-exec', '缺少实测'],
    ['team-gate-issue-tag is-report', '说明待补充'],
    ['team-gate-issue-tag is-waiver', '待你确认'],
    ['team-gate-issue-tag is-report', '说明待补充'],
  ]);
  const issueItems = collectByClass(rejectCard, 'team-gate-issue-item');
  assert.deepEqual(issueItems.map((el) => [el.tagName, el.textContent]), [
    ['STRONG', '「端到端冒烟」'],
    ['STRONG', '「变更说明」'],
    ['STRONG', '「真机扫码」'],
  ]);
  const issueReasons = collectByClass(rejectCard, 'team-gate-issue-reason');
  assert.deepEqual(issueReasons.map((el) => el.textContent), [
    '本次回复未附实测日志，仍未通过',
    '本次回复未如实写明遗留风险',
    '需要用户手工扫码解锁',
    '隐藏了单测跳过情况',
  ]);
  const firstRow = collectByClass(rejectCard, 'team-gate-issue')[0];
  assert.match(collectText(firstRow), /缺少实测.*「端到端冒烟」.*本次回复未附实测日志，仍未通过/);

  const rejectNext = collectByClass(rejectCard, 'team-gate-next')[0];
  assert.equal(rejectNext.textContent, '系统已自动退回主控按上述缺口补充，无需你手动操作。');

  const fuseCustomCard = sandbox.renderTeamEventCard({
    team_meta: {
      kind: 'gate',
      gate_verdict: 'FUSE_WARNING',
      model: 'gpt-6.2-sol',
      effort: 'high',
      target_goal_snippet: '验证移动端布局',
      summary: '执行与验证角色的原始回执共 0 条，省略 0 条。',
      hard_issues: [{action_required: 'needs_user_waiver', item_text: '真机验证', reason: '无真机连接'}],
      next_step_hint: '等待人工裁决后继续。',
    },
  }, 'team-1');
  assert.equal(collectByClass(fuseCustomCard, 'team-gate-title')[0].textContent, '自动复核未通过 · 附提醒');
  assert.equal(collectByClass(fuseCustomCard, 'team-gate-goal')[0].textContent, '对照本轮目标：验证移动端布局');
  assert.equal(collectByClass(fuseCustomCard, 'team-gate-summary')[0].textContent, '执行与验证角色的原始回执共 0 条，省略 0 条。');
  const fuseNext = '已达自动复核打回上限，当前回复已直接展示。如仍有未处理项，可直接追问。';
  assert.equal(collectByClass(fuseCustomCard, 'team-gate-next')[0].textContent, fuseNext);

  const fuseFallbackCard = sandbox.renderTeamEventCard({
    team_meta: {
      kind: 'gate',
      gate_verdict: 'FUSE_WARNING',
      hard_issues: [{action_required: 'needs_execution', reason: '缺少实测'}],
    },
  }, 'team-1');
  assert.equal(
    collectByClass(fuseFallbackCard, 'team-gate-next')[0].textContent,
    fuseNext,
  );
  assert.equal(collectByClass(plainPassCard, 'team-gate-title')[0].textContent, '终验通过');
  assert.equal(collectByClass(plainPassCard, 'team-gate-issues').length, 0);
  assert.equal(collectByClass(plainPassCard, 'team-gate-goal').length, 0);
  assert.equal(collectByClass(plainPassCard, 'team-gate-next').length, 0);

  // PASS with advisory_notes renders gentle non-blocking transparent reminders
  const advisoryPassCard = sandbox.renderTeamEventCard({
    team_meta: {
      kind: 'gate',
      gate_verdict: 'PASS',
      model: 'gpt-6.2-sol',
      effort: 'medium',
      summary: '核心功能及单测已验证通过。',
      advisory_notes: [
        {action_required: 'needs_report_fix', item_text: '文档 <img src=x onerror=alert(1)> 说明', reason: '草稿中未展开说明边界条件 <script>bad()</script>'},
        {action_required: 'needs_user_waiver', item_text: '真机扫码', reason: '需你人工扫码确认'},
        {category: 'hidden_failure', reason: '存在一条非阻塞告警'},
        {category: 'other_note', reason: '补充说明供参考'},
      ],
    },
  }, 'team-1');
  assert.equal(advisoryPassCard.className, 'team-gate-card is-pass has-notes');
  assert.equal(collectByClass(advisoryPassCard, 'team-gate-title')[0].textContent, '复核通过 · 附透明提醒');
  const advisoryList = collectByClass(advisoryPassCard, 'team-gate-issues')[0];
  assert.ok(advisoryList);
  assert.equal(advisoryList.className, 'team-gate-issues is-advisory');
  assert.deepEqual(
    collectByClass(advisoryPassCard, 'team-gate-issue-tag').map((el) => [el.className, el.textContent]),
    [
      ['team-gate-issue-tag is-report', '口径提示'],
      ['team-gate-issue-tag is-waiver', '待你确认'],
      ['team-gate-issue-tag is-report', '口径提示'],
      ['team-gate-issue-tag is-report', '补充提醒'],
    ],
  );
  const advisoryFirstItem = collectByClass(advisoryPassCard, 'team-gate-issue-item')[0];
  assert.equal(advisoryFirstItem.textContent, '「文档 <img src=x onerror=alert(1)> 说明」');
  assert.equal(advisoryFirstItem.children.length, 0, 'advisory item_text must be plain textContent');
  const advisoryFirstReason = collectByClass(advisoryPassCard, 'team-gate-issue-reason')[0];
  assert.equal(advisoryFirstReason.textContent, '本次回复中未展开说明边界条件 <script>bad()</script>');
  assert.equal(advisoryFirstReason.children.length, 0, 'advisory reason must be plain textContent');
  assert.equal(
    collectByClass(advisoryPassCard, 'team-gate-next')[0].textContent,
    '本次回复已直接放行交付，以上为非阻塞透明提醒，供你参考或按需确认。',
  );
  assert.equal(
    sandbox.teamGateFlowStatus(
      {status: 'idle', final_gate_state: {status: 'pass', advisory_notes: [{reason: 'tip'}]}},
      null,
    ).label,
    '终验已通过（附提醒）',
  );

  assert.match(styleSource, /\.team-gate-card\.is-pass\.has-notes/);
  assert.match(styleSource, /\.team-gate-card\.is-pass \.team-gate-next/);
  assert.match(styleSource, /\.team-gate-goal/);
  assert.match(styleSource, /\.team-gate-summary/);
  assert.match(styleSource, /\.team-gate-issues/);
  assert.match(styleSource, /\.team-gate-issue-tag\.is-exec/);
  assert.match(styleSource, /\.team-gate-issue-tag\.is-report/);
  assert.match(styleSource, /\.team-gate-issue-tag\.is-waiver/);
  assert.match(styleSource, /\.team-gate-issue-item/);
  assert.match(styleSource, /\.team-gate-next/);
  assert.match(styleSource, /@media \(max-width: 760px\)[\s\S]*?team-gate-card/);

  // Wave 2 (6): Strict CSP & mobile CSS check across ALL modified `web/src/` files
  for (const rel of [
    'web/src/legacy/teams.js',
    'web/src/settings/final-gate.js',
    'web/src/settings/teams-tab.js',
    'web/src/legacy/message-cache.js',
    'web/src/legacy/usage.js',
  ]) {
    const raw = fs.readFileSync(path.join(root, rel), 'utf8');
    const codeOnly = raw.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|\s)\/\/.*$/gm, '');
    assert.doesNotMatch(codeOnly, /\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b/, `${rel} must never use innerHTML/outerHTML/insertAdjacentHTML`);
    assert.doesNotMatch(codeOnly, /setAttribute\s*\(\s*['"](?:on[a-z]+|style)['"]/i, `${rel} must never attach inline event handlers or inline style`);
  }
  assert.match(styleSource, /@media \(max-width: 760px\)[\s\S]*?team-acceptance-human-toggle\{min-height:44px/);
  assert.match(styleSource, /\.team-acceptance-badge\.is-human/);
  assert.match(styleSource, /\.msg-team-rotated-tag/);
  assert.match(styleSource, /\.msg-team-parallel-tag/);
  assert.match(styleSource, /\.msg-team-verify-tag/);
  assert.match(styleSource, /\.msg-team-verify-tag\.is-targeted/);
  assert.match(styleSource, /\.msg-team-verify-tag\.is-full/);
  assert.match(styleSource, /\.msg-team-verify-tag\.is-none/);
  assert.match(styleSource, /\.team-flow-parallel-pill/);
  assert.match(styleSource, /\.msg-team-slice-tag\{[^}]*overflow-wrap:anywhere/);
  assert.match(styleSource, /@media \(max-width: 760px\)[\s\S]*?msg-team-slice-tag/);

  // Same-role multi-instance parallel `active_roles`, `slice_label`, `scope_paths`, & XSS safety
  const multiCoderTask = {
    session_id: 'team-multi-coder',
    provider: 'antigravity',
    status: 'running',
    team: {
      enabled: true,
      name: '轻量并行组',
      mode: 'dynamic',
      status: 'running',
      active_role_id: 'coder',
      active_role_name: '编码工程师',
      active_role_host: 'codex',
      active_roles: [
        {
          role_id: 'coder',
          slot_id: 'coder#1',
          instance_index: 1,
          slice_label: '可逆开关',
          scope_paths: ['tatai/core/a.py', 'web/src/a.js'],
          role_name: '编码工程师',
          mention: 'coder',
          color: '#0f766e',
          host: 'codex',
          harness: 'cli',
          worker_sid: 'w-coder-1',
          brief: '实现可逆开关逻辑',
        },
        {
          role_id: 'coder',
          slot_id: 'coder#2',
          instance_index: 2,
          slice_label: '乐观归档',
          scope_paths: ['tatai/core/b.py'],
          role_name: '编码工程师',
          mention: 'coder',
          color: '#0f766e',
          host: 'codex',
          harness: 'cli',
          worker_sid: 'w-coder-2',
          brief: '优化归档交互状态',
        },
      ],
      roles: [
        {id: 'lead', mention: 'lead', name: '主控架构师', host: 'antigravity', color: '#2563eb', enabled: true, can_delegate: true},
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'codex', color: '#0f766e', enabled: true},
      ],
    },
  };
  const extractedMulti = sandbox.activeParallelTeamRoles(multiCoderTask.team);
  assert.equal(extractedMulti.length, 2, 'must NOT swallow 2nd instance of same role_id');
  assert.deepEqual(JSON.parse(JSON.stringify(extractedMulti.map((s) => [s.slot_id, s.instance_index, s.slice_label]))), [
    ['coder#1', 1, '可逆开关'],
    ['coder#2', 2, '乐观归档'],
  ]);
  assert.deepEqual([...extractedMulti[0].scope_paths], ['tatai/core/a.py', 'web/src/a.js']);
  assert.match(sandbox.teamStateSummaryText(multiCoderTask), /并行执行中（2 路并发）.*编码工程师 · 可逆开关.*编码工程师 · 乐观归档/);

  const multiFlowModel = sandbox.buildTeamFlowModel(multiCoderTask, [
    {role: 'user', text: '拆分并行改造'},
    {role: 'assistant', text: '并行派单给 2 个 @coder', team_meta: {kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead', host: 'antigravity'}},
  ]);
  assert.equal(multiFlowModel.activeRoles.length, 2);
  assert.equal(multiFlowModel.progressText, '2 路并发');
  assert.match(multiFlowModel.headline, /并行执行中（2 路并发）/);
  const multiActiveNodes = multiFlowModel.nodes.filter((n) => n.type === 'node' && n.state === 'active');
  assert.equal(multiActiveNodes.length, 2);
  assert.deepEqual([...multiActiveNodes.map((n) => n.display_label)], ['编码工程师 · 可逆开关', '编码工程师 · 乐观归档']);
  assert.match(multiActiveNodes[0].title, /负责范围：tatai\/core\/a\.py, web\/src\/a\.js/);
  assert.match(multiActiveNodes[1].title, /负责范围：tatai\/core\/b\.py/);

  const mFlowBar = makeEl('section');
  mFlowBar.id = 'team-flow-bar';
  const prevDollarMulti = sandbox.$;
  sandbox.$ = (id) => (id === 'team-flow-bar' ? mFlowBar : prevDollarMulti(id));
  sandbox.serverMessages = [
    {role: 'user', text: '拆分并行改造'},
    {role: 'assistant', text: '并行派单', team_meta: {kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead', host: 'antigravity'}},
  ];
  sandbox.renderTeamFlowBar(multiCoderTask);
  expandFlowBar(mFlowBar);
  assert.match(collectText(mFlowBar), /并行执行中（2 路并发）/);
  const mPills = collectByClass(mFlowBar, 'team-flow-parallel-pill');
  assert.equal(mPills.length, 2);
  assert.match(collectText(mPills[0]), /编码工程师 · 可逆开关/);
  assert.match(collectText(mPills[1]), /编码工程师 · 乐观归档/);
  assert.match(mPills[0].title, /负责范围：tatai\/core\/a\.py, web\/src\/a\.js/);
  assert.match(mPills[1].title, /负责范围：tatai\/core\/b\.py/);
  const mFlowNodes = collectByClass(mFlowBar, 'team-flow-node').filter((n) => String(n.className).includes('is-active'));
  assert.equal(mFlowNodes.length, 2);
  assert.deepEqual(mFlowNodes.map((n) => collectByClass(n, 'team-flow-node-name')[0].textContent), [
    '编码工程师 · 可逆开关',
    '编码工程师 · 乐观归档',
  ]);
  assert.match(mFlowNodes[0].title, /负责范围：tatai\/core\/a\.py, web\/src\/a\.js/);

  // Fallback when `slot_id` & `slice_label` are omitted, leaving only `instance_index`
  const indexOnlyTask = {
    ...multiCoderTask,
    session_id: 'team-index-only',
    team: {
      ...multiCoderTask.team,
      active_roles: [
        {role_id: 'researcher', instance_index: 1, role_name: '仓库调研员', mention: 'researcher', host: 'claude', harness: 'cli'},
        {role_id: 'researcher', instance_index: 2, role_name: '仓库调研员', mention: 'researcher', host: 'claude', harness: 'cli'},
      ],
    },
  };
  sandbox.renderTeamFlowBar(indexOnlyTask);
  const idxPills = collectByClass(mFlowBar, 'team-flow-parallel-pill');
  assert.equal(idxPills.length, 2);
  assert.match(collectText(idxPills[0]), /仓库调研员 #1/);
  assert.match(collectText(idxPills[1]), /仓库调研员 #2/);

  // Completed `role_reply` nodes distinguish concurrent slices in `buildTeamFlowModel` & `renderTeamFlowBar`
  const doneMultiTask = {
    ...multiCoderTask,
    session_id: 'team-multi-done',
    status: 'completed',
    team: {...multiCoderTask.team, status: 'idle', active_roles: []},
  };
  const doneMultiMsgs = [
    {role: 'user', text: '拆分并行改造'},
    {role: 'assistant', text: '并行派单', turn_metrics: {tokens: 10000}, team_meta: {kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead', host: 'antigravity'}},
    {role: 'assistant', text: '完成开关', turn_metrics: {duration_ms: 8000, tokens: 40000}, team_meta: {kind: 'role_reply', role_id: 'coder', role_name: '编码工程师', mention: 'coder', host: 'codex', slice_label: '可逆开关', scope_paths: ['tatai/core/a.py'], instance_index: 1}},
    {role: 'assistant', text: '完成归档', turn_metrics: {duration_ms: 9000, tokens: 50000}, team_meta: {kind: 'role_reply', role_id: 'coder', role_name: '编码工程师', mention: 'coder', host: 'codex', slice_label: '乐观归档', scope_paths: ['tatai/core/b.py'], instance_index: 2}},
  ];
  sandbox.serverMessages = doneMultiMsgs;
  const doneMultiModel = sandbox.buildTeamFlowModel(doneMultiTask, doneMultiMsgs);
  const doneMultiNodes = doneMultiModel.nodes.filter((n) => n.type === 'node' && n.state === 'done');
  assert.equal(doneMultiNodes.length, 3);
  assert.equal(doneMultiNodes[1].display_label, '编码工程师 · 可逆开关');
  assert.equal(doneMultiNodes[2].display_label, '编码工程师 · 乐观归档');
  assert.match(doneMultiNodes[1].title, /切片：可逆开关.*负责范围：tatai\/core\/a\.py/);
  assert.equal(doneMultiModel.roleTokenStats.find((s) => s.role_id === 'coder').hops, 2);
  sandbox.renderTeamFlowBar(doneMultiTask);
  expandFlowBar(mFlowBar);
  sandbox.$ = prevDollarMulti;
  const renderedDoneNames = collectByClass(mFlowBar, 'team-flow-node-name').map((el) => el.textContent);
  assert.ok(renderedDoneNames.includes('编码工程师 · 可逆开关'));
  assert.ok(renderedDoneNames.includes('编码工程师 · 乐观归档'));

  // Handoff card & role_reply header slice badges + scope_paths tooltip + XSS escape check
  const sliceHandoff = sandbox.renderTeamEventCard({
    team_meta: {
      kind: 'handoff',
      from_host: 'antigravity', from_role: '主控架构师', from_mention: 'lead',
      to_host: 'codex', to_role: '编码工程师', to_mention: 'coder',
      parallel_batch_id: 'batch-s1',
      parallel_size: 2,
      slice_label: '可逆开关 <img src=x onerror=alert(1)>',
      scope_paths: ['tatai/core/<script>.py', 'web/src/a.js'],
    },
  }, 'team-multi-coder');
  const hParallel = collectByClass(sliceHandoff, 'msg-team-parallel-tag')[0];
  const hSlice = collectByClass(sliceHandoff, 'msg-team-slice-tag')[0];
  assert.ok(hParallel && hParallel.textContent === '并行 ×2');
  assert.ok(hSlice);
  assert.equal(hSlice.textContent, '可逆开关 <img src=x onerror=alert(1)>');
  assert.equal(hSlice.children.length, 0, 'slice badge must use plain textContent, never parse HTML');
  assert.match(hSlice.title, /并行子需求切片：可逆开关 <img src=x onerror=alert\(1\)>.*负责范围：tatai\/core\/<script>\.py, web\/src\/a\.js/);

  const sliceHead = makeEl();
  sandbox.decorateTeamAssistantHead(sliceHead, makeEl(), {
    team_meta: {
      kind: 'role_reply',
      role_id: 'coder', role_name: '编码工程师', mention: 'coder', host: 'codex',
      slice_label: '乐观归档',
      scope_paths: ['web/src/b.js'],
    },
  }, false);
  const rSlice = collectByClass(sliceHead, 'msg-team-slice-tag')[0];
  assert.ok(rSlice);
  assert.equal(rSlice.textContent, '乐观归档');
  assert.match(rSlice.title, /并行子需求切片：乐观归档.*负责范围：web\/src\/b\.js/);

  const noSliceHead = makeEl();
  sandbox.decorateTeamAssistantHead(noSliceHead, makeEl(), {
    team_meta: {kind: 'role_reply', role_id: 'coder', role_name: '编码工程师', mention: 'coder', host: 'codex'},
  }, false);
  assert.equal(collectByClass(noSliceHead, 'msg-team-slice-tag').length, 0);

  // Cold-cache (`slimTaskForCache`) preserves multi-instance slot metadata with safe truncation bounds
  const slimMulti = cacheEnv.slimTaskForCache(multiCoderTask);
  assert.equal(slimMulti.team.active_roles.length, 2);
  assert.deepEqual(JSON.parse(JSON.stringify(slimMulti.team.active_roles.map((s) => [s.slot_id, s.instance_index, s.slice_label, s.scope_paths]))), [
    ['coder#1', 1, '可逆开关', ['tatai/core/a.py', 'web/src/a.js']],
    ['coder#2', 2, '乐观归档', ['tatai/core/b.py']],
  ]);
  const rehydratedSlots = sandbox.activeParallelTeamRoles(JSON.parse(JSON.stringify(slimMulti.team)));
  assert.equal(rehydratedSlots.length, 2);
  assert.deepEqual([...rehydratedSlots.map((s) => s.slot_id)], ['coder#1', 'coder#2']);

  const oversizedMultiTask = {
    session_id: 'team-multi-bounds',
    provider: 'codex',
    status: 'running',
    team: {
      enabled: true,
      status: 'running',
      active_roles: [
        {
          role_id: 'coder',
          slot_id: 's'.repeat(100),
          instance_index: 3,
          slice_label: 'L'.repeat(80),
          scope_paths: Array.from({length: 16}, (_, i) => `dir-${i}/` + 'p'.repeat(200)),
          role_name: '编码工程师',
          mention: 'coder',
        },
        {
          role_id: 'coder',
          slot_id: '  ',
          instance_index: 0,
          slice_label: '   ',
          scope_paths: ['', '   '],
          role_name: '编码工程师',
          mention: 'coder',
        },
      ],
    },
  };
  const slimOversized = cacheEnv.slimTaskForCache(oversizedMultiTask);
  assert.equal(slimOversized.team.active_roles[0].slot_id.length, 64);
  assert.equal(slimOversized.team.active_roles[0].slice_label.length, 48);
  assert.equal(slimOversized.team.active_roles[0].instance_index, 3);
  assert.equal(slimOversized.team.active_roles[0].scope_paths.length, 12);
  assert.equal(slimOversized.team.active_roles[0].scope_paths[0].length, 160);
  assert.equal(Object.hasOwn(slimOversized.team.active_roles[1], 'slot_id'), false);
  assert.equal(Object.hasOwn(slimOversized.team.active_roles[1], 'instance_index'), false);
  assert.equal(Object.hasOwn(slimOversized.team.active_roles[1], 'slice_label'), false);
  assert.equal(Object.hasOwn(slimOversized.team.active_roles[1], 'scope_paths'), false);

  // Per-hop 1-line collapsed rendering for intermediate replies & handoffs + flow-bar auto-expand
  const foldStore = new Map();
  sandbox.localStorage = {
    getItem: (k) => (foldStore.has(k) ? foldStore.get(k) : null),
    setItem: (k, v) => foldStore.set(k, String(v)),
    removeItem: (k) => foldStore.delete(k),
  };
  sandbox.selectedProvider = () => 'antigravity';
  sandbox.renderMarkdown = (el, text) => { el.textContent = text; };
  {
    const originalDateTime = sandbox.dateTime;
    sandbox.dateTime = new Intl.DateTimeFormat('zh-CN', {timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit'});
    const unixMs = 1796435940000;
    const expected = sandbox.formatMessageTime(unixMs);
    assert.match(expected, /^(今天|昨天|12-05) 09:59$/);
    for (const timestamp of [1796435940, '1796435940.25', unixMs, String(unixMs), new Date(unixMs).toISOString()]) {
      const ms = timestamp === '1796435940.25' ? unixMs + 250 : unixMs;
      assert.equal(sandbox.parseMessageTimeMs(timestamp), ms);
      const user = sandbox.messageNode({role: 'user', text: '消息', timestamp});
      assert.ok(collectByClass(user, 'message-head')[0].children.some((el) => el.textContent === expected));
      assert.equal(collectByClass(sandbox.processEntry({timestamp}), 'process-time')[0].textContent, '[' + expected + ']');
      const step = makeEl('summary');
      sandbox.decorateTeamStepSummary(step, {timestamp, team_meta: {role_id: 'lead', host: 'codex'}});
      assert.equal(collectByClass(step, 'team-step-time')[0].textContent, expected);
    }
    for (const timestamp of ['invalid', '', '0', '1'.repeat(30), NaN, Infinity, null]) {
      assert.equal(sandbox.parseMessageTimeMs(timestamp), 0);
    }
    sandbox.dateTime = originalDateTime;
  }
  const leadInter = sandbox.messageNode({
    role: 'assistant',
    phase: 'final_answer',
    text: '收到，先派 `@ops` 核验线上部署状态。',
    timestamp: '2026-12-03T13:04:04Z',
    turn_metrics: {duration_ms: 27000, tokens: 409000},
    team_meta: {
      kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead',
      color: '#2563eb', host: 'antigravity', actual_harness: 'app', model: 'gemini-4-neon-xhigh',
      is_intermediate: true, delegated_to: ['ops'],
    },
  }, 'server-10');
  assert.match(leadInter.className, /\bteam-step-folded\b/);
  const leadDet = leadInter.children[0];
  assert.equal(leadDet.tagName, 'DETAILS');
  assert.equal(leadDet.className, 'team-step-details');
  assert.equal(leadDet.open, false);
  const leadSummary = leadDet.children[0];
  assert.equal(leadSummary.tagName, 'SUMMARY');
  assert.equal(collectByClass(leadSummary, 'team-step-delegate-tag')[0].textContent, '派单 → @ops');
  assert.match(collectByClass(leadSummary, 'team-step-preview')[0].textContent, /收到，先派 @ops/);

  const opsInter = sandbox.messageNode({
    role: 'assistant',
    phase: 'final_answer',
    text: '### 发布与安装\n云端网页壳已发布，无头 Chrome 实测 3 个用例全部通过。',
    timestamp: '2026-12-03T13:04:04Z',
    turn_metrics: {duration_ms: 367000, tokens: 1700000},
    team_meta: {
      kind: 'role_reply', role_id: 'ops', role_name: '排障与回测员', mention: 'ops',
      color: '#d97706', host: 'codex', actual_harness: 'cli', model: 'gpt-6.2-sol',
      changed_files: ['assets/dashboard.html', 'web/src/legacy/teams.js'],
      is_intermediate: true,
    },
  }, 'server-12');
  assert.match(opsInter.className, /\bteam-step-folded\b/);
  assert.equal(opsInter.children[0].open, false);
  assert.equal(collectByClass(opsInter.children[0].children[0], 'team-step-files-tag')[0].textContent, '2 个文件');

  const leadFinal = sandbox.messageNode({
    role: 'assistant',
    phase: 'final_answer',
    text: '两项改造均已落地并完成验证。',
    timestamp: '2026-12-03T13:07:57Z',
    team_meta: {
      kind: 'role_reply', role_id: 'lead', role_name: '主控架构师', mention: 'lead',
      color: '#2563eb', host: 'antigravity', actual_harness: 'app',
      is_intermediate: false,
    },
  }, 'server-14');
  assert.doesNotMatch(leadFinal.className, /\bteam-step-folded\b/);

  const foldedHandoff = sandbox.renderTeamEventCard({
    text: '请执行以下只读核验命令并返回原始输出。',
    timestamp: '2026-12-03T13:06:38Z',
    team_meta: {
      kind: 'handoff', from_host: 'antigravity', from_role: '主控架构师', from_mention: 'lead',
      to_host: 'codex', to_role: '排障与回测员', to_mention: 'ops',
    },
  }, 'team-1');
  assert.equal(foldedHandoff.tagName, 'DETAILS');
  assert.equal(foldedHandoff.open, false);
  assert.equal(foldedHandoff.children[0].tagName, 'SUMMARY');
  assert.equal(collectByClass(foldedHandoff, 'team-handoff-desc')[0].textContent, '请执行以下只读核验命令并返回原始输出。');

  // Clicking a top flow-bar node targeting a collapsed step automatically opens & highlights it.
  opsInter.dataset.scrollKey = 'server-12';
  let scrolledIntoView = false;
  opsInter.scrollIntoView = () => { scrolledIntoView = true; };
  opsInter.querySelector = (sel) => (sel.includes('team-step-details') ? opsInter.children[0] : null);
  const msgContainer = makeEl('div');
  msgContainer.children = [opsInter];
  msgContainer.querySelector = (sel) => (sel === '[data-scroll-key="server-12"]' ? opsInter : null);
  const prevFoldDollar = sandbox.$;
  sandbox.$ = (id) => (id === 'messages' ? msgContainer : prevFoldDollar(id));
  try {
    sandbox.scrollToTeamServerMessage(12, true);
  } finally {
    sandbox.$ = prevFoldDollar;
  }
  assert.equal(opsInter.children[0].open, true);
  assert.equal(scrolledIntoView, true);
  assert.ok(opsInter.classList.contains('team-gate-highlight'));

  {
    const messages = makeConversationEl('div');
    const makeText = (text) => Object.assign(makeConversationEl('#text'), {nodeType: 3, textContent: text});
    const selected = 'team-orchestration';
    const task = {session_id: selected, status: 'completed', team: {enabled: true, status: 'idle'}};
    const foldScope = vm.createContext({
      messages, selected, tasks: [task], messageNodes: new Map(), finalOnly: false,
      conversationScroller: {beforeRender() {}, afterRender() {}},
      $: (id) => id === 'messages' ? messages : null,
      document: {createElement: makeConversationEl, createTextNode: makeText},
      dateTime: new Intl.DateTimeFormat('zh-CN'),
      numberFormat: new Intl.NumberFormat('zh-CN'),
      hostIcon: () => makeConversationEl('span'),
      providerName: (host) => host,
      assistantLabel() {},
      selectedProvider: () => 'codex',
      renderMarkdown: (el, text) => el.append(makeText(text)),
      optimisticItems: () => [],
      setTimeout: () => 1,
      clearTimeout() {},
    });
    vm.runInContext(legacy('usage.js', 'teams.js', 'messages.js', 'conversation.js', 'followups.js', 'ui-polish.js'), foldScope);
    foldScope.renderTeamFlowBar = () => {};
    const user = {role: 'user', text: '请验收'};
    const event = (kind, meta) => ({role: 'assistant', phase: 'final_answer', text: kind, team_meta: {kind, ...meta}});
    const handoff = event('handoff');
    const step = {...event('role_reply', {is_intermediate: true, duration_ms: 8000, tokens: 2000}), text: '编排正文命中词'};
    const plan = {role: 'assistant', kind: 'plan', text: '本轮分工'};
    const gate = (gate_verdict) => event('gate', {gate_verdict, is_intermediate: true});
    const final = {...event('role_reply'), text: '交付完成'};
    const render = (items) => { foldScope.serverMessages = items; foldScope.renderConversation(); };
    const at = (index) => messages.querySelector(`[data-scroll-key="server-${index}"]`);

    render([user, gate('PASS'), final]);
    const silentPass = at(1);
    assert.equal(collectByClass(messages, 'team-orchestration-group').length, 0);
    assert.equal(silentPass.hidden, true);
    render([user, gate('PASS'), handoff, final]);
    assert.equal(at(1), silentPass, 'cached gate node must be reused');
    assert.equal(at(1).hidden, false, 'cached silent PASS must become visible inside a real orchestration');
    assert.equal(collectByClass(messages, 'team-orchestration-group').length, 1);
    render([user, gate('PASS'), final]);
    assert.equal(at(1).hidden, true);
    const advisoryPass = event('gate', {gate_verdict: 'PASS', advisory_notes: [{reason: '待部署后验证'}]});
    render([user, advisoryPass, final]);
    assert.equal(at(1).hidden, false);
    assert.equal(collectByClass(messages, 'team-orchestration-group').length, 1);
    render([user, event('gate', {gate_verdict: 'PASS', disclosed_blocker_pass: true}), final]);
    assert.equal(at(1).hidden, false);
    assert.equal(collectByClass(messages, 'team-orchestration-group').length, 1);
    render([user, handoff, gate('PASS'), final]);
    assert.equal(at(2).hidden, false);
    assert.equal(collectByClass(messages, 'team-orchestration-group').length, 1);
    assert.equal(foldScope.isPlainPassGateItem({kind: 'gate', gate_verdict: 'PASS'}), true);
    assert.equal(foldScope.isPlainPassGateItem({kind: 'gate', gate_verdict: 'PASS', advisory_notes: ['注意']}), false);

    render([user, handoff, step, plan, gate('PASS'), gate('REJECT'), final]);
    let [group] = collectByClass(messages, 'team-orchestration-group');
    let [summary, body] = group.children;
    assert.deepEqual(messages.children, [at(0), group, at(6)]);
    assert.equal(group.tagName, 'DETAILS');
    assert.equal(group.open, false);
    assert.equal(summary.tagName, 'SUMMARY');
    assert.match(collectText(summary), /编排过程.*5 项.*8\.0秒.*2K tok/);
    assert.deepEqual(body.children, [at(1), at(2), at(3), at(4), at(5)]);
    assert.ok(at(3).classList.contains('team-plan-card'));
    assert.doesNotMatch(at(6).className, /\bprocess\b/);

    const restart=event('checkpoint',{checkpoint_kind:'service_restart',checkpoint_id:'restart'});
    const diagnostics=orchestrationDiagnostics.map(meta=>event('system',meta));
    const protectedEvents=[
      event('system',{event:'l4_archive_blocked'}),event('probe_wait_start'),event('probe_wait_done'),
    ];
    render([user,restart]);
    assert.equal(at(1).hidden,true);
    assert.equal(collectByClass(messages,'team-orchestration-group').length,0);
    task.team.status='running';
    render([user,handoff,restart,...diagnostics,step]);
    const [diagnosticGroup]=collectByClass(messages,'team-orchestration-group');
    assert.equal(diagnosticGroup.dataset.running,'1');
    assert.match(collectText(diagnosticGroup.children[0]),/7 项/);
    assert.deepEqual(diagnosticGroup.children[1].children,[1,2,3,4,5,6,7,8].map(at));
    assert.equal(foldScope.hasTeamFinalReplyAfter(diagnostics.map(item=>({items:[item]})),0),false);
    task.team.status='paused_checkpoint';
    task.team.checkpoint={kind:'service_restart',checkpoint_id:'restart'};
    render([user,handoff,restart,...protectedEvents,step]);
    for(const index of [2,3,4,5])assert.equal(at(index).parentNode,messages);
    assert.equal(at(2).hidden,false);
    task.team.status='idle';
    delete task.team.checkpoint;
    vm.runInContext('foldExpandedByKey.clear()',foldScope);
    render([user,handoff,step,plan,gate('PASS'),gate('REJECT'),final]);
    [group]=collectByClass(messages,'team-orchestration-group');
    [summary,body]=group.children;

    const protectedItems = [
      event('checkpoint', {is_intermediate: true}), gate('FUSE_WARNING'), gate('ACCEPTED'), gate('ERROR'), gate('NEEDS_REVIEW'),
      event('mode_divider', {is_intermediate: true}), {...user, kind: 'user_confirmation'},
      {role: 'assistant', kind: 'error', text: '执行失败', team_meta: {is_intermediate: true}},
    ];
    render([user, handoff, ...protectedItems.flatMap((item) => [item, handoff]), final]);
    for (let i = 0; i < protectedItems.length; i++) {
      assert.equal(at(2 + i * 2).parentNode, messages);
    }
    assert.equal(collectByClass(at(2 + (protectedItems.length - 1) * 2), 'team-step-details').length, 0);
    assert.equal(collectByClass(messages, 'team-orchestration-group').length, protectedItems.length + 1);

    task.team.status = 'running';
    render([user, handoff, step]);
    const details = at(2).children[0];
    assert.equal(group.open, true);
    assert.match(collectText(summary), /编排进行中.*2 项/);
    group.dispatch('toggle'); // Delayed echo of the default open.
    assert.equal(foldScope.readFoldExpanded(group.dataset.foldKey), undefined);
    summary.click();
    assert.equal(group.open, false);
    foldScope.renderConversation();
    assert.equal(group.open, false);
    at(2).scrollIntoView = () => {};
    assert.equal(foldScope.scrollToTeamServerMessage(2), true);
    assert.equal(foldScope.readFoldExpanded(group.dataset.foldKey), undefined);
    foldScope.renderConversation(); // Refresh can beat the jump's toggle event.
    group.dispatch('toggle');
    assert.equal(group.open, true);
    assert.equal(foldScope.readFoldExpanded(group.dataset.foldKey), undefined);
    assert.equal(details.open, true);
    assert.equal(foldScope.readFoldExpanded(details.dataset.foldKey), true);
    const thought = {role: 'assistant', phase: 'commentary', kind: 'thinking', text: '工具处理过程'};
    const tool = {...thought, kind: 'tool', text: '工具检查完成'};
    render([user, handoff, step, plan, thought, tool]);
    assert.equal(messages.children[1], group);
    assert.equal(group.open, true);
    assert.equal(at(2).children[0], details);
    assert.equal(details.open, true);
    assert.equal(at(5).className, 'process-entry');
    assert.match(collectText(summary), /编排进行中.*5 项/);
    render([user, handoff, {...step, text: '编排正文命中词 · 已更新'}, plan, thought, tool, final]);
    assert.equal(group.open, false); // The final reply can arrive before the idle status.
    group.dispatch('toggle');
    assert.equal(foldScope.readFoldExpanded(group.dataset.foldKey), false);
    task.team.status = 'idle';
    foldScope.renderConversation();
    assert.equal(group.open, false);
    const target = at(2);
    const updatedDetails = target.children[0];
    assert.equal(updatedDetails.open, true);
    assert.match(collectText(summary), /编排过程.*5 项/);

    foldScope.messageNodes.delete(group.dataset.foldKey);
    foldScope.renderConversation();
    [group] = collectByClass(messages, 'team-orchestration-group');
    [summary] = group.children;
    assert.equal(group.open, false);
    summary.click();
    foldScope.renderConversation();
    assert.equal(group.open, true);
    summary.click();
    updatedDetails.children[0].click();
    foldScope.renderConversation();
    assert.equal(group.open, false);
    assert.equal(updatedDetails.open, false);
    let scrolled = false;
    target.scrollIntoView = (options) => {
      assert.equal(group.open, true);
      assert.equal(updatedDetails.open, true);
      assert.equal(options.block, 'center');
      scrolled = true;
    };
    assert.equal(foldScope.scrollToTeamServerMessage(2, true), true);
    assert.ok(scrolled);
    foldScope.renderConversation();
    assert.equal(group.open, true);
    assert.equal(foldScope.readFoldExpanded(group.dataset.foldKey), true);
    assert.equal(foldScope.readFoldExpanded(updatedDetails.dataset.foldKey), true);
    assert.ok(target.classList.contains('team-gate-highlight'));
    foldScope.messageNodes.clear();
    foldScope.renderConversation();
    const [restoredGroup] = collectByClass(messages, 'team-orchestration-group');
    assert.equal(restoredGroup.open, true);
    assert.equal(at(2).children[0].open, true);

    // A body hit opens both details even when neither summary contains the search text.
    restoredGroup.children[0].click();
    at(2).children[0].children[0].click();
    vm.runInContext('chatSearchOpen = true', foldScope);
    assert.equal(foldScope.setChatSearchQuery('已更新', {scroll: false}), 1);
    assert.equal(restoredGroup.open, true);
    assert.equal(at(2).children[0].open, true);
    restoredGroup.dispatch('toggle');
    assert.equal(collectByClass(at(2), 'chat-search-hit')[0].textContent, '已更新');

    foldScope.setChatSearchQuery('');
    restoredGroup.children[0].click();
    const processDetails = at(4).querySelector('.process-details');
    assert.equal(processDetails.open, false);
    let processScrolled = false;
    at(5).scrollIntoView = () => {
      assert.equal(restoredGroup.open, true);
      assert.equal(processDetails.open, true);
      processScrolled = true;
    };
    assert.equal(foldScope.scrollToTeamServerMessage(5, true), true);
    assert.ok(processScrolled);

    render([user, handoff, final, user, thought, tool, final]);
    assert.equal(at(4).parentNode, messages);
    assert.equal(collectByClass(at(4), 'process-entry').length, 2);

    // A progress answer stays visible even when it also schedules a probe.
    const progressReply = {...event('role_reply', {
      is_intermediate: false, is_mid_turn_reply: true, probe_wait: {label: '继续盯盘'},
    }), text: '任务已完成 81%，接下来继续验证。'};
    const rejectedProbe = {role: 'system', phase: 'final_answer', text: '探针已退回',
      team_meta: {kind: 'probe_wait_rejected'}};
    render([user, progressReply, rejectedProbe, step]);
    const [probeCorrectionGroup] = collectByClass(messages, 'team-orchestration-group');
    assert.deepEqual(messages.children, [at(0), at(1), probeCorrectionGroup]);
    assert.doesNotMatch(at(1).className, /\bteam-step-folded\b/);
    assert.equal(collectByClass(at(1), 'team-step-details').length, 0);
    assert.ok(collectText(at(1)).includes(progressReply.text));
    assert.deepEqual(probeCorrectionGroup.children[1].children, [at(2), at(3)]);
    assert.match(collectText(probeCorrectionGroup.children[0]), /编排过程.*2 项/);
    assert.equal(probeCorrectionGroup.open, false);

    // Start/done remain visible; no probe event may close a live orchestration fold.
    for (const kind of ['probe_wait_start', 'probe_wait_done', 'probe_wait_rejected']) {
      for (const role of ['system', 'assistant']) {
        for (const metadata of [{team_meta: {kind}}, {kind}, {kind, team_meta: {kind: 'role_reply'}}]) {
          const probeEvent = {role, phase: 'final_answer', text: kind, ...metadata};
          assert.equal(foldScope.hasTeamFinalReplyAfter([{items: [probeEvent]}], 0), false);
        }
      }
    }
    assert.equal(foldScope.hasTeamFinalReplyAfter([{items: [progressReply]}], 0), true);
    task.team.status = 'running';
    for (const kind of ['probe_wait_start', 'probe_wait_done']) {
      render([user, handoff, step, event(kind)]);
      assert.equal(at(3).parentNode, messages);
      assert.equal(collectByClass(messages, 'team-orchestration-group')[0].open, true);
    }
    task.team.status = 'idle';

    vm.runInContext(legacy('task-row.js'), foldScope);
    const rulingBar = makeConversationEl('section');
    foldScope.$ = id => id === 'team-gate-ruling-bar' ? rulingBar : id === 'messages' ? messages : null;
    const labels = [];
    foldScope.renderList = () => labels.push(foldScope.taskStatusLabel(task));
    foldScope.showTask = () => foldScope.renderTeamGateRulingBar(task);
    const gateEvent = (verdict, round, timestamp) => ({
      ...event('gate', {gate_verdict: verdict, round}), timestamp,
    });
    const warning = (round, promptAt) => {
      task.team.final_gate_state = {status: 'fuse_warning', round};
      task.last_error = '终验门禁熔断，待人工裁决。';
      task.prompt_at = promptAt;
    };
    const accepted = gateEvent('ACCEPTED', 3, 110);
    warning(3, 100);
    render([user, gateEvent('FUSE_WARNING', 3, 105)]);
    foldScope.showTask();
    assert.equal(rulingBar.hidden, false);
    render([...foldScope.serverMessages, accepted]);
    assert.ok(findElement(messages, el => el.className === 'team-gate-card is-accepted'));
    assert.equal(rulingBar.hidden, true);
    assert.equal(task.team.final_gate_state.status, 'accepted');
    assert.equal(task.last_error, undefined);
    assert.deepEqual(labels, ['已完成']);

    warning(4, 100);
    foldScope.showTask();
    render([user, accepted]);
    assert.equal(task.team.final_gate_state.status, 'fuse_warning');
    assert.equal(rulingBar.hidden, false);
    assert.deepEqual(labels, ['已完成']);
    warning(3, 120);
    render([user, accepted]);
    foldScope.showTask();
    assert.equal(rulingBar.hidden, false, 'a cached acceptance cannot resolve a subsequent turn with the same round');

    warning(3, 100);
    const pass = gateEvent('PASS', undefined, 110);
    render([user, pass]);
    assert.equal(task.team.final_gate_state.status, 'fuse_warning', 'round-less results require a matching warning');
    render([user, gateEvent('FUSE_WARNING', 3, 105), pass]);
    assert.equal(task.team.final_gate_state.status, 'pass');
    assert.equal(rulingBar.hidden, true);
    warning(4, 100);
    render([user, pass, gateEvent('FUSE_WARNING', 4, 115)]);
    foldScope.showTask();
    assert.equal(rulingBar.hidden, false);
  }

  const planningReply = {
    role: 'assistant', phase: 'final_answer', text: '方案已完成',
    turn_metrics: {tokens: 600, duration_ms: 12000},
    team_meta: {
      kind: 'role_reply', role_id: 'architect', mention: '3-1', role_name: '高级架构师', host: 'antigravity',
      effective_level: '3-1', role_level: '2-2', level: '1-2', phase_label: '方案规划', action_mode: 'review',
    },
  };
  const reviewReply = {
    role: 'assistant', phase: 'final_answer', text: '审查已完成',
    turn_metrics: {tokens: 400, duration_ms: 8000},
    team_meta: {
      kind: 'role_reply', role_id: 'specialist', mention: '2-2', role_name: '方向骨干', host: 'antigravity',
      role_level: '2-2', action_mode: 'review', is_intermediate: true,
    },
  };
  const replyHead = collectByClass(sandbox.messageNode(planningReply), 'message-head')[0];
  assert.deepEqual(roleBadges(replyHead), ['3-1']);
  assert.deepEqual(actionBadges(replyHead), ['方案规划']);
  assert.doesNotMatch(collectText(collectByClass(replyHead, 'msg-team-model-tag')[0]), /方案规划/);
  const reviewSummary = collectByClass(sandbox.messageNode(reviewReply), 'team-step-summary')[0];
  assert.deepEqual(roleBadges(reviewSummary), ['2-2']);
  assert.deepEqual(actionBadges(reviewSummary), ['代码审查']);

  sandbox.tasks = [levelTask];
  const plan = {kind: 'plan', stages: [
    {role_id: 'architect', mention: '3-1', phase_label: '方案规划'},
    {role_id: 'specialist', mention: '2-2', effective_level: '2-2', action_mode: 'review'},
  ]};
  const levelPlanCard = sandbox.renderTeamEventCard({team_meta: plan}, levelTask.session_id);
  assert.deepEqual(roleBadges(levelPlanCard), ['3-1', '2-2']);
  assert.deepEqual(actionBadges(levelPlanCard), ['方案规划', '代码审查']);
  const levelHandoffCard = sandbox.renderTeamEventCard({
    team_meta: {kind: 'handoff', from_mention: '3-1', to_mention: '2-2', effective_level: '2-2', action_mode: 'review'},
  }, levelTask.session_id);
  assert.deepEqual(roleBadges(levelHandoffCard), ['3-1', '2-2']);
  assert.deepEqual(actionBadges(levelHandoffCard), ['代码审查']);
  for (const [fromMeta, expected] of [
    [{from_effective_level: '1-2', from_role_level: '2-1', from_level: '2-2'}, '1-2'],
    [{from_role_level: '2-1', from_level: '2-2'}, '2-1'],
    [{from_level: '2-2'}, '2-2'],
  ]) {
    const card = sandbox.renderTeamEventCard({
      team_meta: {kind: 'handoff', from_role_id: 'architect', to_mention: '2-2', ...fromMeta},
    }, levelTask.session_id);
    assert.deepEqual(roleBadges(card), [expected, '2-2']);
  }
  const plannedNodes = sandbox.buildTeamFlowModel(levelTask, [{team_meta: plan}]).nodes.filter((n) => n.state === 'pending');
  assert.deepEqual([...plannedNodes.map((n) => n.level)], ['3-1', '2-2']);
  assert.deepEqual([...plannedNodes.map((n) => n.phase_label)], ['方案规划', '代码审查']);

  const levelFlowBar = makeEl('section');
  const prevLevelDollar = sandbox.$;
  sandbox.$ = (id) => id === 'team-flow-bar' ? levelFlowBar : prevLevelDollar(id);
  sandbox.serverMessages = [{role: 'user'}, planningReply, reviewReply];
  const levelModel = sandbox.buildTeamFlowModel(levelTask, sandbox.serverMessages);
  assert.equal(levelModel.roleTokenStats[0].duration_ms, 12000);
  const doneLevelNodes = levelModel.nodes.filter((n) => n.state === 'done');
  assert.deepEqual([...doneLevelNodes.map((n) => n.level)], ['3-1', '2-2']);
  const firstNode = doneLevelNodes[0];
  const firstNodeKey = sandbox.buildTeamFlowNodesKey([firstNode]);
  assert.notEqual(sandbox.buildTeamFlowNodesKey([{...firstNode, level: '2-2'}]), firstNodeKey);
  assert.notEqual(sandbox.buildTeamFlowNodesKey([{...firstNode, phase_label: '代码审查'}]), firstNodeKey);

  sandbox.renderTeamFlowBar(levelTask);
  expandFlowBar(levelFlowBar);
  const renderedDone = collectByClass(levelFlowBar, 'team-flow-node').filter((node) => node.className.includes('is-done'));
  const standbyNodes = collectByClass(levelFlowBar, 'team-flow-node').filter((node) => node.className.includes('is-standby'));
  assert.deepEqual(renderedDone.map(roleBadges), [['3-1'], ['2-2']]);
  assert.deepEqual(renderedDone.map(actionBadges), [['方案规划'], ['代码审查']]);
  assert.deepEqual(standbyNodes.map(roleBadges), [['1-2'], ['2-1'], ['1-2']]);
  const levelStats = collectByClass(levelFlowBar, 'team-flow-token-item');
  assert.deepEqual(levelStats.map(roleBadges), [['3-1'], ['2-2']]);
  assert.deepEqual(levelStats.map(actionBadges), [['方案规划'], ['代码审查']]);

  // The same turn and token totals may be polled again with updated level and action metadata.
  sandbox.serverMessages[2] = {
    ...reviewReply, team_meta: {...reviewReply.team_meta, effective_level: '1-2', action_mode: 'code'},
  };
  sandbox.renderTeamFlowBar(levelTask);
  const updatedStats = collectByClass(levelFlowBar, 'team-flow-token-item');
  assert.deepEqual(updatedStats.map(roleBadges), [['3-1'], ['1-2']]);
  assert.deepEqual(updatedStats.map(actionBadges), [['方案规划'], ['轻量修改']]);

  const specialistReply = {...reviewReply, team_meta: {...reviewReply.team_meta, effective_level: '1-2'}};
  for (const [stepOverride, expectedLevel, expectedAction] of [
    [{}, '1-2', '代码审查'],
    [{action_mode: 'research'}, '2-2', ''],
    [{effective_level: '3-1'}, '2-2', ''],
  ]) {
    const middle = {...specialistReply, team_meta: {...specialistReply.team_meta, ...stepOverride}};
    sandbox.serverMessages = [{role: 'user'}, specialistReply, middle, specialistReply];
    sandbox.renderTeamFlowBar(levelTask);
    for (const metric of ['token', 'duration']) {
      const [row] = collectByClass(levelFlowBar, `team-flow-${metric}-item`);
      assert.deepEqual(roleBadges(row), [expectedLevel]);
      assert.deepEqual(actionBadges(row), expectedAction ? [expectedAction] : []);
      assert.match(row.title, /3 棒/);
    }
  }

  sandbox.serverMessages = [];
  for (const [checkpoint, expectedLevel, expectedAction] of [
    [{level: '2-1', phase_label: '方案规划', routing_meta: {level: '1-2', action_mode: 'code'}}, '1-2', '轻量修改'],
    [{action_mode: 'code', routing_meta: {level: '1-2'}}, '1-2', '轻量修改'],
    [{level: '1-2', routing_meta: {action_mode: 'code'}}, '1-2', '轻量修改'],
    [{action_mode: 'review'}, '2-2', '代码审查'],
  ]) {
    const pausedTask = {...levelTask, team: {...levelTask.team, status: 'paused_checkpoint', checkpoint: {
      kind: 'harness_unavailable', blocked_role_id: 'specialist', ...checkpoint,
    }}};
    sandbox.renderTeamFlowBar(pausedTask);
    const pausedNode = collectByClass(levelFlowBar, 'team-flow-node').find((node) => node.className.includes('is-paused'));
    assert.deepEqual(roleBadges(pausedNode), [expectedLevel]);
    assert.deepEqual(actionBadges(pausedNode), [expectedAction]);
  }

  const liveLevels = {...levelTask, team: {...levelTask.team, status: 'running', active_roles: [
    {role_id: 'specialist', effective_level: '2-2', phase_label: '代码审查'},
    {role_id: 'junior', effective_level: '1-2', action_mode: 'research'},
  ]}};
  sandbox.serverMessages = [];
  sandbox.renderTeamFlowBar(liveLevels);
  const activeLevelNodes = collectByClass(levelFlowBar, 'team-flow-node').filter((node) => node.className.includes('is-active'));
  assert.deepEqual(activeLevelNodes.map(roleBadges), [['2-2'], ['1-2']]);
  assert.deepEqual(activeLevelNodes.map(actionBadges), [['代码审查'], ['只读调研']]);
  assert.deepEqual(collectByClass(levelFlowBar, 'team-flow-parallel-pill').map(roleBadges), [['2-2'], ['1-2']]);
  // Default entry and highest coordinator are distinct standby roles.
  const escalationTask = {...levelTask, team: {...levelTask.team, entry_role: '2-2', coordinator_role: '3-1'}};
  sandbox.tasks = [escalationTask];
  sandbox.serverMessages = [];
  sandbox.renderTeamFlowBar(escalationTask);
  const standbyLabels = () => collectByClass(levelFlowBar, 'team-flow-node-subtext').map((n) => n.textContent);
  assert.deepEqual(standbyLabels(), ['按需委派', '按需委派', '@2-2 · 一线入口', '@3-1 · 最高总控', '按需委派']);
  for (const entry of ['', 'architect']) {
    sandbox.renderTeamFlowBar({...escalationTask, team: {...escalationTask.team, entry_role: entry}});
    assert.ok(!standbyLabels().some((label) => label.includes('一线入口')));
    assert.ok(standbyLabels().includes('@3-1 · 最高总控'));
  }

  const escalationEvent = {
    role: 'assistant', text: '交接跨端改动',
    team_meta: {kind: 'handoff', from_mention: '2-2', to_mention: '3-1'},
  };
  for (const marker of [
    {escalated: true, phase_label: '方案规划'},
    {action_mode: 'escalate'},
    {phase_label: '升级总控'},
  ]) {
    const event = {...escalationEvent, team_meta: {...escalationEvent.team_meta, ...marker}};
    const card = sandbox.renderTeamEventCard(event, escalationTask.session_id);
    assert.match(card.className, /\bis-escalate\b/);
    assert.deepEqual(roleBadges(card), ['2-2', '3-1']);
    assert.deepEqual(collectByClass(card, 'team-escalate-badge').map((n) => n.textContent), ['升级总控']);
    const model = sandbox.buildTeamFlowModel(escalationTask, [{role: 'user'}, reviewReply, event, planningReply]);
    assert.equal(model.nodes.find((node) => node.type === 'arrow').escalate, true);
    const summary = makeEl('summary');
    sandbox.decorateTeamStepSummary(summary, {...reviewReply, team_meta: {...reviewReply.team_meta, ...marker}});
    assert.deepEqual(roleBadges(summary), ['2-2']);
    assert.deepEqual(actionBadges(summary), ['升级总控']);
    const head = makeEl();
    sandbox.decorateTeamAssistantHead(head, makeEl(), {...planningReply, team_meta: {
      ...planningReply.team_meta, phase_label: '', ...marker,
    }}, false);
    assert.deepEqual(roleBadges(head), ['3-1']);
    assert.deepEqual(actionBadges(head), ['升级总控']);
  }

  const escalatedHandoff = {...escalationEvent, team_meta: {...escalationEvent.team_meta, escalated: true}};
  sandbox.serverMessages = [{role: 'user'}, reviewReply, escalationEvent, planningReply];
  sandbox.renderTeamFlowBar(escalationTask);
  const [initialArrow] = collectByClass(levelFlowBar, 'team-flow-arrow');
  assert.equal(initialArrow.textContent, '→');
  sandbox.serverMessages[2] = escalatedHandoff;
  sandbox.renderTeamFlowBar(escalationTask);
  const [escalationArrow] = collectByClass(levelFlowBar, 'team-flow-arrow');
  assert.notEqual(escalationArrow, initialArrow);
  assert.match(escalationArrow.className, /\bis-escalate\b/);
  assert.equal(escalationArrow.textContent, '升级总控 →');
  assert.equal(escalationArrow.title, '升级总控 · 交接跨端改动');
  const arrow = {type: 'arrow', title: escalationArrow.title};
  assert.notEqual(sandbox.buildTeamFlowNodesKey([arrow]), sandbox.buildTeamFlowNodesKey([{...arrow, escalate: true}]));
  const [takeoverNode] = collectByClass(levelFlowBar, 'team-flow-node').filter((node) => node.className.includes('is-escalate'));
  assert.deepEqual(roleBadges(takeoverNode), ['3-1']);
  assert.deepEqual(actionBadges(takeoverNode), ['升级总控']);
  sandbox.renderTeamFlowBar(escalationTask);
  assert.equal(collectByClass(levelFlowBar, 'team-flow-arrow')[0], escalationArrow, '升级元数据未变时复用流转箭头');

  sandbox.serverMessages.pop();
  for (const teamState of [
    {status: 'running', active_role_id: 'architect'},
    {status: 'paused_checkpoint', checkpoint: {blocked_role_id: 'architect'}},
  ]) {
    sandbox.renderTeamFlowBar({...escalationTask, team: {...escalationTask.team, ...teamState}});
    assert.equal(collectByClass(levelFlowBar, 'team-flow-arrow')[0].textContent, '升级总控 →');
    const [node] = collectByClass(levelFlowBar, 'team-flow-node').filter((node) => node.className.includes('is-escalate'));
    assert.deepEqual(roleBadges(node), ['3-1']);
    assert.deepEqual(actionBadges(node), ['升级总控']);
  }
  sandbox.serverMessages[2] = escalationEvent;
  sandbox.renderTeamFlowBar({...escalationTask, team: {...escalationTask.team, status: 'running', active_role_id: 'architect'}});
  assert.equal(collectByClass(levelFlowBar, 'team-flow-arrow')[0].textContent, '→');
  assert.deepEqual(collectByClass(levelFlowBar, 'team-escalate-badge'), []);
  sandbox.$ = prevLevelDollar;

  const guardConfig = sandbox.defaultFallbackTeamConfig();
  assert.equal(guardConfig.max_role_cycles, 3);
  assert.equal(guardConfig.stage_budget_minutes, 90);
  assert.equal(guardConfig.stage_budget_uncached_tokens, 10000000);
  const mergedBudgetDetail = {team: {enabled: true, slim: true, roles: []}};
  sandbox.mergeSessionTeamDetail(mergedBudgetDetail, {
    stamp: {content: null}, team: {enabled: true, roles: [], stage_budget_minutes: 0, stage_budget_uncached_tokens: 3500000},
  });
  assert.equal(mergedBudgetDetail.team.stage_budget_minutes, 0);
  assert.equal(mergedBudgetDetail.team.stage_budget_uncached_tokens, 3500000);
  delete guardConfig.max_role_cycles;
  const guardEditor = sandbox.buildCompactTeamEditor(guardConfig, () => {});
  const [cycleLabel, hopsLabel] = collectByClass(guardEditor, 'draft-team-limit-item');
  assert.match(cycleLabel.title, /返修闭环连续无实质进展/);
  assert.equal(hopsLabel.title, '有实际产出的推进波次不扣减该预算；仅失败、空写或返修波次计入（1–40 波），触顶后可一键追加');
  assert.equal(cycleLabel.children[0].textContent, '连续无进展熔断');
  assert.equal(hopsLabel.children[0].textContent, '非产出波次预算');
  assert.equal(hopsLabel.children[2].textContent, '波');
  const cycleInput = cycleLabel.children[1];
  assert.equal(cycleInput.value, '3');
  cycleInput.value = '0';
  cycleInput.dispatch('input');
  assert.equal(guardConfig.max_role_cycles, 0);
  const hopsInput = hopsLabel.children[1];
  assert.equal(hopsInput.min, '1');
  assert.equal(hopsInput.max, '40');
  for (const blank of ['', '   ']) {
    guardConfig.max_role_cycles = 0;
    guardConfig.max_hops = 9;
    cycleInput.value = blank;
    cycleInput.dispatch('input');
    hopsInput.value = blank;
    hopsInput.dispatch('input');
    assert.equal(guardConfig.max_role_cycles, 3);
    assert.equal(guardConfig.max_hops, 20);
  }

  for (const [field, max, step, fallback, scale] of [
    ['stage_budget_minutes', '1440', '1', 90, 1],
    ['stage_budget_uncached_tokens', '100', '0.5', 10000000, 1000000],
  ]) {
    const input = findElement(guardEditor, el => el.dataset?.teamField === field);
    assert.equal(input.min, '0');
    assert.equal(input.max, max);
    assert.equal(input.step, step);
    for (const [value, expected] of [['0', 0], ['3.5', Math.round(3.5 * scale)], ['9999', Number(max) * scale], ['-1', 0], ['', fallback], ['bad', fallback]]) {
      input.value = value;
      input.dispatch('input');
      assert.equal(guardConfig[field], expected);
    }
  }

  // 8. `hop_limit_guard` and `convergence_guard` checkpoint UI, summaries, and flow-model paused states
  const hopLimitTask = {
    session_id: 'team-hop',
    provider: 'codex',
    status: 'completed',
    team: {
      enabled: true,
      name: '动态多角色协作',
      mode: 'dynamic',
      status: 'paused_checkpoint',
      roles: [
        {id: 'lead', mention: 'lead', name: '主控架构师', host: 'codex', color: 'violet'},
        {id: 'coder', mention: 'coder', name: '编码工程师', host: 'codex', color: 'blue'},
      ],
      checkpoint: {
        checkpoint_id: 'cp-hop-1',
        kind: 'hop_limit_guard',
        next_role_id: 'coder',
        next_role_name: '编码工程师',
        next_role_mention: 'coder',
        hop_count: 20,
        hop_limit: 20,
        pending_count: 2,
        reason: '本轮已达到 20 波调度上限，仍有 2 项待派发任务。',
      },
    },
  };
  sandbox.tasks = [hopLimitTask];

  const hopCard = sandbox.renderTeamEventCard({
    role: 'assistant',
    text: '本轮已达到 20 波调度上限，仍有 2 项待派发任务。',
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'hop_limit_guard',
      checkpoint_id: 'cp-hop-1',
      next_role_id: 'coder',
      next_role_name: '编码工程师',
      next_role_mention: 'coder',
      hop_count: 20,
      hop_limit: 20,
      pending_count: 2,
      reason: '本轮已达到 20 波调度上限，仍有 2 项待派发任务。',
    },
  }, 'team-hop');
  assert.match(hopCard.className, /team-checkpoint-card is-warning/);
  assert.equal(
    collectByClass(hopCard, 'team-checkpoint-title')[0].textContent,
    '非产出波次预算已达上限（20/20 波）· 确认是否追加（@coder）',
  );
  assert.match(collectText(hopCard), /本轮已达到 20 波调度上限，仍有 2 项待派发任务。/);
  const hopBtns = collectButtons(hopCard);
  assert.equal(hopBtns.length, 1);
  assert.equal(hopBtns[0].className, 'send');
  assert.equal(hopBtns[0].textContent, '放行继续执行（@coder）');

  fetchCalls.length = 0;
  hopBtns[0].click();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, '/api/sessions/team-hop/team');
  assert.deepEqual(fetchCalls[0].opts.body, {
    action: 'continue_checkpoint',
    note: '',
    checkpoint_id: 'cp-hop-1',
  });

  const hopFallbackCard = sandbox.renderTeamEventCard({
    role: 'assistant',
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'hop_limit_guard',
      checkpoint_id: 'cp-hop-1',
      next_role_mention: 'coder',
    },
  }, 'team-hop');
  assert.equal(
    collectByClass(hopFallbackCard, 'team-checkpoint-title')[0].textContent,
    '非产出波次预算已达上限 · 确认是否追加（@coder）',
  );
  assert.match(
    collectText(hopFallbackCard),
    /本轮非产出波次预算已达上限，已保留待派发任务等待你确认追加。/,
  );

  // Historical hop_limit_guard card hides its action button
  sandbox.tasks = [{
    ...hopLimitTask,
    team: {...hopLimitTask.team, checkpoint: {...hopLimitTask.team.checkpoint, checkpoint_id: 'cp-hop-2'}},
  }];
  const historicalHopCard = sandbox.renderTeamEventCard({
    role: 'assistant',
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'hop_limit_guard',
      checkpoint_id: 'cp-hop-1',
      next_role_mention: 'coder',
      hop_count: 20,
      hop_limit: 20,
    },
  }, 'team-hop');
  assert.equal(collectButtons(historicalHopCard).length, 0);

  sandbox.tasks = [{...hopLimitTask, team: {...hopLimitTask.team, status: 'running'}}];
  const resumedHopCard = sandbox.renderTeamEventCard({
    role: 'assistant',
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'hop_limit_guard',
      checkpoint_id: 'cp-hop-1',
      next_role_mention: 'coder',
      hop_count: 20,
      hop_limit: 20,
    },
  }, 'team-hop');
  assert.equal(collectButtons(resumedHopCard).length, 0);

  // `teamStateSummaryText` for hop_limit_guard, convergence_guard, and preserved kinds
  assert.equal(
    sandbox.teamStateSummaryText(hopLimitTask),
    '本轮非产出波次已消耗 20/20 波预算并已暂停，点击上方「放行继续执行」可继续派发 @coder，或在下方输入指令收口。',
  );
  assert.equal(
    sandbox.teamStateSummaryText({
      ...hopLimitTask,
      team: {
        ...hopLimitTask.team,
        checkpoint: {checkpoint_id: 'cp-hop-nolimit', kind: 'hop_limit_guard', next_role_mention: 'coder'},
      },
    }),
    '本轮非产出波次已消耗完当前预算并已暂停，点击上方「放行继续执行」可继续派发 @coder，或在下方输入指令收口。',
  );
  assert.equal(
    sandbox.teamStateSummaryText({
      ...hopLimitTask,
      team: {
        ...hopLimitTask.team,
        checkpoint: {checkpoint_id: 'cp-hop-minimal', kind: 'hop_limit_guard'},
      },
    }),
    '本轮非产出波次已消耗完当前预算并已暂停，点击上方「放行继续执行」可继续执行待派发任务，或在下方输入指令收口。',
  );

  const convergenceTask = {
    ...hopLimitTask,
    team: {
      ...hopLimitTask.team,
      checkpoint: {
        checkpoint_id: 'cp-conv-1',
        kind: 'convergence_guard',
        next_role_id: 'coder',
        next_role_name: '编码工程师',
        next_role_mention: 'coder',
        stall_count: 3,
        stall_kind: 'role_stall',
        reason: '编码工程师连续 3 轮未产生实质新进展。',
      },
    },
  };
  assert.equal(
    sandbox.teamStateSummaryText(convergenceTask),
    '角色 @coder 连续 3 轮未见新进展已自动暂停，可点击上方「继续执行下一轮」放行，或在下方输入指令收口。',
  );
  assert.equal(
    sandbox.teamStateSummaryText({
      ...convergenceTask,
      team: {
        ...convergenceTask.team,
        checkpoint: {kind: 'convergence_guard', next_role_name: '编码工程师'},
      },
    }),
    '角色「编码工程师」连续多轮未见新进展已自动暂停，可点击上方「继续执行下一轮」放行，或在下方输入指令收口。',
  );
  assert.equal(
    sandbox.teamStateSummaryText({
      ...convergenceTask,
      team: {
        ...convergenceTask.team,
        checkpoint: {kind: 'convergence_guard'},
      },
    }),
    '当前角色连续多轮未见新进展已自动暂停，可点击上方「继续执行下一轮」放行，或在下方输入指令收口。',
  );
  assert.equal(
    sandbox.teamStateSummaryText({
      ...hopLimitTask,
      team: {
        ...hopLimitTask.team,
        checkpoint: {kind: 'stage_confirm', completed_role_name: '架构设计', next_role_mention: 'coder'},
      },
    }),
    '阶段「架构设计」已完成，可点击上方「确认并继续」交由 @coder，或在下方补充说明。',
  );

  // `buildTeamFlowModel` paused node subtext, next_role_id fallback, and headlines
  sandbox.serverMessages = [];
  const hopFlowModel = sandbox.buildTeamFlowModel(hopLimitTask, []);
  const hopPausedNode = hopFlowModel.nodes.find((n) => n.state === 'paused');
  assert.equal(hopPausedNode.role_id, 'coder');
  assert.equal(hopPausedNode.subtext, '预算触顶 · 待追加');
  assert.equal(hopFlowModel.headline, '已暂停：本轮非产出波次预算已达上限，待确认追加放行「编码工程师」');

  for (const scenario of [
    {
      fields: {hop_limit_kind: 'budget', hop_count: 20, hop_limit: 20, total_hop_count: 36},
      title: '非产出波次预算已达上限（20/20 波，累计 36 波）· 确认是否追加（@coder）',
      detail: '本轮非产出波次预算已达上限，已保留待派发任务等待你确认追加。',
      summary: '有效产出波次已免扣预算（累计 36 波），本轮非产出波次已消耗 20/20 波预算并已暂停',
      subtext: '预算触顶 · 待追加',
      headline: '已暂停：本轮非产出波次预算已达上限，待确认追加放行「编码工程师」',
    },
    {
      fields: {hop_limit_kind: 'safety_cap', hop_count: 80, hop_limit: 80, total_hop_count: 80},
      title: '累计执行已达安全上限（80/80 波）· 确认是否继续（@coder）',
      detail: '本轮累计执行已达安全上限，已保留待派发任务等待你确认追加执行窗口。',
      summary: '本轮累计已执行 80/80 波并已暂停',
      subtext: '安全上限触顶 · 待追加',
      headline: '已暂停：本轮累计执行已达安全上限，待确认追加放行「编码工程师」',
    },
    {
      fields: {
        hop_limit_kind: 'stage_budget',
        hop_count: 6,
        hop_limit: 20,
        total_hop_count: 8,
        stage_exec_secs: 5406.1,
        stage_uncached_tokens: 1680525,
      },
      title: '阶段非缓存输入已达兜底上限（已执行 90 分钟，非缓存输入 1.68M，累计 8 波）· 确认是否继续（@coder）',
      detail: '本阶段累计非缓存 Token 已达高额兜底上限，已保留待派发任务等待你确认是否继续。',
      summary: '本阶段非缓存输入已达兜底上限（已执行 90 分钟，非缓存输入 1.68M，累计 8 波）并已暂停',
      subtext: '高额 Token 兜底 · 待确认',
      headline: '已暂停：本阶段非缓存输入已达高额兜底上限，待确认继续放行「编码工程师」',
    },
    {
      fields: {
        hop_limit_kind: 'stage_budget',
        hop_count: 1,
        hop_limit: 20,
        stage_exec_secs: 15,
        stage_uncached_tokens: 10000000,
      },
      title: '阶段非缓存输入已达兜底上限（已执行 <1 分钟，非缓存输入 10.00M）· 确认是否继续（@coder）',
      detail: '本阶段累计非缓存 Token 已达高额兜底上限，已保留待派发任务等待你确认是否继续。',
      summary: '本阶段非缓存输入已达兜底上限（已执行 <1 分钟，非缓存输入 10.00M）并已暂停',
      subtext: '高额 Token 兜底 · 待确认',
      headline: '已暂停：本阶段非缓存输入已达高额兜底上限，待确认继续放行「编码工程师」',
    },
    {
      fields: {
        hop_limit_kind: 'stage_budget',
        hop_count: 6,
        hop_limit: 20,
      },
      title: '阶段非缓存输入已达兜底上限 · 确认是否继续（@coder）',
      detail: '本阶段累计非缓存 Token 已达高额兜底上限，已保留待派发任务等待你确认是否继续。',
      summary: '本阶段非缓存输入已达兜底上限并已暂停',
      subtext: '高额 Token 兜底 · 待确认',
      headline: '已暂停：本阶段非缓存输入已达高额兜底上限，待确认继续放行「编码工程师」',
    },
  ]) {
    const checkpoint = {...hopLimitTask.team.checkpoint, reason: '', ...scenario.fields};
    const pausedTask = {...hopLimitTask, team: {...hopLimitTask.team, checkpoint}};
    sandbox.tasks = [pausedTask];
    const card = sandbox.renderTeamEventCard({
      role: 'assistant',
      team_meta: {...checkpoint, kind: 'checkpoint', checkpoint_kind: checkpoint.kind},
    }, pausedTask.session_id);
    assert.equal(collectByClass(card, 'team-checkpoint-title')[0].textContent, scenario.title);
    assert.equal(collectByClass(card, 'team-checkpoint-body')[0].children[1].textContent, scenario.detail);
    assert.equal(collectButtons(card)[0].textContent, '放行继续执行（@coder）');
    const bypassButtons = collectButtons(card).filter(btn => btn.dataset.action === 'bypass-stage-budget');
    assert.equal(bypassButtons.length, scenario.fields.hop_limit_kind === 'stage_budget' ? 1 : 0);
    if (bypassButtons.length) {
      assert.equal(bypassButtons[0].textContent, '本轮不再拦截');
      assert.equal(bypassButtons[0].className, 'subtle-button');
    }
    assert.equal(
      sandbox.teamStateSummaryText(pausedTask),
      `${scenario.summary}，点击上方「放行继续执行」可继续派发 @coder，或在下方输入指令收口。`,
    );
    const flow = sandbox.buildTeamFlowModel(pausedTask, []);
    assert.equal(flow.nodes.find((n) => n.state === 'paused').subtext, scenario.subtext);
    assert.equal(flow.headline, scenario.headline);
    if (scenario.fields.hop_limit_kind === 'stage_budget') {
      assert.equal(sandbox.teamHopTotalWithExemptProgress(checkpoint), 0);
      assert.doesNotMatch(scenario.title, /非产出波次预算已达上限/);
    }
  }
  assert.equal(
    sandbox.formatTeamStageBudgetSummary({stage_exec_secs: 29, stage_uncached_tokens: 9999}),
    '已执行 <1 分钟，非缓存输入 <0.01M',
  );
  assert.equal(
    sandbox.formatTeamStageBudgetSummary({stage_exec_secs: 30, stage_uncached_tokens: 10000}),
    '已执行 1 分钟，非缓存输入 0.01M',
  );
  const durationNoticeEl = sandbox.renderTeamEventCard({
    role: 'assistant',
    text: '本阶段已持续执行 92 分钟（非缓存输入 1.20M），仍在继续推进。',
    team_meta: {kind: 'stage_duration_notice', window: 1},
  }, hopLimitTask.session_id);
  assert.equal(durationNoticeEl.className, 'team-mode-divider team-duration-notice');
  assert.equal(durationNoticeEl.dataset.noticeKind, 'stage_duration_notice');
  assert.match(collectText(durationNoticeEl), /已持续执行 92 分钟/);
  assert.equal(collectButtons(durationNoticeEl).length, 0);

  // Also verify role resolution via `next_role_id` when mention/name are omitted
  const hopByIdModel = sandbox.buildTeamFlowModel({
    ...hopLimitTask,
    team: {
      ...hopLimitTask.team,
      checkpoint: {kind: 'hop_limit_guard', next_role_id: 'coder'},
    },
  }, []);
  const hopByIdNode = hopByIdModel.nodes.find((n) => n.state === 'paused');
  assert.equal(hopByIdNode.role_id, 'coder');
  assert.equal(hopByIdNode.role_name, '编码工程师');
  assert.equal(hopByIdNode.mention, 'coder');
  assert.equal(hopByIdNode.subtext, '预算触顶 · 待追加');

  const convFlowModel = sandbox.buildTeamFlowModel(convergenceTask, []);
  const convPausedNode = convFlowModel.nodes.find((n) => n.state === 'paused');
  assert.equal(convPausedNode.role_id, 'coder');
  assert.equal(convPausedNode.subtext, '连续无进展 · 已止损');
  assert.equal(convFlowModel.headline, '已暂停：「编码工程师」连续无进展已止损，等待介入或放行');

  sandbox.tasks = [convergenceTask];
  const convergenceCard = sandbox.renderTeamEventCard({
    role: 'assistant',
    team_meta: {
      ...convergenceTask.team.checkpoint,
      kind: 'checkpoint',
      checkpoint_kind: 'convergence_guard',
    },
  }, 'team-hop');
  assert.equal(collectByClass(convergenceCard, 'team-checkpoint-title')[0].textContent,
    '连续 3 轮无进展 · 已暂停（@coder）');
  assert.ok(collectText(convergenceCard).includes(convergenceTask.team.checkpoint.reason));
  const convergenceButtons = collectButtons(convergenceCard);
  assert.deepEqual(convergenceButtons.map((btn) => btn.textContent), ['继续执行下一轮（@coder）']);
  fetchCalls.length = 0;
  convergenceButtons[0].click();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, '/api/sessions/team-hop/team');
  assert.deepEqual(fetchCalls[0].opts.body, {
    action: 'continue_checkpoint',
    note: '',
    checkpoint_id: 'cp-conv-1',
  });

  const stallTrace = [
    {round: 4, role_id: 'operator', role_mention: 'operator', outcome: 'fail', summary: '夹具缺少初始化数据'},
    {round: 5, role_id: 'operator', role_mention: 'operator', outcome: 'pass', summary: '桌面端核对通过'},
    {round: 6, role_id: 'operator', role_mention: 'operator', outcome: 'partial', summary: '新增通过用例，剩余断言待修复'},
    {round: 7, role_id: 'operator', role_mention: 'operator', outcome: 'repeat', summary: '<img src=x> 无新截图'},
    {round: 8, outcome: 'unknown', summary: '无效条目'},
  ];
  const traceMeta = {...convergenceTask.team.checkpoint, kind: 'checkpoint', checkpoint_kind: 'convergence_guard'};
  const traceCheckpoint = {...convergenceTask.team.checkpoint, stall_trace: stallTrace};
  sandbox.tasks = [{...convergenceTask, team: {...convergenceTask.team, checkpoint: traceCheckpoint}}];
  const renderTraceCard = (meta) => sandbox.renderTeamEventCard({role: 'assistant', team_meta: meta}, 'team-hop');
  for (const card of [renderTraceCard({...traceMeta, stall_trace: stallTrace}), renderTraceCard(traceMeta)]) {
    assert.equal(collectByClass(card, 'team-checkpoint-trace-title')[0].textContent, '最近执行轨迹');
    const rows = collectByClass(card, 'team-checkpoint-trace-row');
    assert.deepEqual(rows.map((row) => row.children.map((child) => child.textContent)), [
      ['第 4 轮', '失败/阻塞', '夹具缺少初始化数据'],
      ['第 5 轮', '已通过', '桌面端核对通过'],
      ['第 6 轮', '部分推进', '新增通过用例，剩余断言待修复'],
      ['第 7 轮', '重复空转', '<img src=x> 无新截图'],
    ]);
    assert.equal(collectByClass(card, 'team-checkpoint-trace-status').find((node) => node.textContent === '部分推进').className,
      'team-checkpoint-trace-status is-partial');
    assert.equal(findElement(card, (node) => node.tagName === 'IMG'), undefined);
  }
  for (const card of [renderTraceCard({...traceMeta, stall_trace: []}), renderTraceCard({...traceMeta, checkpoint_id: 'prior'})]) {
    assert.equal(collectByClass(card, 'team-checkpoint-trace').length, 0);
  }

  const contextFields = {
    coordinator_summary: '两边数据尚未核齐 <img src=x onerror=alert(1)> & "说明"\n先保持现状',
    pending_action_summary: '只读核对 <script>alert(1)</script> & 记录差异',
  };
  const contextCheckpoint = {...traceCheckpoint, ...contextFields};
  sandbox.tasks = [{...convergenceTask, team: {...convergenceTask.team, checkpoint: contextCheckpoint}}];
  const assertContext = (card, expected = contextFields) => {
    assert.equal(collectByClass(card, 'team-checkpoint-context-title')[0].textContent, '主控当前说明');
    const body = collectByClass(card, 'team-checkpoint-context-body')[0];
    const nextAction = collectByClass(card, 'team-checkpoint-next-action')[0];
    assert.equal(body.textContent, expected.coordinator_summary);
    assert.equal(nextAction.textContent, `点击下方按钮将继续执行：${expected.pending_action_summary}`);
    assert.equal(body.children.length, 0);
    assert.equal(nextAction.children.length, 0);
    assert.equal(body.innerHTML, undefined);
    assert.equal(nextAction.innerHTML, undefined);
    assert.equal(findElement(card, (node) => ['IMG', 'SCRIPT'].includes(node.tagName)), undefined);
    const context = collectByClass(card, 'team-checkpoint-context')[0];
    const textWrap = collectByClass(card, 'team-checkpoint-body')[0];
    assert.equal(textWrap.children[2], context); // Immediately after title and detail
    assert.ok(textWrap.children.indexOf(collectByClass(card, 'team-checkpoint-trace')[0])
      < textWrap.children.indexOf(nextAction));
  };
  // Event-owned fields and matching active checkpoint fallback render identically.
  assertContext(renderTraceCard({...traceMeta, ...contextFields, stall_trace: stallTrace}));
  assertContext(renderTraceCard(traceMeta));
  const ownFields = {coordinator_summary: '当前卡片说明', pending_action_summary: '当前卡片动作'};
  assertContext(renderTraceCard({...traceMeta, ...ownFields}), ownFields);
  const assertNoContext = (card) => {
    assert.equal(collectByClass(card, 'team-checkpoint-context').length, 0);
    assert.equal(collectByClass(card, 'team-checkpoint-next-action').length, 0);
  };
  for (const checkpointId of ['prior', undefined, '']) {
    assertNoContext(renderTraceCard({...traceMeta, checkpoint_id: checkpointId}));
  }
  for (const value of ['', '   ']) {
    // Explicit empty event text must not be replaced with active checkpoint text.
    assertNoContext(renderTraceCard({...traceMeta, coordinator_summary: value, pending_action_summary: value}));
  }
  for (const checkpoint of [
    {...contextCheckpoint, checkpoint_id: undefined},
    {...contextCheckpoint, kind: 'hop_limit_guard'},
  ]) {
    sandbox.tasks = [{...convergenceTask, team: {...convergenceTask.team, checkpoint}}];
    assertNoContext(renderTraceCard({...traceMeta, checkpoint_id: checkpoint.checkpoint_id}));
  }
  // A past/non-current pause must not inherit otherwise matching active context.
  sandbox.tasks = [{...convergenceTask, team: {...convergenceTask.team, status: 'running', checkpoint: contextCheckpoint}}];
  assertNoContext(renderTraceCard(traceMeta));

  const legacyConvergenceTask = {
    ...convergenceTask,
    team: {...convergenceTask.team, checkpoint: {kind: 'convergence_guard'}},
  };
  sandbox.tasks = [legacyConvergenceTask];
  const legacyConvergenceCard = sandbox.renderTeamEventCard({
    role: 'assistant',
    team_meta: {kind: 'checkpoint', checkpoint_kind: 'convergence_guard'},
  }, 'team-hop');
  assert.equal(collectByClass(legacyConvergenceCard, 'team-checkpoint-title')[0].textContent,
    '连续无进展 · 自动止损暂停（@成员）');
  assert.equal(collectByClass(legacyConvergenceCard, 'team-checkpoint-trace').length, 0);
  assert.match(collectText(legacyConvergenceCard), /当前环节连续多轮未产生实质新进展，为避免空转消耗额度已自动暂停。/);
  // Legacy checkpoint card without checkpoint_id must NOT inherit activeCp.stall_trace when activeCp also lacks checkpoint_id
  sandbox.tasks = [{
    ...convergenceTask,
    team: {...convergenceTask.team, checkpoint: {kind: 'convergence_guard', stall_trace: stallTrace}},
  }];
  const legacyNoIdCard = sandbox.renderTeamEventCard({
    role: 'assistant',
    team_meta: {kind: 'checkpoint', checkpoint_kind: 'convergence_guard'},
  }, 'team-hop');
  assert.equal(collectByClass(legacyNoIdCard, 'team-checkpoint-trace').length, 0);
  sandbox.tasks = [legacyConvergenceTask];
  const legacyConvergenceFlow = sandbox.buildTeamFlowModel(legacyConvergenceTask, []);
  assert.equal(legacyConvergenceFlow.nodes.find((n) => n.state === 'paused').subtext, '连续无进展 · 已止损');
  assert.equal(legacyConvergenceFlow.headline, '已暂停：「成员」连续无进展已止损，等待介入或放行');

  for (const stallCount of [3, undefined]) {
    const checkpoint = {
      ...convergenceTask.team.checkpoint,
      stall_kind: 'rework_loop',
      stall_count: stallCount,
      reason: '',
    };
    const task = {...convergenceTask, team: {...convergenceTask.team, checkpoint}};
    const card = sandbox.renderTeamEventCard({
      role: 'assistant',
      team_meta: {...checkpoint, kind: 'checkpoint', checkpoint_kind: 'convergence_guard'},
    }, task.session_id);
    const title = stallCount
      ? '连续 3 轮返修未收敛 · 已暂停（@coder）'
      : '返修闭环未收敛 · 自动止损暂停（@coder）';
    assert.equal(collectByClass(card, 'team-checkpoint-title')[0].textContent, title);
    assert.match(collectText(card), /返修闭环连续多轮未收敛，已自动暂停。/);
    const rounds = stallCount ? ' 3 ' : '多';
    assert.equal(sandbox.teamStateSummaryText(task),
      `返修闭环连续${rounds}轮未收敛已自动暂停，可点击上方「继续执行下一轮」放行，或在下方输入指令收口。`);
    const flow = sandbox.buildTeamFlowModel(task, []);
    assert.equal(flow.nodes.find((n) => n.state === 'paused').subtext, '返修未收敛 · 已止损');
    assert.equal(flow.headline, '已暂停：「编码工程师」返修未收敛已止损，等待介入或放行');
  }

  const externalWaitCheckpoint = {
    ...convergenceTask.team.checkpoint,
    stall_kind: 'external_wait_stall',
    reason: '',
    stall_trace: [
      {round: 4, outcome: 'waiting', summary: '外部任务已推进到 145 步'},
      {round: 5, outcome: 'wait_stall', summary: '仍为 145 步'},
    ],
  };
  const externalWaitTask = {
    ...convergenceTask,
    team: {...convergenceTask.team, checkpoint: externalWaitCheckpoint},
  };
  sandbox.tasks = [externalWaitTask];
  const externalWaitMeta = {
    ...externalWaitCheckpoint,
    kind: 'checkpoint',
    checkpoint_kind: 'convergence_guard',
  };
  const externalWaitCard = renderTraceCard(externalWaitMeta);
  assert.equal(collectByClass(externalWaitCard, 'team-checkpoint-title')[0].textContent,
    '外部依赖连续 3 轮无变化 · 已暂停（@coder）');
  assert.equal(collectByClass(externalWaitCard, 'team-checkpoint-body')[0].children[1].textContent,
    '外部依赖连续多轮无进度变化，已自动暂停。');
  assert.equal(collectByClass(renderTraceCard({...externalWaitMeta, stall_count: undefined}), 'team-checkpoint-title')[0].textContent,
    '外部依赖无变化 · 自动止损暂停（@coder）');
  assert.deepEqual(collectByClass(externalWaitCard, 'team-checkpoint-trace-status').map((node) => [
    node.textContent, node.className,
  ]), [
    ['等待推进', 'team-checkpoint-trace-status is-waiting'],
    ['外部无变化', 'team-checkpoint-trace-status is-wait_stall'],
  ]);
  assert.equal(sandbox.teamStateSummaryText(externalWaitTask),
    '外部依赖连续 3 轮无进度变化，已自动暂停，可点击上方「继续执行下一轮」放行，或在下方输入指令收口。');
  const externalWaitFlow = sandbox.buildTeamFlowModel(externalWaitTask, []);
  assert.equal(externalWaitFlow.nodes.find((node) => node.state === 'paused').subtext, '外部无变化 · 已止损');
  assert.equal(externalWaitFlow.headline, '已暂停：外部依赖无变化，已止损，等待介入或放行「编码工程师」');

  const markup = '<img src="invalid" onerror="alert(1)">';
  const guardFlowBar = makeEl('section');
  const originalDollar = sandbox.$;
  sandbox.$ = (id) => id === 'team-flow-bar' ? guardFlowBar : null;
  sandbox.renderTeamFlowBar(externalWaitTask);
  assert.equal(collectByClass(guardFlowBar, 'team-flow-headline')[0].textContent, externalWaitFlow.headline);
  const externalWaitToggle = collectByClass(guardFlowBar, 'team-flow-toggle')[0];
  if (externalWaitToggle['aria-expanded'] === 'false') externalWaitToggle.click();
  const externalWaitPausedNode = collectByClass(guardFlowBar, 'team-flow-node').find((node) => node.className.includes('is-paused'));
  assert.equal(collectByClass(externalWaitPausedNode, 'team-flow-node-subtext')[0].textContent, '外部无变化 · 已止损');
  for (const pausedTask of [hopLimitTask, convergenceTask]) {
    const cp = {...pausedTask.team.checkpoint, next_role_name: markup, next_role_mention: markup};
    const task = {...pausedTask, team: {...pausedTask.team, checkpoint: cp}};
    const card = sandbox.renderTeamEventCard({
      role: 'assistant',
      text: markup,
      team_meta: {...cp, kind: 'checkpoint', checkpoint_kind: cp.kind, reason: '备用说明'},
    }, task.session_id);
    assert.ok(collectByClass(card, 'team-checkpoint-title')[0].textContent.includes(markup));
    assert.equal(collectByClass(card, 'team-checkpoint-body')[0].children[1].textContent, markup);
    assert.deepEqual(findAllElements(card, (el) => el.tagName === 'IMG'), []);
    assert.ok(sandbox.teamStateSummaryText(task).includes(`@${markup}`));
    sandbox.renderTeamFlowBar(task);
    const headline = collectByClass(guardFlowBar, 'team-flow-headline')[0];
    assert.ok(headline.textContent.includes(markup));
    assert.deepEqual(findAllElements(headline, (el) => el.tagName === 'IMG'), []);
  }
  sandbox.$ = originalDollar;

  const stageFlowModel = sandbox.buildTeamFlowModel({
    ...hopLimitTask,
    team: {
      ...hopLimitTask.team,
      checkpoint: {kind: 'stage_confirm', next_role_id: 'coder', next_role_name: '编码工程师', next_role_mention: 'coder'},
    },
  }, []);
  assert.equal(stageFlowModel.nodes.find((n) => n.state === 'paused').subtext, '等待确认继续');
  assert.equal(stageFlowModel.headline, '已暂停：等待「编码工程师」确认或连接桌面端');

  const harnessFlowModel = sandbox.buildTeamFlowModel({
    ...hopLimitTask,
    team: {
      ...hopLimitTask.team,
      checkpoint: {kind: 'harness_unavailable', blocked_role_id: 'coder', blocked_role_name: '编码工程师', blocked_role_mention: 'coder'},
    },
  }, []);
  assert.equal(harnessFlowModel.nodes.find((n) => n.state === 'paused').subtext, '等待桌面端/切换 CLI');
  assert.equal(harnessFlowModel.headline, '已暂停：等待「编码工程师」确认或连接桌面端');

  // Native probes remain visible without an active LLM role and invalidate cached views.
  const probeTask = {
    session_id: 'native-probe-ui', status: 'running',
    team: {
      enabled: true, mode: 'dynamic', status: 'running', roles: [], active_roles: [],
      active_probe: {ticks: 2, label: '等待远端回测'},
    },
  };
  const idleSignature = sandbox.sessionTeamStateSignature({...probeTask.team, active_probe: null});
  const firstProbeSignature = sandbox.sessionTeamStateSignature(probeTask.team);
  assert.notEqual(firstProbeSignature, idleSignature);
  assert.equal(sandbox.teamStateSummaryText(probeTask),
    '轻量探针等待中（第 2 次检查 · 不消耗模型额度）：等待远端回测');
  const probeFlow = sandbox.buildTeamFlowModel(probeTask, []);
  assert.equal(probeFlow.tone, 'running');
  assert.equal(probeFlow.headline, '轻量探针等待中 · 等待远端回测（第 2 次检查 · 零 Token）');
  assert.equal(probeFlow.nodes.filter((node) => node.state === 'probing').length, 1);
  assert.equal(probeFlow.nodes.find((node) => node.state === 'probing').subtext,
    '等待远端回测（第 2 次检查 · 零 Token）');
  const probeBar = makeEl('section');
  sandbox.$ = (id) => id === 'team-flow-bar' ? probeBar : null;
  sandbox.renderTeamFlowBar(probeTask);
  const probeToggle = collectByClass(probeBar, 'team-flow-toggle')[0];
  if (probeToggle['aria-expanded'] === 'false') probeToggle.click();
  assert.equal(collectByClass(probeBar, 'team-flow-node').find((node) => node.className.includes('is-probing')).title,
    probeFlow.headline);
  probeTask.team.active_probe.ticks = 3;
  assert.notEqual(sandbox.sessionTeamStateSignature(probeTask.team), firstProbeSignature);
  sandbox.renderTeamFlowBar(probeTask);
  assert.match(collectByClass(probeBar, 'team-flow-headline')[0].textContent, /第 3 次检查/);
  const tickSignature = sandbox.sessionTeamStateSignature(probeTask.team);
  probeTask.team.active_probe.label = markup;
  assert.notEqual(sandbox.sessionTeamStateSignature(probeTask.team), tickSignature);
  sandbox.renderTeamFlowBar(probeTask);
  assert.ok(collectText(probeBar).includes(markup));
  assert.deepEqual(findAllElements(probeBar, (node) => node.tagName === 'IMG'), []);
  for (const ticks of [undefined, 0, 'invalid']) {
    const missingTickTask = {...probeTask, team: {...probeTask.team, active_probe: {ticks}}};
    assert.equal(sandbox.teamStateSummaryText(missingTickTask),
      '轻量探针等待中（不消耗模型额度）：等待外部任务状态变化');
    assert.equal(sandbox.buildTeamFlowModel(missingTickTask, []).headline,
      '轻量探针等待中 · 等待外部任务状态变化（零 Token）');
  }
  // Probe status takes precedence over stale role and rejection metadata.
  const staleRoleTask = {...probeTask, team: {...probeTask.team,
    active_role_id: 'coder', active_role_name: '编码工程师', final_gate_state: {status: 'reject'},
  }};
  assert.match(sandbox.teamStateSummaryText(staleRoleTask), /轻量探针等待中/);
  assert.match(sandbox.buildTeamFlowModel(staleRoleTask, []).headline, /轻量探针等待中/);
  assert.equal(sandbox.buildTeamFlowModel(staleRoleTask, []).nodes.some((node) => node.role_id === 'coder'), false);
  // System probe ledger entries must not become executed LLM steps or inject diagram markup.
  const probeEvents = ['probe_wait_start', 'probe_wait_done'].map((kind) => ({
    role: 'system', text: markup, team_meta: {kind, label: markup},
  }));
  assert.equal(JSON.stringify(sandbox.buildTeamFlowModel(probeTask, probeEvents)),
    JSON.stringify(sandbox.buildTeamFlowModel(probeTask, [])));
  probeTask.team.active_probe = null;
  assert.equal(sandbox.sessionTeamStateSignature(probeTask.team), idleSignature);
  assert.equal(sandbox.teamStateSummaryText(probeTask), '正在协调多模型任务…');
  assert.equal(sandbox.buildTeamFlowModel(probeTask, []).nodes.some((node) => node.state === 'probing'), false);
  sandbox.renderTeamFlowBar(probeTask);
  assert.equal(collectText(probeBar).includes('轻量探针'), false);
  assert.equal(collectByClass(probeBar, 'team-flow-node').some((node) => node.className.includes('is-probing')), false);
  probeTask.team.active_role_id = 'coder';
  probeTask.team.active_role_name = '编码工程师';
  assert.equal(sandbox.buildTeamFlowModel(probeTask, []).nodes.find((node) => node.state === 'active').role_name,
    '编码工程师');
  sandbox.$ = originalDollar;

  // Multi-badge step summary & handoff header wrapping/no-crush CSS contract + model tooltip.
  const teamsCss = fs.readFileSync(path.join(__dirname, '..', 'web', 'src', 'styles', 'teams.css'), 'utf8');
  assert.match(teamsCss, /\.team-action-badge\{[^}]*flex:none[^}]*white-space:nowrap/);
  assert.match(teamsCss, /\.msg-team-effort-tag\{[^}]*flex:none[^}]*white-space:nowrap/);
  assert.match(teamsCss, /\.team-handoff-head\{[^}]*flex-wrap:wrap/);
  assert.match(teamsCss, /\.team-step-summary\{[^}]*flex-wrap:wrap/);
  assert.match(teamsCss, /\.team-step-summary \.msg-team-model-tag\{[^}]*flex:0 0 auto[^}]*white-space:nowrap/);
  assert.match(teamsCss, /\.team-step-summary \.msg-team-slice-tag\{[^}]*white-space:nowrap[^}]*text-overflow:ellipsis/);
  assert.match(teamsCss, /\.team-handoff-head \.msg-team-slice-tag\{[^}]*white-space:nowrap[^}]*text-overflow:ellipsis/);
  const richSummary = sandbox.document.createElement('summary');
  sandbox.decorateTeamStepSummary(richSummary, {
    role: 'assistant',
    text: '修复完成',
    team_meta: {
      role_id: 'coder',
      role_name: '独立研发',
      mention: '2-1',
      host: 'codex',
      harness: 'cli',
      model: 'aiden_gw/gemini-4-neon',
      phase_label: '核心实现',
      slice_label: 'v31-m3-fix-ingest-url-compaction',
    },
  });
  const modelTag = collectByClass(richSummary, 'msg-team-model-tag')[0];
  assert.ok(modelTag);
  assert.equal(modelTag.title, modelTag.textContent);

  console.log('test_teams_ui.cjs OK');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});

test('goal card distills pending messages on demand without rescheduling on refresh', async () => {
  const card = makeEl('section');
  const task = {
    session_id: 'goals-on-demand',
    goal_ledger: {
      epoch: 1, ledger_version: 1, last_raw_seq: 0,
      items: [{kind: 'north_star', item_key: 'goal', status: 'pending', text: '完成验收'}],
      pending_messages: [{seq: 1, text: '补充验收要求'}],
    },
  };
  const actions = [];
  const ctx = vm.createContext({
    $: id => id === 'team-acceptance-bar' ? card : null,
    document: {createElement: makeEl},
    Tatai: {},
    tasks: [task],
    selected: task.session_id,
    readJson: async response => response.data,
    fetch: async (url, options) => {
      assert.equal(url, '/api/sessions/goals-on-demand/goals');
      assert.equal(options.method, 'POST');
      actions.push(JSON.parse(options.body));
      return {ok: true, data: {ok: true, goal_ledger: {...task.goal_ledger}}};
    },
  });
  vm.runInContext(teamsSrc, ctx);
  const render = () => ctx.renderTeamAcceptanceBar(task);
  const toggle = () => card._acceptanceToggle.click();
  const button = label => collectButtons(card).find(el => el.textContent === label);
  const retry = {action: 'retry_distill'};

  render();
  assert.equal(actions.length, 0);
  const summary = card._acceptanceToggle;
  render();
  assert.equal(card._acceptanceToggle, summary, '同一快照复用现有 DOM');
  await toggle();
  assert.deepEqual(actions, [retry]);
  toggle();
  await toggle();
  assert.deepEqual(actions, [retry], '同一批待入账原话只自动整理一次');
  assert.ok(button('立即整理')?.disabled === false);
  await button('立即整理').click();
  assert.deepEqual(actions, [retry, retry]);

  task.goal_ledger = {...task.goal_ledger, ledger_version: 2, last_raw_seq: 2,
    pending_messages: [{seq: 2, text: '最新验收要求'}]};
  render();
  assert.equal(actions.length, 2, '展开态收到新原话只更新展示');
  toggle();
  task.goal_ledger = {...task.goal_ledger, ledger_version: 3, last_raw_seq: 3,
    pending_messages: [{seq: 3, text: '继续补充验收要求'}]};
  render();
  assert.equal(actions.length, 2, '收起态等待用户展开');
  await toggle();
  assert.deepEqual(actions, [retry, retry, retry]);
  toggle();

  for (const {guest, status, hasPending} of [
    {guest: true, status: 'idle', hasPending: true},
    {guest: false, status: 'running', hasPending: true},
    {guest: false, status: 'idle', hasPending: false},
    {guest: false, status: 'failed', hasPending: true},
  ]) {
    ctx.Tatai.shareGuest = guest ? {active: true, share: {mode: 'view'}} : null;
    const seq = task.goal_ledger.last_raw_seq + 1;
    task.goal_ledger = {...task.goal_ledger, ledger_version: seq, last_raw_seq: seq, distill_status: status,
      pending_messages: hasPending ? [{seq, text: '待入账原话'}] : []};
    render();
    await toggle();
    assert.equal(card._acceptanceToggle['aria-expanded'], 'true');
    assert.equal(actions.length, 3);
    assert.equal(button('立即整理'), undefined);
    assert.equal(!!button('重试蒸馏'), status === 'failed');
    if (status === 'failed') await button('重试蒸馏').click();
    toggle();
  }
  assert.deepEqual(actions, [retry, retry, retry, retry]);
});

test('delegation parse checkpoint explains failure and reuses checkpoint dispatch', async () => {
  const ctx = vm.createContext({document: sandbox.document});
  vm.runInContext(teamsSrc, ctx);
  const reason = '3 条派单失败：首条目标角色无效 <img src=x>';
  const cp = {kind: 'delegation_parse_error', checkpoint_id: 'cp-parse', reason, next_role_id: 'lead'};
  const task = {session_id: 'team-parse', status: 'completed', team: {
    enabled: true, status: 'paused_checkpoint', mode: 'dynamic', checkpoint: cp,
    roles: [{id: 'lead', mention: 'lead', name: '主控', host: 'codex'}],
  }};
  ctx.tasks = [task];
  const item = {text: '不要覆盖详细原因', team_meta: {kind: 'checkpoint', checkpoint_kind: cp.kind, checkpoint_id: cp.checkpoint_id}};
  const card = ctx.renderTeamEventCard(item, task.session_id);
  assert.match(card.className, /is-warning/);
  assert.match(collectText(card), /已拦截：主控派单指令解析异常，未能启动执行角色/);
  assert.ok(collectText(card).includes(reason));
  const buttons = collectButtons(card);
  assert.equal(buttons.length, 1);
  assert.equal(buttons[0].textContent, '重新派发');
  // Spy at the existing shared checkpoint action; no separate recovery protocol.
  ctx.continueTeamCheckpoint = (...args) => { ctx.dispatched = args; };
  buttons[0].click();
  assert.equal(ctx.dispatched[0], task.session_id);
  assert.equal(ctx.dispatched[1], '');
  assert.equal(ctx.dispatched[3].btn, buttons[0]);
  const summary = ctx.teamStateSummaryText(task);
  assert.ok(summary.includes(reason));
  assert.match(summary, /重新派发/);
  const flow = ctx.buildTeamFlowModel(task, [item]);
  assert.match(flow.headline, /已拦截.*未能启动执行角色/);
  assert.ok(flow.headline.includes(reason));
  assert.ok(flow.nodes.some(n => n.subtext === '重新派发' && n.state === 'paused'));
  task.team.checkpoint = {...cp, checkpoint_id: 'cp-new'};
  assert.equal(collectButtons(ctx.renderTeamEventCard(item, task.session_id)).length, 0);
});

function newPresetContext() {
  const storage = new Map();
  const posts = [];
  let computer = 'mac-a', guest = false;
  const ctx = vm.createContext({
    document: sandbox.document, Option: function (text, value) {Object.assign(this, {text, value});},
    setTimeout, clearTimeout, currentActiveComputerId: () => computer,
    isShareGuest: () => guest, draft: null, $: () => ({value: ''}),
    localStorage: {getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)},
    fetch: async (url, opts) => {
      if (opts?.method === 'POST') posts.push({url, body: JSON.parse(opts.body)});
      return {ok: true, _json: {presets: [{id: 'first', name: 'First', roles: []}, {id: 'last', name: 'Last', roles: []}]}};
    },
    readJson: async res => res._json,
  });
  vm.runInContext(teamsSrc, ctx);
  vm.runInContext("teamCatalog.presets = [{id: 'first', name: 'First', roles: []}, {id: 'last', name: 'Last', roles: []}]", ctx);
  return {ctx, storage, posts, computer: id => {computer = id;}, guest: value => {guest = value;}};
}

test('新建编队显式折叠，切换预设不展开，旧编辑器仍默认展开', () => {
  const {ctx} = newPresetContext();
  const team = {id: 'first', roles: []};
  let expanded = false, editor, updates = 0, selectedPreset;
  const render = () => editor = ctx.buildCompactTeamEditor(team, () => {updates++; render();}, {
    collapsible: true, expanded,
    onToggleExpanded: next => {expanded = next; render();},
    onSelectPreset: (id, preset) => {selectedPreset = {id, preset};},
  });
  const find = cls => findElement(editor, el => (el.className || '').split(' ').includes(cls));
  render();
  assert.match(editor.className, /is-collapsed/);
  assert.ok(!find('draft-team-mode-row'));
  assert.ok(!find('draft-team-foot'));
  assert.equal(find('draft-team-details-toggle')['aria-expanded'], 'false');
  find('draft-team-presets').children[1].click();
  assert.equal(team.id, 'last');
  assert.equal(selectedPreset.id, 'last');
  assert.notEqual(team.roles, selectedPreset.preset.roles);
  assert.equal(updates, 1);
  assert.equal(expanded, false);
  find('draft-team-details-toggle').click();
  assert.equal(expanded, true);
  assert.equal(find('draft-team-details-toggle')['aria-expanded'], 'true');
  assert.ok(find('draft-team-mode-row'));
  assert.ok(find('draft-team-foot'));
  find('draft-team-details-toggle').click();
  assert.equal(expanded, false);
  assert.ok(!find('draft-team-mode-row'));
  const legacyEditor = ctx.buildCompactTeamEditor(team, () => {});
  assert.ok(findElement(legacyEditor, el => el.className === 'draft-team-mode-row'));
  assert.ok(!findElement(legacyEditor, el => (el.className || '').includes('draft-team-details-toggle')));
});

test('编队记忆按电脑隔离，目录刷新优先记忆，删除预设回退', async () => {
  const h = newPresetContext();
  h.ctx.rememberLastTeamPresetId('last');
  assert.equal(h.storage.get('tower-last-team-preset:mac-a'), 'last');
  assert.deepEqual(h.posts, [{url: '/api/ui-preferences', body: {last_team_preset_id: 'last'}}]);
  assert.equal(h.ctx.ensureDraftTeamConfig({}).id, 'last');
  h.ctx.draft = {host: 'team', team: {id: 'fallback'}, teamDetailsExpanded: false};
  await h.ctx.loadTeamCatalog(true);
  assert.equal(h.ctx.draft.team.id, 'last');
  assert.equal(h.ctx.draft.teamDetailsExpanded, false);
  h.computer('mac-b');
  assert.equal(h.ctx.ensureDraftTeamConfig({}).id, 'first');
  h.ctx.syncLastTeamPresetPreference({last_team_preset_id: 'last'}, 'mac-b');
  assert.equal(h.ctx.draft.team.id, 'last');
  h.ctx.draft.teamCustomized = true;
  h.ctx.syncLastTeamPresetPreference({last_team_preset_id: 'first'}, 'mac-b');
  assert.equal(h.ctx.draft.team.id, 'last', '手工配置不可被偏好刷新覆盖');
  h.ctx.draft.teamCustomized = false;
  h.ctx.$ = () => ({value: '已输入任务'});
  h.ctx.syncLastTeamPresetPreference({last_team_preset_id: 'first'}, 'mac-b');
  assert.equal(h.ctx.draft.team.id, 'last', '已编辑草稿不可被偏好刷新覆盖');
  h.ctx.$ = () => ({value: ''});
  h.ctx.syncLastTeamPresetPreference({last_team_preset_id: 'deleted'}, 'mac-b');
  assert.equal(h.ctx.draft.team.id, 'first');
  assert.equal(h.ctx.resolveDefaultDraftTeamPreset([]).id, 'fast-dev');
  assert.equal(h.ctx.getLastNewSessionTeamPresetId('mac-a'), 'last');
});

test('访客禁写编队记忆，已有会话编辑不写新建偏好，存储与网络失败静默', async () => {
  const h = newPresetContext();
  h.guest(true);
  h.ctx.rememberLastTeamPresetId('last');
  h.ctx.syncLastTeamPresetPreference({last_team_preset_id: 'last'}, 'mac-a');
  assert.equal(h.storage.size, 0);
  assert.equal(h.posts.length, 0);
  h.guest(false);
  h.ctx.buildCompactTeamEditor({id: 'first', roles: []}, () => {}).children[0].children[0].children[1].click();
  assert.equal(h.storage.size, 0);
  assert.equal(h.posts.length, 0);
  h.ctx.localStorage = {getItem() {throw Error('disabled');}, setItem() {throw Error('disabled');}};
  h.ctx.fetch = () => Promise.reject(Error('offline'));
  assert.doesNotThrow(() => h.ctx.rememberLastTeamPresetId('last'));
  assert.equal(h.ctx.getLastNewSessionTeamPresetId(), '');
  await new Promise(resolve => setImmediate(resolve));
});

test('delivery gate pauses have specific blockers and retry action, never desktop or human approval copy',()=>{
  const ctx=vm.createContext({document:sandbox.document});vm.runInContext(teamsSrc,ctx);
  for(const kind of ['deterministic_gate_pause','orchestration_review_required']){
    const cp={kind,checkpoint_id:'gate-'+kind,reason:'缺少独立审查',blocked_role_mention:'3-1',next_role_id:'lead',
      blocker_items:['业务改动未覆盖',{reason:'冲突解决待复核'}]};
    const task={session_id:'gate-session',status:'completed',team:{enabled:true,status:'paused_checkpoint',mode:'dynamic',checkpoint:cp,
      roles:[{id:'lead',mention:'3-1',name:'主控',host:'codex'}]}};
    ctx.tasks=[task];
    const item={team_meta:{kind:'checkpoint',checkpoint_kind:kind,checkpoint_id:cp.checkpoint_id}};
    const card=ctx.renderTeamEventCard(item,task.session_id),text=collectText(card);
    assert.ok(text.includes('交付门禁受阻（@3-1）'));assert.ok(text.includes(cp.reason));
    assert.ok(text.includes('业务改动未覆盖'));assert.ok(text.includes('冲突解决待复核'));
    assert.doesNotMatch(text,/确认并交由|等待.*确认|桌面原生通道未连接/);
    const buttons=collectButtons(card);assert.equal(buttons.length,1);assert.equal(buttons[0].textContent,'让 @3-1 按卡点修复并重试');
    const legacyItem={team_meta:{kind:'checkpoint',checkpoint_id:cp.checkpoint_id,blocked_role_mention:'3-1'}};
    assert.match(collectText(ctx.renderTeamEventCard(legacyItem,task.session_id)),/交付门禁受阻/);
    ctx.continueTeamCheckpoint=(...args)=>ctx.dispatched=args;buttons[0].click();
    assert.equal(ctx.dispatched[0],task.session_id);assert.match(ctx.dispatched[1],/按交付门禁卡点修复/);
    const flow=ctx.buildTeamFlowModel(task,[item]);assert.equal(flow.headline,'交付门禁受阻：缺少独立审查');
    assert.ok(flow.nodes.some(node=>node.subtext==='交付门禁受阻'));assert.doesNotMatch(ctx.teamStateSummaryText(task),/连接桌面端|确认并继续/);
  }
});
