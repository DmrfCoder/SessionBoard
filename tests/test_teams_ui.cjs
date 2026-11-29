'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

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
    disabled: false,
    value: '',
    title: '',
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
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    setAttribute(k, v) { this[k] = v; },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    click() { for (const fn of listeners.click || []) fn({target: this}); },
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

const fetchCalls = [];
const sandbox = {
  console,
  URL,
  Date,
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
vm.runInContext(teamsSrc, sandbox);
vm.runInContext(composerSrc, sandbox);

(async () => {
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

  console.log('test_teams_ui.cjs OK');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
