'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

class TextNode {
  constructor(text) { this.nodeType = 3; this.textContent = String(text); }
  remove() {
    const siblings = this.parentNode?.childNodes;
    if (siblings) siblings.splice(siblings.indexOf(this), 1);
    this.parentNode = null;
  }
}

class Element extends TextNode {
  constructor(tag) {
    super('');
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.className = '';
    this.open = false;
    this.childNodes = [];
    this.dataset = {};
    this.listeners = {};
    this.attributes = {};
    this.classList = {
      contains: name => this.className.split(/\s+/).includes(name),
      add: name => { if (!this.classList.contains(name)) this.className += ' ' + name; },
      remove: name => { this.className = this.className.split(/\s+/).filter(c => c !== name).join(' '); },
    };
  }

  get textContent() { return this.childNodes.map(child => child.textContent).join(''); }
  set textContent(text) {
    this.replaceChildren(...(String(text) ? [new TextNode(text)] : []));
  }
  set innerHTML(_) { assert.fail('system trigger content must be constructed as text'); }
  get children() { return this.childNodes.filter(child => child.nodeType === 1); }
  get firstChild() { return this.childNodes[0] || null; }
  get nextSibling() {
    const siblings = this.parentNode?.childNodes;
    return siblings?.[siblings.indexOf(this) + 1] || null;
  }
  append(...nodes) { nodes.forEach(node => this.insertBefore(node, null)); }
  insertBefore(node, next) {
    node.remove();
    const index = next ? this.childNodes.indexOf(next) : this.childNodes.length;
    assert.ok(index >= 0);
    node.parentNode = this;
    this.childNodes.splice(index, 0, node);
  }
  replaceChildren(...nodes) {
    this.childNodes ||= [];
    for (const child of [...this.childNodes]) child.remove();
    this.append(...nodes);
  }
  querySelectorAll(selector) {
    if (selector.includes(', ')) return selector.split(', ').flatMap(part => this.querySelectorAll(part));
    const attribute = /^\[data-([\w-]+)(?:="([^"]+)")?\]$/.exec(selector);
    const [tag, ...classes] = selector.split('.');
    return this.children.flatMap(node => [
      ...(attribute
        ? [node].filter(el => {
          const value = el.dataset[attribute[1].replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())];
          return value !== undefined && (attribute[2] === undefined || value === attribute[2]);
        })
        : (!tag || node.tagName === tag.toUpperCase()) && classes.every(name => node.classList.contains(name)) ? [node] : []),
      ...node.querySelectorAll(selector),
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  contains(child) { return child === this || this.children.some(node => node.contains(child)); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  fire(name, event) { return this.listeners[name]?.(event); }
}

const user = {role: 'user', text: '真实用户发言', timestamp: 1700000000};
const xss = '<img src=x onerror=alert(1)>';
const requestId = 'workflow_test';
function systemTrigger(kind = 'workflow', extra = {}) {
  return {
    role: 'event', kind: 'system_trigger', phase: 'event', timestamp: 1700000100, request_id: requestId,
    text: '触发摘要',
    trigger: {
      kind, summary: '触发摘要 ' + xss, user_note: '用户备注 ' + xss, prompt: '任务提示词\n' + xss,
      details: [{label: '结果 ' + xss, value: '/run/long/artifact\n' + xss}],
      raw_context: {status: 'raw-state-value', data: xss}, ...extra,
    },
  };
}

function fixture(...files) {
  const messages = new Element('div');
  const task = {session_id: 's1', status: 'completed', provider: 'codex'};
  const copied = [];
  let latestUserTime;
  const ctx = vm.createContext({
    selected: 's1', tasks: [task], messages, finalOnly: true, followup: null, serverMessages: [],
    currentTurnMetrics: null, messageNodes: new Map(), optimisticBySession: new Map(),
    document: {
      createElement: tag => new Element(tag),
      createElementNS: (_ns, tag) => new Element(tag),
      createTextNode: text => new TextNode(text),
    },
    $: () => null,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    dateTime: new Intl.DateTimeFormat('zh-CN', {timeZone: 'UTC', timeStyle: 'short'}),
    parseMessageTimeMs: ts => typeof ts === 'number' ? (ts < 1e12 ? ts * 1000 : ts) : Date.parse(ts),
    renderMarkdown: (node, value) => { node.textContent = value; },
    assistantLabel: node => { node.textContent = 'Codex'; },
    decorateTeamStepSummary: (node, item) => { node.textContent = item.team_meta.role_id; },
    selectedProvider: () => 'codex', conversationScroller: {beforeRender() {}, afterRender() {}},
    copyText: async text => { copied.push(text); return true; },
    setTimeout() {}, clearTimeout() {},
    Tatai: {approvals: {setLatestUserMessageTime: (_sid, time) => { latestUserTime = time; }}},
  });
  vm.runInContext(legacy(...files), ctx);
  return {ctx, task, messages, copied, latestUserTime: () => latestUserTime};
}

const triggerTypes = {
  async_watch: '异步守望', schedule: '定时任务', schedule_new: '定时新建会话',
  post_deploy_continue: '部署后续跑', workflow: '工作流触发', gate_rework: '终验返修',
  async_review_fix: '后台审查修复',
};

test('七类事件默认收起，展开后安全展示结构化详情、备注、提示词与原始数据', async () => {
  const icons = new Set();
  const click = {preventDefault() {}, stopPropagation() {}};
  for (const [kind, label] of Object.entries(triggerTypes)) {
    const {ctx, copied} = fixture('messages.js', 'usage.js');
    const item = systemTrigger(kind);
    const node = ctx.messageNode(item, 'server-1');
    assert.equal(node.tagName, 'SECTION');
    assert.equal(node.className, 'message system-trigger');
    assert.equal(node.dataset.kind, 'system_trigger');
    assert.equal(node.dataset.triggerKind, kind);
    const fold = node.querySelector('.system-trigger-details');
    assert.equal(fold.open, false);
    assert.deepEqual(fold.children.map(child => child.tagName), ['SUMMARY', 'DIV']);
    const summary = fold.children[0];
    assert.equal(summary.querySelector('.system-trigger-badge').textContent, label);
    assert.equal(summary.querySelector('.system-trigger-note-inline').textContent, '备注：' + item.trigger.user_note);
    assert.equal(summary.querySelector('.system-trigger-summary-text').textContent, item.trigger.summary);
    assert.equal(summary.querySelector('.system-trigger-time').textContent, ctx.formatMessageTime(item.timestamp));
    assert.equal(summary.querySelector('.system-trigger-chev').textContent, '详情');
    icons.add(summary.querySelector('svg').querySelector('path').attributes.d);
    fold.open = true;
    fold.fire('toggle');
    const body = fold.children[1];
    assert.equal(body.querySelector('.system-trigger-user-note').textContent, '补充备注' + item.trigger.user_note);
    assert.equal(body.querySelector('dt').textContent, item.trigger.details[0].label);
    assert.equal(body.querySelector('dd').textContent, item.trigger.details[0].value);
    assert.equal(body.querySelector('.system-trigger-prompt-label').textContent,
      ['workflow', 'schedule_new'].includes(kind) ? '任务指令' : '续跑指令');
    assert.equal(body.querySelector('.system-trigger-prompt').textContent, item.trigger.prompt);
    const raw = body.querySelector('.system-trigger-raw');
    assert.equal(raw.open, false);
    assert.equal(raw.querySelector('pre').textContent, JSON.stringify(item.trigger.raw_context, null, 2));
    assert.equal(node.querySelector('img'), null);
    const [copyPrompt, copyRaw] = body.querySelectorAll('.copy-button');
    await copyPrompt.fire('click', click);
    await copyRaw.fire('click', click);
    assert.deepEqual(copied, [item.trigger.prompt, raw.querySelector('pre').textContent]);
    assert.equal(copyPrompt.textContent, '已复制');
    assert.equal(ctx.messageNode(item, 'server-4').querySelector('details').open, true);
  }
  assert.equal(icons.size, 6);
});

test('站内搜索能同时展开系统事件和原始数据，并保留字符串原样', () => {
  const {ctx, messages} = fixture('messages.js', 'ui-polish.js', 'usage.js');
  const raw = '原始状态\nraw-state-value ' + xss;
  const item = systemTrigger('async_watch', {raw_context: raw});
  messages.append(ctx.messageNode(item, 'server-1'));
  vm.runInContext("chatSearchOpen=true; chatSearchQuery='raw-state-value'", ctx);
  assert.equal(ctx.applyChatSearch({scroll: false}), 1);
  const detail = messages.querySelector('.system-trigger-details');
  const rawDetails = detail.querySelector('.system-trigger-raw');
  assert.equal(detail.open, true);
  assert.equal(rawDetails.open, true);
  assert.equal(rawDetails.querySelector('pre').textContent, raw);
});

test('工作流发件箱以系统条展示并按请求编号结算，保留失败和取消操作', () => {
  const {ctx} = fixture('outbox.js', 'followups.js', 'sync.js');
  const row = {requestId, text: '触发摘要', state: 'queued', createdAt: 1700000100};
  const plainIdRow = {...row, requestId: 'explicit-marker', system_trigger: true};
  ctx.reconcileOutbox('s1', [row, plainIdRow]);
  const pending = ctx.optimisticItems('s1');
  assert.equal(pending[1].system_trigger, true);
  for (const item of pending) {
    const node = ctx.optimisticNode(item);
    assert.equal(node.className, 'message system-trigger is-pending');
    assert.match(node.textContent, /工作流触发触发摘要发送中/);
    assert.equal(node.querySelector('.bubble'), null);
    for (const state of ['failed', 'canceled']) {
      const terminal = ctx.optimisticNode({...item, state});
      assert.equal(terminal.querySelector('.retry-button'), null);
      assert.ok(terminal.querySelector('.dismiss-button'));
    }
  }
  const trigger = systemTrigger();
  assert.equal(ctx.itemAppearsInMessages(row, [trigger]), true);
  assert.equal(ctx.itemAppearsInMessages(row, [{...trigger, request_id: 'other'}]), false);
  assert.equal(ctx.itemAppearsInMessages(row, [{role: 'user', text: row.text}]), false);
  pending[0].state = 'failed';
  ctx.serverMessages = [trigger];
  assert.equal(ctx.pruneOptimisticForSelected('s1'), true);
  assert.equal(pending.length, 1);
  ctx.reconcileOutbox('s1', [{...row, state: 'failed'}, plainIdRow]);
  assert.equal(pending.length, 1, 'stale outbox response does not restore the delivered row');
});

test('发件箱优先透传触发类型，类型更新参与快照比较，未知类型回退工作流', () => {
  const {ctx} = fixture('outbox.js', 'followups.js');
  for (const [kind, label] of Object.entries(triggerTypes)) {
    const row = {requestId: 'marked-event', system_trigger: true, triggerKind: kind, text: '任务目标', state: 'failed'};
    assert.equal(ctx.reconcileOutbox('s1', [row]), true);
    const item = ctx.optimisticItems('s1')[0];
    assert.equal(item.triggerKind, kind);
    for (const state of ['failed', 'canceled']) {
      const node = ctx.optimisticNode({...item, state});
      assert.equal(node.dataset.triggerKind, kind);
      assert.equal(node.querySelector('.system-trigger-badge').textContent, label);
      assert.equal(node.querySelector('.retry-button'), null);
      assert.ok(node.querySelector('.dismiss-button'));
    }
  }
  for (const kind of [undefined, 'unknown', '__proto__']) {
    ctx.reconcileOutbox('s1', [{requestId: 'marked-event', system_trigger: true, triggerKind: kind, state: 'failed'}]);
    const node = ctx.optimisticNode(ctx.optimisticItems('s1')[0]);
    assert.equal(node.dataset.triggerKind, 'workflow');
    assert.equal(node.querySelector('.system-trigger-badge').textContent, '工作流触发');
  }
  const human = ctx.optimisticNode({requestId: 'human-request', text: '人工追问', state: 'failed'});
  assert.ok(human.querySelector('.retry-button'));
  assert.ok(human.querySelector('.dismiss-button'));
});

test('编排在系统事件处切轮，最终答复模式保留事件且审批基准仍是最近的人工发言', () => {
  const {ctx, messages, latestUserTime, task} = fixture('messages.js', 'conversation.js', 'worktree.js', 'outbox.js', 'usage.js');
  task.team = {enabled: true, status: 'settled'};
  const step = {role: 'assistant', text: '编排步骤', phase: 'final_answer',
    team_meta: {kind: 'role_reply', role_id: '2-1', is_intermediate: true}};
  const answer = {role: 'assistant', phase: 'final_answer', text: '本轮终答'};
  const trigger = systemTrigger();
  ctx.optimisticItems('s1').push({requestId: 'another', system_trigger: true, state: 'queued', createdAt: 1700000200});
  ctx.serverMessages = [user, step, trigger, step, answer];
  ctx.renderConversation();
  assert.equal(latestUserTime(), user.timestamp);
  assert.equal(messages.querySelectorAll('.message.user').length, 1);
  const [first, second] = messages.querySelectorAll('.team-orchestration-group');
  assert.notEqual(first, second);
  const visible = messages.querySelector('.system-trigger-details');
  assert.equal(visible.parentNode.parentNode, messages);
  assert.equal(first.nextSibling, visible.parentNode);
  assert.equal(visible.parentNode.nextSibling, second);
  assert.equal(ctx.hasTeamFinalReplyAfter([{items: [step]}, {items: [trigger]}, {items: [answer]}], 1), false);
  assert.equal(ctx.isOptimisticEcho(trigger, [{requestId}]), true);
  assert.equal(ctx.isOptimisticEcho({...trigger, request_id: null}, [{requestId, text: trigger.text}]), false);
  visible.open = true;
  ctx.serverMessages[2] = {...trigger, trigger: {...trigger.trigger, summary: '更新后的摘要'}};
  ctx.renderConversation();
  const rebuilt = messages.querySelector('.system-trigger-details');
  assert.notEqual(rebuilt, visible);
  assert.equal(rebuilt.open, true, 'refresh before the native toggle event preserves the current state');
  assert.match(rebuilt.children[0].textContent, /更新后的摘要/);
});

test('单模型和编队都只折叠早期自主轮次，新轮追加和刷新保留展开态', () => {
  for (const team of [false, true]) {
    const {ctx, messages, task} = fixture('messages.js', 'conversation.js', 'worktree.js', 'outbox.js', 'usage.js');
    if (team) task.team = {enabled: true, status: 'settled'};
    const final = text => ({role: 'assistant', phase: 'final_answer', text, turn_metrics: {tokens: 38, duration_ms: 1000}});
    const deploy = systemTrigger('post_deploy_continue');
    const watch = systemTrigger('async_watch');
    ctx.serverMessages = [user, final('已提交'), deploy, final('已部署'), watch, final('回测完成')];
    ctx.renderConversation();
    const fold = messages.querySelector('.autonomous-cycle-group');
    const body = fold.querySelector('.autonomous-cycle-body');
    assert.equal(fold.open, false);
    assert.match(fold.children[0].textContent, /2 轮中间进展.*1 次部署.*76 tok/);
    assert.match(body.textContent, /已提交.*已部署/s);
    assert.doesNotMatch(body.textContent, /回测完成/);
    assert.equal(messages.children[0].classList.contains('user'), true);
    assert.equal(messages.children.at(-2).dataset.triggerKind, 'async_watch');
    assert.match(messages.children.at(-1).textContent, /回测完成/);
    fold.open = true;
    fold.fire('toggle');
    ctx.serverMessages.push(systemTrigger('schedule'), final('最新进展'));
    ctx.renderConversation();
    assert.equal(messages.querySelector('.autonomous-cycle-group'), fold);
    assert.match(fold.children[0].textContent, /3 轮中间进展.*1 次部署.*1 次守望/);
    assert.equal(fold.open, true);
    ctx.messageNodes.clear();
    ctx.renderConversation();
    assert.equal(messages.querySelector('.autonomous-cycle-group').open, true);
    assert.match(messages.children.at(-1).textContent, /最新进展/);
  }
});

test('硬边界把旧轮次切段并留在主流，单编排段保持原样', () => {
  const {ctx, task} = fixture('messages.js', 'conversation.js', 'followups.js');
  const final = {role: 'assistant', phase: 'final_answer', text: '报告'};
  const watch = systemTrigger('async_watch');
  const restart = {kind:'checkpoint',team_meta:{kind:'checkpoint',checkpoint_kind:'service_restart',checkpoint_id:'current'}};
  task.team = {status:'paused_checkpoint', checkpoint:{kind:'service_restart',checkpoint_id:'current'}};
  const protectedGroups = [
    {items:[user]}, {items:[{role:'user',kind:'user_confirmation'}]}, {questionPrompt:true,items:[final]},
    {items:[restart]}, {items:[{kind:'gate',gate_verdict:'FUSE_WARNING'}]}, {items:[{kind:'gate',gate_verdict:'ACCEPTED'}]},
    {items:[systemTrigger('workflow')]}, {items:[systemTrigger('schedule_new')]},
    {items:[{team_meta:{kind:'system',event:'l4_archive_blocked'}}]},
    ...['mode_divider','async_review_alert','error','probe_wait_start','probe_wait_done','stage_duration_notice','stage_budget_bypassed']
      .map(kind=>({items:[{role:'assistant',kind}]})),
    {optimistic:{requestId:'queued'}},
  ];
  for (const group of protectedGroups) {
    ctx.messageNodes.clear();
    const entries = [{items:[final]}, {items:[watch]}, {items:[final]}, group,
      {items:[final]}, {items:[watch]}, {items:[final]}].map((g,start)=>({node:new Element('div'),groups:[{start,...g}]}));
    const nodes = ctx.foldAutonomousCycles(entries,new Set(),task);
    assert.equal(nodes.filter(node=>node.classList.contains('autonomous-cycle-group')).length,2);
    assert.equal(nodes[3],entries[3].node);
  }
  const entries = [{items:[final],orchestration:true}, {items:[watch]}, {items:[final]}]
    .map((group,start)=>({node:new Element('div'),groups:[{start,...group}]}));
  assert.equal(ctx.foldAutonomousCycles(entries,new Set(),task)[0],entries[0].node);
});

test('最终答复模式下搜索可展开旧轮，流程与部署定位能恢复完整对话', () => {
  const {ctx,messages} = fixture('messages.js','conversation.js','teams.js','worktree.js','ui-polish.js');
  ctx.$ = id => id==='messages' ? messages : null;
  ctx.setFinalOnly = next => { ctx.finalOnly=next; messages.classList.remove('final-only-mode'); };
  const batch = new Element('section');
  batch.dataset.batchId='deploy-42';
  batch.dataset.scrollKey='server-1';
  batch.textContent='发布批次定位命中词';
  let scrolled=0;
  batch.scrollIntoView=()=>scrolled++;
  const entries = [{role:'event',kind:'worktree_deploy_event'},systemTrigger('async_watch')]
    .map((item,start)=>({node:start===0?batch:new Element('section'),groups:[{start,items:[item]}]}));
  messages.classList.add('final-only-mode');
  messages.append(...ctx.foldAutonomousCycles(entries,new Set(),{}));
  const fold=messages.querySelector('.autonomous-cycle-group');
  vm.runInContext("chatSearchOpen=true; chatSearchQuery='发布批次定位命中词'",ctx);
  assert.equal(ctx.applyChatSearch({scroll:false}),1);
  assert.equal(fold.open,true);
  assert.ok(fold.querySelector('.chat-search-hit.is-active'));
  fold.open=false;
  assert.equal(ctx.scrollToTeamServerMessage(1),true);
  assert.equal(fold.open,true);
  assert.equal(ctx.finalOnly,false);
  messages.classList.add('final-only-mode');
  ctx.finalOnly=true;
  fold.open=false;
  vm.runInContext("pendingWorktreeBatch={sessionId:selected,batchId:'deploy-42',epoch:worktreeEpoch()}",ctx);
  ctx.scrollToPendingWorktreeBatch();
  assert.equal(fold.open,true);
  assert.equal(ctx.finalOnly,false);
  assert.equal(scrolled,2);
});

test('编队流程、终验状态和耗时统计只读取系统事件之后的轮次', () => {
  const {ctx, task} = fixture('teams.js', 'usage.js');
  task.team = {enabled: true, status: 'settled', roles: [], final_gate_state: {status: 'fuse_warning', round: 1}};
  const step = tokens => ({role: 'assistant', phase: 'final_answer', turn_metrics: {tokens, duration_ms: tokens * 100},
    team_meta: {kind: 'role_reply', role_id: '2-1'}});
  const accepted = {kind: 'gate', role: 'assistant', team_meta: {kind: 'gate', gate_verdict: 'PASS', round: 1}};
  ctx.serverMessages = [user, step(10), accepted, systemTrigger()];
  assert.equal(ctx.resolvedTeamGateFromMessages(task), null);
  assert.equal(ctx.selectedTurnMetrics(task), null);
  task.prompt_at = user.timestamp;
  task.turn_started_at = user.timestamp;
  assert.equal(ctx.liveTurnStartMs(task), 1700000100000);
  ctx.serverMessages.push(step(7));
  assert.equal(ctx.selectedTurnMetrics(task).tokens, 7);
  const flow = ctx.buildTeamFlowModel(task, ctx.serverMessages);
  assert.equal(flow.totalTokens, 7);
  assert.equal(flow.totalDurationMs, 700);
});

test('静默自动派发失败走继续执行，普通未落地的人工消息仍可原样重发', () => {
  const {ctx, task} = fixture('composer.js');
  const followup = {status: 'failed', client_request_id: requestId, original_prompt: '内部续跑指令'};
  assert.equal(ctx.didFollowupPromptLand(followup, [systemTrigger()]), true);
  assert.equal(ctx.didFollowupPromptLand(followup, [{...systemTrigger(), request_id: 'other', text: followup.original_prompt}]), false);
  ctx.followup = {...followup, suppress_outbox: true};
  ctx.optimisticItems = () => [{requestId, text: followup.original_prompt, state: 'failed'}];
  const retry = ctx.retryableTurnError(task);
  assert.equal(retry.mode, 'continue');
  assert.doesNotMatch(retry.prompt, /内部续跑指令/);
  ctx.followup = {...followup, client_request_id: 'manual', original_prompt: user.text};
  ctx.optimisticItems = () => [];
  assert.equal(ctx.retryableTurnError(task).mode, 'resend');
  assert.equal(ctx.retryableTurnError(task).prompt, user.text);
});
