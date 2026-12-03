'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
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
sandbox.Tatai = {teamGate: {defaults: sandbox.defaultFinalGate, renderEditor: sandbox.renderFinalGateEditor}};
vm.runInContext(teamsSrc, sandbox);
vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/task-row.js'), 'utf8'), sandbox);
vm.runInContext(composerSrc, sandbox);
vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/messages.js'), 'utf8'), sandbox);

(async () => {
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
    ['FUSE_WARNING', 'fuse', '自动复核未通过 · 请你确认', /自动复核未通过 · 请你确认.*漏测 Android/],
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
  const actionBadges = (node) => findAllElements(node, (el) => el.className === 'team-action-badge').map((el) => el.textContent);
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
  sandbox.$ = prevDollar;
  assert.ok(flowBar && !flowBar.hidden);
  const collectByClass = (root, cls, acc = []) => {
    if (!root) return acc;
    if (String(root.className || '').split(/\s+/).includes(cls)) acc.push(root);
    for (const ch of root.children || []) collectByClass(ch, cls, acc);
    return acc;
  };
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
  assert.equal(trackEl.scrollLeft, 0, 'new unseen session starts at scrollLeft 0');
  trackEl.scrollLeft = 120;
  trackEl.dispatch('scroll');
  sandbox.renderTeamFlowBar(updatedTask);
  assert.equal(trackEl.scrollLeft, 340, 'returning to team-2 restores remembered scrollLeft');
  sandbox.renderTeamFlowBar(otherTask);
  assert.equal(trackEl.scrollLeft, 120, 'returning to team-3 restores its own scrollLeft');
  sandbox.$ = prevDollar;

  // Compact viewport defaults, per-session overrides, and the actual viewport event bindings.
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
  const viewportToggle = () => collectByClass(viewportBar, 'team-flow-toggle')[0];
  const assertFlowCollapsed = (collapsed, compact = collapsed) => {
    assert.equal(viewportBar.classList.contains('is-compact-viewport'), compact);
    assert.equal(viewportBar.classList.contains('is-collapsed'), collapsed);
    assert.equal(viewportToggle()['aria-expanded'], String(!collapsed));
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
    assertFlowCollapsed(compact);
  }
  delete sandbox.matchMedia;
  sandbox.innerWidth = 820;
  viewportEvents.dispatch('orientationchange');
  assertFlowCollapsed(true);
  delete sandbox.innerWidth;
  viewportEvents.dispatch('resize');
  assertFlowCollapsed(false);

  setViewport(390);
  sandbox.selected = manualViewportTask.session_id;
  sandbox.renderTeamFlowBar(manualViewportTask);
  assertFlowCollapsed(true);
  assert.equal(viewportToggle().textContent, '展开编排');
  viewportBar._flowHead.dispatch('click', {target: {closest: (selector) => selector.includes('button') ? viewportToggle() : null}});
  assertFlowCollapsed(true);
  viewportToggle().click();
  assertFlowCollapsed(false, true);
  assert.equal(viewportToggle().textContent, '收起');
  const collapseButton = viewportToggle();
  let propagationStopped = false;
  collapseButton.dispatch('click', {stopPropagation() { propagationStopped = true; }});
  if (!propagationStopped) viewportBar._flowHead.dispatch('click', {target: collapseButton});
  assertFlowCollapsed(true);
  assert.equal(propagationStopped, true);
  const headline = collectByClass(viewportBar, 'team-flow-headline')[0];
  viewportBar._flowHead.dispatch('click', {target: headline});
  assertFlowCollapsed(false, true);
  viewportBar._flowHead.click();
  assertFlowCollapsed(false, true);
  sandbox.selected = viewportTask.session_id;
  sandbox.renderTeamFlowBar(viewportTask);
  assertFlowCollapsed(true);
  sandbox.selected = manualViewportTask.session_id;
  sandbox.renderTeamFlowBar(manualViewportTask);
  assertFlowCollapsed(false, true);
  setViewport(1440);
  viewportEvents.dispatch('resize');
  assertFlowCollapsed(false);
  viewportToggle().click();
  assertFlowCollapsed(true, false);
  setViewport(390);
  viewportEvents.dispatch('orientationchange');
  assertFlowCollapsed(true);
  setViewport(1440);
  viewportEvents.dispatch('resize');
  assertFlowCollapsed(true, false);

  setViewport(820);
  const anonymousTeam = {...doneTask, session_id: ''};
  sandbox.renderTeamFlowBar(anonymousTeam);
  assertFlowCollapsed(true);
  viewportBar._flowHead.click();
  assertFlowCollapsed(false, true);
  sandbox.renderTeamFlowBar(viewportTask);
  assertFlowCollapsed(true);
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
  sandbox.tasks = [{session_id: 'existing-team', provider: 'antigravity', status: 'completed', is_team_root: true,
    team: {enabled: true, ...catalogByComp['mac-work'].presets[0],
      final_gate: {enabled: true, host: 'claude', harness: 'cli', model: 'opus', effort: 'high', max_rejections: 3}}}];
  await sandbox.openSessionTeamModal('existing-team');
  assert.ok(collectButtons(sandbox.document.body.children.at(-1))
    .find(button => button.textContent === '退出多 Agent 模式'), 'an idle container can leave team mode');
  const editor = findElement(sandbox.document.body.children.at(-1), (element) => element.className === 'tm-final-gate-editor');
  assert.ok(editor);
  const modelField = findElement(editor, (element) => element.name === 'final-gate-model');
  assert.equal(modelField.value, 'opus');
  modelField.value = 'sonnet';
  modelField.dispatch('input');
  const gateToggle = findElement(editor, (element) => element.name === 'final-gate-enabled');
  gateToggle.checked = false;
  gateToggle.dispatch('change');
  assert.equal(modelField.disabled, true);
  const save = collectButtons(sandbox.document.body.children.at(-1)).find((button) => button.textContent === '保存编队变更');
  save.click();
  const saveRequest = fetchCalls.find((entry) => entry.url === '/api/sessions/existing-team/team');
  assert.equal(saveRequest.opts.body.action, 'update');
  assert.deepEqual(saveRequest.opts.body.team.final_gate, {enabled: false, host: 'claude',
    harness: 'cli', model: 'sonnet', effort: 'high', max_rejections: 3});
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
  const checklistTask = {...doneTask, session_id: 'checklist-1', team: {...doneTask.team, acceptance_items: [
    {item_key: 'pass', status: 'passed', text: '服务器启动', evidence: '探针 HTTP 200', source: 'lead'},
    {item_key: 'fail', status: 'failed', text: '并发压测', evidence: '<b>未达到阈值</b>', source: 'user'},
    {item_key: 'pending', status: 'pending', text: '移动端截图', source: 'user'},
    {item_key: 'waived', status: 'waived', text: '附加场景', source: 'user'},
  ]}};
  sandbox.tasks = [checklistTask];
  sandbox.selected = checklistTask.session_id;
  sandbox.serverMessages = [{role: 'user', text: '验收'}];
  sandbox.renderTeamFlowBar(checklistTask);
  const checklist = sandbox.$('team-acceptance-bar');
  assert.deepEqual(detail.children.map((element) => element.id), ['team-flow-bar', 'team-acceptance-bar', 'conversation']);
  assert.equal(checklist._acceptanceToggle['aria-expanded'], 'false');
  assert.match(collectText(checklist), /1\/4 通过.*1 未过.*1 待验.*1 豁免/);
  assert.ok(findElement(checklist, (element) => element.className === 'team-acceptance-count is-fail'));
  checklist._acceptanceToggle.click();
  assert.equal(checklist._acceptanceToggle['aria-expanded'], 'true');
  assert.match(collectText(checklist), /主控.*服务器启动.*探针 HTTP 200/);
  assert.match(collectText(checklist), /<b>未达到阈值<\/b>/);
  assert.ok(!findElement(checklist, (element) => element.tagName === 'B'));
  const scoped = (id) => findElement(checklist, (element) => element.dataset?.acceptanceFocus === id);
  const submitFor = (field) => findElement(checklist, (element) => element.tagName === 'FORM' && element.children.includes(field));
  let finishAdd;
  let nextError = '';
  const actions = [];
  sandbox.fetch = async (url, options) => {
    assert.equal(url, '/api/sessions/checklist-1/team');
    const payload = JSON.parse(options.body);
    actions.push(payload);
    if (nextError) {
      const error = nextError;
      nextError = '';
      return {ok: false, _json: {error}};
    }
    const rows = checklistTask.team.acceptance_items.map((item) => ({...item}));
    if (payload.action === 'acceptance_add') {
      await new Promise((resolve) => { finishAdd = resolve; });
      rows.push({item_key: 'new', status: 'pending', text: payload.text, source: 'user'});
    } else {
      const item = rows.find((row) => row.item_key === payload.item_key);
      if (payload.action === 'acceptance_waive') Object.assign(item, {status: 'waived', evidence: payload.reason});
      if (payload.action === 'acceptance_reopen') Object.assign(item, {status: 'pending', evidence: ''});
      if (payload.action === 'acceptance_delete') rows.splice(rows.indexOf(item), 1);
    }
    return {ok: true, _json: {ok: true, team: {...checklistTask.team, acceptance_items: rows}}};
  };
  let refreshes = 0;
  sandbox.refresh = async (options) => {
    assert.equal(options.silent, true);
    refreshes++;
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
  assert.equal(checklistTask.team.acceptance_items.at(-1).text, '验证续写');
  assert.match(collectText(checklist), /1\/5 通过.*2 待验.*验证续写/);
  assert.equal(scoped('add-input').value, '');

  scoped('waive-fail').click();
  assert.ok(checklist._acceptanceWaiverInput);
  const reasonInput = scoped('reason-fail');
  reasonInput.value = '用户确认延后';
  reasonInput.dispatch('input');
  await submitFor(reasonInput).dispatch('submit');
  assert.deepEqual(actions.at(-1), {action: 'acceptance_waive', item_key: 'fail', reason: '用户确认延后'});
  assert.match(collectText(checklist), /2 豁免.*用户确认延后/);
  scoped('waive-pending').click();
  await submitFor(scoped('reason-pending')).dispatch('submit');
  assert.equal(actions.at(-1).reason, '');
  nextError = '请求未授权';
  await scoped('reopen-pass').click();
  assert.equal(findElement(checklist, (el) => el.role === 'alert').textContent, '请求未授权');
  await scoped('reopen-pass').click();
  assert.equal(checklistTask.team.acceptance_items.find((row) => row.item_key === 'pass').status, 'pending');
  await scoped('delete-new').click();
  assert.equal(checklistTask.team.acceptance_items.some((row) => row.item_key === 'new'), false);
  assert.equal(refreshes, 5);
  sandbox.renderTeamFlowBar({...doneTask, session_id: 'other-checklist'});
  assert.equal(checklist._acceptanceToggle['aria-expanded'], 'false');
  assert.match(collectText(checklist), /暂无必检项/);
  sandbox.renderTeamFlowBar(checklistTask);
  assert.equal(checklist._acceptanceToggle['aria-expanded'], 'true');
  sandbox.Tatai.shareGuest = {active: true, share: {mode: 'view'}};
  sandbox.renderTeamFlowBar(checklistTask);
  assert.doesNotMatch(collectText(checklist), /追加必检项|重开|删除|确认豁免/);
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

  sandbox.renderTeamFlowBar(legacyTask);
  checklist._acceptanceToggle.click();
  assert.match(collectText(checklist), /同步中…/);
  assert.doesNotMatch(collectText(checklist), /暂无必检项/);
  assert.equal(checklist._acceptancePanel['aria-busy'], 'true');
  sandbox.tasksHydratedFromCache = false;
  sandbox.renderTeamFlowBar(legacyTask);
  assert.match(collectText(checklist), /暂无必检项/);
  assert.equal(checklist._acceptancePanel['aria-busy'], 'false');
  sandbox.tasksHydratedFromCache = true;
  const syncedTask = {
    ...legacyTask,
    team: {...legacyTask.team, name: '日常开发', mode: 'dynamic', acceptance_items: []},
  };
  sandbox.renderTeamFlowBar(syncedTask);
  assert.doesNotMatch(collectText(checklist), /同步中…/);
  assert.match(collectText(checklist), /暂无必检项/);
  sandbox.tasksHydratedFromCache = false;
  syncedTask.team.acceptance_items = checklistTask.team.acceptance_items;
  sandbox.tasks = [syncedTask];
  sandbox.renderTeamFlowBar(syncedTask);
  assert.match(collectText(checklist), /0\/4 通过.*1 待验.*3 豁免/);
  assert.match(collectText(checklist), /服务器启动/);
  assert.doesNotMatch(collectText(checklist), /同步中…|暂无必检项/);
  sandbox.$ = detailLookup;

  const gateStates = {
    running: '终验核对中', pass: '终验已通过', reject: '终验打回 1/2 返修中',
    fuse_warning: '终验熔断 · 待裁决', error: '终验暂不可用',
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
    if (state === 'pass') {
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
  }

  for (const [effort, label] of Object.entries({minimal: '极简', low: '低', medium: '中', high: '高', xhigh: '超高', max: '极高'})) {
    const handoff = sandbox.renderTeamEventCard({team_meta: {kind: 'handoff', effort_override: effort, effective_effort: effort}}, 'team-1');
    assert.equal(collectByClass(handoff, 'msg-team-effort-tag')[0].textContent, '本单深度：' + label);
    const replyHead = makeEl();
    sandbox.decorateTeamAssistantHead(replyHead, makeEl(), {team_meta: {kind: 'role_reply', effort_override: effort, effective_effort: effort}}, false);
    assert.equal(collectByClass(replyHead, 'msg-team-effort-tag')[0].textContent, '本单深度：' + label);
  }
  const acceptanceSource = teamsSrc.slice(teamsSrc.indexOf('const teamAcceptanceBySession'), teamsSrc.indexOf('function renderTeamFlowBar'));
  assert.doesNotMatch(acceptanceSource, /innerHTML|outerHTML|insertAdjacentHTML|\.style\b|setAttribute\(['"]style|window\.(?:prompt|confirm)/);
  const styleSource = fs.readFileSync(path.join(root, 'web/src/styles/teams.css'), 'utf8');
  assert.match(styleSource, /\.tm-role-card\[data-tone="#1e3a8a"\]\{border-left-color:#1e3a8a\}/i);
  assert.match(styleSource, /\.msg-team-role-pill\[data-tone="#1e3a8a"\]\{[^}]*;color:#1e3a8a\}/i);
  assert.match(styleSource, /\.team-flow-parallel-pill\[data-tone="#1e3a8a"\]\{[^}]*;color:#1e3a8a\}/i);
  assert.match(styleSource, /\.team-flow-token-summary \[data-tone="#1e3a8a"\]\{--flow-color:#1e3a8a\}/i);
  assert.match(styleSource, /@media \(max-width: 760px\)[\s\S]*?team-acceptance-input\{font-size:16px\}/);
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

  // Wave 2 (2): `requires_human` badge rendering, `acceptance_add` with `requires_human: true`, & share-guest read-only
  const humanChecklistTask = {
    ...doneTask,
    session_id: 'checklist-human',
    team: {
      ...doneTask.team,
      acceptance_items: [
        {item_key: 'unlock', status: 'pending', text: '需先解锁实体手机并连接调试', source: 'lead', requires_human: true},
        {item_key: 'auto', status: 'passed', text: '自动化单测通过', source: 'user', requires_human: false},
      ],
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
    assert.equal(url, '/api/sessions/checklist-human/team');
    const payload = JSON.parse(options.body);
    humanActions.push(payload);
    const rows = humanChecklistTask.team.acceptance_items.map((item) => ({...item}));
    if (payload.action === 'acceptance_add') {
      rows.push({
        item_key: 'added-' + rows.length,
        status: 'pending',
        text: payload.text,
        source: 'user',
        requires_human: Boolean(payload.requires_human),
      });
    }
    return {ok: true, _json: {ok: true, team: {...humanChecklistTask.team, acceptance_items: rows}}};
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
    action: 'acceptance_add',
    text: '人工扫码登录测试账号',
    required: true,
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
    action: 'acceptance_add',
    text: '常规自动化检查',
    required: true,
    requires_human: false,
  });

  // Share guest remains read-only: human badge visible on items, add bar & human toggle hidden
  sandbox.Tatai.shareGuest = {active: true, share: {mode: 'view'}};
  sandbox.renderTeamFlowBar(humanChecklistTask);
  assert.equal(findElement(humanChecklist, (el) => el.dataset?.acceptanceFocus === 'add-human'), undefined);
  assert.equal(findElement(humanChecklist, (el) => el.dataset?.acceptanceFocus === 'add-input'), undefined);
  assert.equal(collectByClass(humanChecklist, 'team-acceptance-badge').filter((b) => String(b.className).includes('is-human')).length, 2);
  delete sandbox.Tatai.shareGuest;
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
  const modalSaveBtn = collectButtons(policyModal).find((b) => b.textContent === '保存编队变更');
  modalSaveBtn.click();
  const modalSaveReq = fetchCalls.find((e) => e.url === '/api/sessions/policy-team/team');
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
        settingsCatalog = {...settingsCatalog, presets: body.presets, roles: body.roles};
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
  findElement(tabRoot, (el) => el.dataset?.action === 'save-teams-catalog').click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(savedSettingsBodies.length, 1);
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

  // Wave 2 (5): Cold-cache snapshot & usage tooltip `context_source_role`
  const cacheEnv = {setTimeout};
  vm.createContext(cacheEnv);
  vm.runInContext(fs.readFileSync(path.join(root, 'web/src/legacy/message-cache.js'), 'utf8'), cacheEnv);
  const slimParallel = cacheEnv.slimTaskForCache(parallelTask);
  assert.equal(slimParallel.team.active_roles.length, 3);
  assert.equal(slimParallel.team.active_roles[0].mention, 'reviewer');
  const slimHuman = cacheEnv.slimTaskForCache(humanChecklistTask);
  assert.equal(slimHuman.team.acceptance_items[0].requires_human, true);
  assert.equal(Object.hasOwn(slimHuman.team.acceptance_items[1], 'requires_human'), false);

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
    context_tokens: 120000,
    context_limit: 512000,
    compaction_count: 1,
    context_source_role: 'coder',
    team: {enabled: true},
  });
  assert.match(usageBadge.title, /512,000 Token · 已压缩 1 次 · 当前角色: coder$/);
  usageEnv.renderDetailUsage({context_tokens: 120000, context_limit: 512000});
  assert.doesNotMatch(usageBadge.title, /当前角色/);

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

  // Light-gate badge in `.team-gate-meta`
  const lightGateCard = sandbox.renderTeamEventCard({
    team_meta: {
      kind: 'gate',
      gate_verdict: 'PASS',
      model: 'gpt-6.2-sol',
      effort: 'medium',
      gate_tier: 'light',
      summary: '局部变更已轻量复核通过',
    },
  }, 'team-1');
  const lightMeta = collectByClass(lightGateCard, 'team-gate-meta')[0];
  assert.ok(lightMeta);
  assert.match(lightMeta.textContent, /轻量复核/);
  const fullGateCard = sandbox.renderTeamEventCard({
    team_meta: {
      kind: 'gate',
      gate_verdict: 'PASS',
      model: 'gpt-6.2-sol',
      effort: 'xhigh',
      gate_tier: 'full',
    },
  }, 'team-1');
  assert.doesNotMatch(collectByClass(fullGateCard, 'team-gate-meta')[0].textContent, /轻量复核/);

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
  assert.match(rejectMetaLine, /第 1\/2 次.*gpt-6\.2-sol.*中.*轻量复核.*同宿主复核/);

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
      next_step_hint: '自定义下一步提示 <script>bad()</script>',
    },
  }, 'team-1');
  assert.equal(collectByClass(fuseCustomCard, 'team-gate-title')[0].textContent, '自动复核未通过 · 请你确认');
  assert.equal(collectByClass(fuseCustomCard, 'team-gate-goal')[0].textContent, '对照本轮目标：验证移动端布局');
  assert.equal(collectByClass(fuseCustomCard, 'team-gate-summary')[0].textContent, '执行与验证角色的原始回执共 0 条，省略 0 条。');
  const fuseCustomNext = collectByClass(fuseCustomCard, 'team-gate-next')[0];
  assert.equal(fuseCustomNext.textContent, '自定义下一步提示 <script>bad()</script>');
  assert.equal(fuseCustomNext.children.length, 0);

  const fuseFallbackCard = sandbox.renderTeamEventCard({
    team_meta: {
      kind: 'gate',
      gate_verdict: 'FUSE_WARNING',
      hard_issues: [{action_required: 'needs_execution', reason: '缺少实测'}],
    },
  }, 'team-1');
  assert.equal(
    collectByClass(fuseFallbackCard, 'team-gate-next')[0].textContent,
    '已达自动打回上限，下方/上方将直接展示当前回复；你可继续追问，或在顶部验收清单中豁免或删除不适用项。',
  );
  assert.equal(collectByClass(fullGateCard, 'team-gate-goal').length, 0);
  assert.equal(collectByClass(fullGateCard, 'team-gate-next').length, 0);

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
  sandbox.$ = prevLevelDollar;

  console.log('test_teams_ui.cjs OK');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
