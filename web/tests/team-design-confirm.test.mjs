import assert from 'node:assert/strict';
import fs from 'node:fs';
import {createRequire} from 'node:module';
import path from 'node:path';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const {legacy} = require(path.join(ROOT, 'tests/harness/frontend.cjs'));

function makeEl(tag = 'div') {
  const listeners = {};
  const attrs = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    className: '',
    textContent: '',
    innerHTML: '',
    hidden: false,
    open: false,
    disabled: false,
    value: '',
    placeholder: '',
    title: '',
    type: '',
    dataset: {},
    children: [],
    get firstChild() { return this.children[0] || null; },
    get nextSibling() {
      const siblings = this.parentNode?.children;
      return siblings?.[siblings.indexOf(this) + 1] || null;
    },
    style: {},
    classList: {
      _set: new Set(),
      add(...cls) { for (const c of cls) this._set.add(c); },
      remove(...cls) { for (const c of cls) this._set.delete(c); },
      toggle(c, f) {
        if (f === undefined ? !this._set.has(c) : f) this._set.add(c);
        else this._set.delete(c);
      },
      contains(c) { return this._set.has(c) || el.className.split(/\s+/).includes(c); },
    },
    append(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === 'object') n.parentNode = this;
        this.children.push(n);
      }
    },
    prepend(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === 'object') n.parentNode = this;
      }
      this.children.unshift(...nodes);
    },
    replaceChildren(...nodes) {
      this.children = [];
      this.append(...nodes);
    },
    insertBefore(node, next) {
      if (node.parentNode) node.remove();
      const index = next ? this.children.indexOf(next) : this.children.length;
      assert.ok(index >= 0);
      node.parentNode = this;
      this.children.splice(index, 0, node);
    },
    setAttribute(k, v) { attrs.set(k, String(v)); this[k] = v; },
    getAttribute(k) { return attrs.get(k) ?? null; },
    hasAttribute(k) { return attrs.has(k); },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    dispatch(ev, options = {}) {
      let result;
      const event = {target: this, preventDefault() {}, ...options};
      for (const fn of listeners[ev] || []) result = fn(event);
      if (typeof this[`on${ev}`] === 'function') result = this[`on${ev}`](event);
      return result;
    },
    click() { return this.dispatch('click'); },
    remove() {
      this._removed = true;
      const siblings = this.parentNode?.children;
      if (siblings) {
        const idx = siblings.indexOf(this);
        if (idx >= 0) siblings.splice(idx, 1);
      }
      this.parentNode = null;
    },
    querySelectorAll(selector) {
      return findAll(this, (node) => node !== el && matchesSelector(node, selector));
    },
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    },
  };
  return el;
}

function matchesSelector(node, selector) {
  if (!node || typeof node !== 'object') return false;
  return selector.split(',').some((part) => {
    const trimmed = part.trim();
    if (trimmed === '.team-checkpoint-actions button') {
      return node.tagName === 'BUTTON' && node.parentNode?.classList?.contains('team-checkpoint-actions');
    }
    const cls = /^(\w*)\.([\w-]+)$/.exec(trimmed);
    if (cls) {
      return (!cls[1] || node.tagName === cls[1].toUpperCase()) && node.classList?.contains(cls[2]);
    }
    return false;
  });
}

function findAll(node, predicate, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (predicate(node)) out.push(node);
  for (const ch of node.children || []) findAll(ch, predicate, out);
  return out;
}

function collectButtons(node) {
  return findAll(node, (n) => n.tagName === 'BUTTON');
}

function collectText(node) {
  if (!node) return '';
  if (typeof node === 'string') return node;
  return [node.textContent || '', ...(node.children || []).map(collectText)].join(' ');
}

function createTeamsContext({tasks = [], selected = 'team-1', fetchImpl, renderMarkdownImpl} = {}) {
  const nodes = new Map();
  const $ = (id) => {
    if (!nodes.has(id)) nodes.set(id, makeEl('div'));
    return nodes.get(id);
  };
  const refreshCalls = [];
  const showTaskCalls = [];
  const renderConversationCalls = [];
  const toastCalls = [];
  const markdownCalls = [];

  const ctx = vm.createContext({
    $,
    tasks,
    selected,
    draft: null,
    followup: null,
    serverMessages: [],
    pendingPhotos: [],
    questionGroups: [],
    document: {createElement: makeEl},
    Tatai: {
      toast: {show: (msg, level) => toastCalls.push({msg, level})},
    },
    uiText: (_key, fallback) => fallback,
    currentComputerEpoch: () => '1:local',
    isCurrentComputerEpoch: () => true,
    fetch: fetchImpl || (async () => ({ok: true, data: {ok: true}})),
    readJson: async (res) => res.data ?? {},
    renderList: () => {},
    showTask: () => showTaskCalls.push(true),
    renderConversation: () => renderConversationCalls.push(true),
    refresh: (opts) => { refreshCalls.push(opts); return Promise.resolve(); },
    renderTeamFlowBar: () => {},
    renderMarkdown: renderMarkdownImpl || ((el, src, inlineImages, opts) => {
      markdownCalls.push({el, src, inlineImages, opts});
      el.innerHTML = `<sanitized>${String(src).replace(/<script[\s\S]*?<\/script>/gi, '')}</sanitized>`;
      el.textContent = src;
    }),
    providerName: (p) => ({codex: 'Codex', claude: 'Claude', antigravity: 'Antigravity'}[p] || p),
    localBoard: () => true,
    antigravityUsesCli: () => false,
    stopActionFor: () => null,
    isStaleFollowup: () => false,
    confirmationPendingForComposer: () => false,
    composerSubmitBusy: () => false,
    currentQueuedItems: () => [],
    followupSendingLabel: () => false,
    AbortController,
    setTimeout,
    clearTimeout,
  });

  vm.runInContext(legacy('teams.js', 'composer.js'), ctx);
  return {ctx, $, refreshCalls, showTaskCalls, renderConversationCalls, toastCalls, markdownCalls};
}

function makeDesignTask({
  status = 'paused_checkpoint',
  checkpointId = 'cp-design-1',
  reason = 'architecture_choice',
  coordinator = '3-1',
  proposal = '### 设计方案\n- 采用事件驱动分层\n- <script>alert(1)</script>',
  wavePreview = [
    {role_id: 'coder_a', mention: '2-1', role_name: '前端工程师', action_mode: 'code', slice: 'Slice A', scope: 'web/src', brief: '实现方案确认卡片'},
    {role_id: 'coder_b', mention: '2-2', role_name: '后端工程师 <img src=x onerror=alert(2)>', action_mode: 'code', slice: '', scope: 'server/', brief: '补齐 dismiss_checkpoint 接口 <script>x</script>'},
  ],
} = {}) {
  return {
    session_id: 'team-1',
    provider: 'codex',
    status: 'completed',
    prompt_at: 100,
    team: {
      enabled: true,
      name: '方案协同组',
      mode: 'dynamic',
      status,
      roles: [
        {id: 'lead', name: '总控架构师', mention: '3-1', host: 'claude', level: '3-1', action_mode: 'plan'},
        {id: 'coder_a', name: '前端工程师', mention: '2-1', host: 'codex', level: '2-1', action_mode: 'code'},
      ],
      checkpoint: status === 'paused_checkpoint' ? {
        kind: 'design_confirm',
        checkpoint_id: checkpointId,
        design_gate_reason: reason,
        design_proposal: proposal,
        pending_wave_preview: wavePreview,
        has_pending_wave: wavePreview.length > 0,
        design_coordinator_mention: coordinator,
      } : null,
    },
  };
}

function designMessage(proposal, text = '', meta = {}) {
  return {
    role: 'assistant',
    phase: 'final_answer',
    text,
    team_meta: {
      kind: 'checkpoint', checkpoint_kind: 'design_confirm', checkpoint_id: 'cp-design-1',
      design_proposal: proposal, ...meta,
    },
  };
}

test('active design_confirm renders borderless plain markdown with lightweight action bar and collapsed task list', () => {
  const task = makeDesignTask({reason: 'cross_boundary_contract', coordinator: '3-1'});
  const {ctx, markdownCalls} = createTeamsContext({tasks: [task]});

  const node = ctx.renderTeamEventCard({
    role: 'assistant',
    text: '',
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'design_confirm',
      checkpoint_id: 'cp-design-1',
      design_gate_reason: 'cross_boundary_contract',
      design_proposal: task.team.checkpoint.design_proposal,
      pending_wave_preview: task.team.checkpoint.pending_wave_preview,
      has_pending_wave: true,
      design_coordinator_mention: '3-1',
    },
  }, 'team-1');

  assert.equal(node.tagName, 'DIV');
  assert.ok(node.classList.contains('team-design-plain'));
  assert.ok(node.classList.contains('is-active'));
  assert.ok(!node.classList.contains('team-checkpoint-card'));
  assert.ok(!node.classList.contains('is-design-confirm'));
  assert.equal(node.querySelector('.team-checkpoint-title'), null);
  assert.equal(node.querySelector('.team-design-reason-pill'), null);
  assert.equal(node.querySelector('.team-design-proposal'), null);

  const bodyEl = node.querySelector('.team-design-body');
  assert.ok(bodyEl?.classList.contains('markdown'));
  assert.equal(markdownCalls.length, 1);
  assert.equal(markdownCalls[0].src, task.team.checkpoint.design_proposal);
  assert.equal(markdownCalls[0].opts.sessionId, 'team-1');
  assert.ok(!bodyEl.innerHTML.includes('<script>'));

  const actionBar = node.querySelector('.team-design-action-bar');
  assert.ok(actionBar);
  assert.equal(actionBar.querySelector('.team-design-action-label').textContent, '待确认后开始执行（2 项）');

  const waveDetails = actionBar.querySelector('details.team-design-wave-preview');
  assert.ok(waveDetails);
  assert.equal(waveDetails.open, false);
  assert.equal(waveDetails.querySelector('summary.team-design-wave-summary').textContent, '查看待执行任务（2 项）');
  const rows = waveDetails.querySelectorAll('li.team-design-wave-row');
  assert.equal(rows.length, 2);
  assert.match(collectText(rows[0]), /@2-1 · 前端工程师/);
  assert.match(collectText(rows[0]), /Slice A · web\/src/);
  assert.match(collectText(rows[0]), /实现方案确认卡片/);
  // Raw strings stay in textContent (never innerHTML)
  assert.equal(rows[1].innerHTML, '');
  assert.match(rows[1].querySelector('.team-design-wave-role').textContent, /<img src=x onerror=alert\(2\)>/);
  assert.match(rows[1].querySelector('.team-design-wave-brief').textContent, /<script>x<\/script>/);

  const buttons = collectButtons(node);
  assert.equal(buttons.length, 2);
  assert.equal(buttons[0].dataset.action, 'confirm-design');
  assert.equal(buttons[0].className, 'send');
  assert.equal(buttons[0].textContent, '确认开始');
  assert.equal(buttons[1].dataset.action, 'dismiss-design');
  assert.equal(buttons[1].className, 'subtle-button team-design-dismiss-btn');
  assert.equal(buttons[1].textContent, '暂不执行');

  const hintEl = node.querySelector('.team-design-hint');
  assert.ok(hintEl);
  assert.equal(hintEl.textContent, '或直接在下方输入修改意见');
});

test('design_confirm maps all reason labels cleanly in flow model and omits empty proposal/wave blocks', () => {
  const reasonCases = [
    ['premise_flip', '前提变更'],
    ['cross_boundary_contract', '跨端契约变更'],
    ['architecture_choice', '架构选型'],
    ['plan_promised', '先确认方案'],
    ['plan_only', '方案确认'],
    ['uncommitted_escalation', '升级前确认'],
    ['explicit_confirm_design', '方案确认'],
    ['', '方案确认'],
    ['unknown_reason', '方案确认'],
  ];

  for (const [reason, expected] of reasonCases) {
    const task = makeDesignTask({reason, proposal: '', wavePreview: []});
    const {ctx} = createTeamsContext({tasks: [task]});
    assert.equal(ctx.designConfirmReasonLabel(reason), expected);
    const node = ctx.renderTeamEventCard({
      team_meta: {
        kind: 'checkpoint',
        checkpoint_kind: 'design_confirm',
        checkpoint_id: 'cp-design-1',
        design_gate_reason: reason,
        design_proposal: '',
        pending_wave_preview: [],
        has_pending_wave: false,
      },
    }, 'team-1');
    assert.ok(node.classList.contains('team-design-plain'));
    assert.equal(node.querySelector('.team-design-summary'), null);
    assert.equal(node.querySelector('.team-design-body'), null);
    assert.equal(node.querySelector('details.team-design-wave-preview'), null);
    assert.equal(node.querySelector('.team-design-action-label').textContent, '待你确认后开始执行');
  }
});

test('historical checkpoint text with Markdown renders once as clean plain markdown without card chrome', () => {
  const task = makeDesignTask({status: 'completed'});
  const {ctx, markdownCalls} = createTeamsContext({tasks: [task]});
  const samples = [
    '普通正文\n第二行',
    '### 原方案',
    '---',
    '- 执行步骤',
    '| 模块 | 改动 |',
    '```js',
    '检查 `verify()`',
    '**确认选项**',
    '第一行<br>第二行',
    '### 原方案\n---\n**确认** `verify()`<br>\n\n| 模块 | 改动 |\n| --- | --- |\n| A | 兼容 |',
  ];

  for (const text of samples) {
    const node = ctx.renderTeamEventCard({
      text,
      team_meta: {kind: 'checkpoint', checkpoint_kind: 'design_confirm', design_proposal: ''},
    }, 'team-1');
    const body = node.querySelector('.team-design-body');
    assert.ok(node.classList.contains('team-design-plain'));
    assert.ok(!node.classList.contains('team-checkpoint-card'));
    assert.ok(body?.classList.contains('markdown'), text);
    assert.equal(node.querySelector('.team-design-summary'), null);
    assert.equal(node.querySelector('.team-design-action-bar'), null);
    assert.equal(markdownCalls.at(-1).el, body);
    assert.equal(markdownCalls.at(-1).src, text);
    assert.equal(markdownCalls.at(-1).opts.sessionId, 'team-1');
  }
  assert.equal(markdownCalls.length, samples.length);
});

test('design_confirm omits summary when proposalText is present and falls back to summary only when proposal is empty', () => {
  const task = makeDesignTask({wavePreview: []});
  const {ctx, markdownCalls} = createTeamsContext({tasks: [task]});
  const templateSummary = '@3-1 已完成只读方案规划，等待你确认后派发编码波次（待执行 2 项工单，首棒 @2-1）。';
  const nodeWithProposal = ctx.renderTeamEventCard({
    text: templateSummary,
    team_meta: {kind: 'checkpoint', checkpoint_kind: 'design_confirm', checkpoint_id: 'cp-design-1'},
  }, 'team-1');
  assert.equal(nodeWithProposal.querySelector('.team-design-summary'), null);
  assert.equal(nodeWithProposal.querySelector('.team-design-body').textContent, task.team.checkpoint.design_proposal);
  assert.equal(markdownCalls.length, 1);

  const emptyProposalTask = makeDesignTask({proposal: '', wavePreview: []});
  const {ctx: ctx2, markdownCalls: md2} = createTeamsContext({tasks: [emptyProposalTask]});
  const nodeFallback = ctx2.renderTeamEventCard({
    text: '请确认采用方案 A',
    team_meta: {kind: 'checkpoint', checkpoint_kind: 'design_confirm', checkpoint_id: 'cp-design-1', design_proposal: ''},
  }, 'team-1');
  assert.equal(nodeFallback.querySelector('.team-design-body'), null);
  const summary = nodeFallback.querySelector('.team-design-summary');
  assert.ok(summary?.classList.contains('markdown'));
  assert.equal(summary.textContent, '请确认采用方案 A');
  assert.equal(md2.length, 1);
});

test('historical/resolved design_confirm renders only clean markdown body and suppresses system pause template', () => {
  const completedTask = makeDesignTask({status: 'completed'});
  const {ctx} = createTeamsContext({tasks: [completedTask]});
  const templateSummary = '@3-1 已完成只读方案规划，等待你确认后派发编码波次（待执行 2 项工单，首棒 @2-1）。';

  const historicalNode = ctx.renderTeamEventCard({
    text: templateSummary,
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'design_confirm',
      checkpoint_id: 'cp-old',
      design_gate_reason: 'plan_only',
      design_proposal: '历史方案',
      pending_wave_preview: [{role_name: '前端工程师'}],
    },
  }, 'team-1');

  assert.ok(historicalNode.classList.contains('team-design-plain'));
  assert.ok(!historicalNode.classList.contains('is-active'));
  assert.ok(!historicalNode.classList.contains('team-checkpoint-card'));
  assert.ok(!historicalNode.classList.contains('is-design-confirm'));
  assert.equal(historicalNode.hidden, false);
  assert.equal(historicalNode.querySelector('.team-checkpoint-title'), null);
  assert.equal(historicalNode.querySelector('.team-design-reason-pill'), null);
  assert.equal(historicalNode.querySelector('.team-design-resolved-badge'), null);
  assert.equal(historicalNode.querySelector('.team-design-summary'), null);
  assert.equal(historicalNode.querySelector('details.team-design-wave-preview'), null);
  assert.equal(historicalNode.querySelector('.team-design-action-bar'), null);
  assert.equal(historicalNode.querySelector('.team-design-body').textContent, '历史方案');
  assert.equal(collectButtons(historicalNode).length, 0);
  assert.equal(historicalNode.querySelector('.team-design-hint'), null);

  // Historical checkpoint with only the system pause template sentence and no proposal should be hidden
  const templateOnlyNode = ctx.renderTeamEventCard({
    text: templateSummary,
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'design_confirm',
      checkpoint_id: 'cp-old-2',
      design_proposal: '',
    },
  }, 'team-1');
  assert.equal(templateOnlyNode.hidden, true);
  assert.equal(templateOnlyNode.children.length, 0);

  // Also check mismatched checkpoint_id while another checkpoint is active
  const pausedOther = makeDesignTask({status: 'paused_checkpoint', checkpointId: 'cp-new'});
  const {ctx: ctx2} = createTeamsContext({tasks: [pausedOther]});
  const staleNode = ctx2.renderTeamEventCard({
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'design_confirm',
      checkpoint_id: 'cp-old',
      design_gate_reason: 'architecture_choice',
      design_proposal: '旧方案',
    },
  }, 'team-1');
  assert.ok(staleNode.classList.contains('team-design-plain'));
  assert.ok(!staleNode.classList.contains('is-active'));
  assert.equal(staleNode.querySelector('.team-design-action-bar'), null);
  assert.equal(collectButtons(staleNode).length, 0);
});

test('active design_confirm removes proposal and summary already displayed in the preceding reply', () => {
  const task = makeDesignTask();
  const {ctx, markdownCalls} = createTeamsContext({tasks: [task]});
  const longReply = '🧪'.repeat(7997) + '  继续说明';
  const samples = [
    ['### 方案\r\n落实变更', '  ### 方案\n落实变更\n'],
    ['落实变更', '### 方案\n落实变更\n附加背景'],
    ['🧪'.repeat(7997) + '…', longReply],
  ];
  for (const [proposal, precedingReplyText] of samples) {
    const node = ctx.renderTeamEventCard(designMessage(proposal, precedingReplyText.trim()), 'team-1', {
      precedingReplyText,
    });
    assert.equal(node.hidden, false);
    assert.equal(node.querySelector('.team-design-body'), null);
    assert.equal(node.querySelector('.team-design-summary'), null);
    assert.equal(node.querySelector('details.team-design-wave-preview').open, false);
    assert.equal(collectButtons(node).length, 2);
    assert.ok(node.querySelector('.team-design-hint'));
  }
  assert.equal(markdownCalls.length, 0);
});

test('active design_confirm keeps the added contract and unrelated text', () => {
  const {ctx, markdownCalls} = createTeamsContext({tasks: [makeDesignTask()]});
  const precedingReplyText = '### 方案\n落实变更';
  const increment = '### 方案与施工契约\n- 独立验证配置';
  const node = ctx.renderTeamEventCard(designMessage(
    precedingReplyText + '\r\n\r\n' + increment, '需要确认施工范围',
  ), 'team-1', {precedingReplyText});
  assert.equal(node.querySelector('.team-design-body').textContent, increment);
  assert.equal(node.querySelector('.team-design-summary'), null);
  assert.equal(markdownCalls.at(-1).src, increment);

  const partial = '### 方案…';
  const unrelated = ctx.renderTeamEventCard(designMessage(partial), 'team-1', {precedingReplyText});
  assert.equal(unrelated.querySelector('.team-design-body').textContent, partial);
});

test('resolved design_confirm hides repeated or body-less checkpoints completely', () => {
  const {ctx, markdownCalls} = createTeamsContext({tasks: [makeDesignTask({status: 'completed'})]});
  const precedingReplyText = '已展示的方案';
  for (const proposal of [precedingReplyText, '']) {
    const node = ctx.renderTeamEventCard(designMessage(proposal), 'team-1', {precedingReplyText});
    assert.equal(node.hidden, true);
    assert.equal(node.children.length, 0);
  }
  const waveOnly = ctx.renderTeamEventCard(designMessage('', '', {
    pending_wave_preview: [{role_name: '前端工程师'}],
  }), 'team-1', {precedingReplyText});
  assert.equal(waveOnly.hidden, true);
  assert.equal(waveOnly.children.length, 0);
  assert.equal(markdownCalls.length, 0);
});

test('renderConversation dedupes against the adjacent visible reply and updates cached checkpoints', () => {
  const task = makeDesignTask();
  const {ctx, $} = createTeamsContext({tasks: [task]});
  const renderOrder = [];
  Object.assign(ctx, {
    messages: $('messages'),
    messageNodes: new Map(),
    finalOnly: false,
    selectedProvider: () => 'codex',
    hostIcon: () => makeEl('span'),
    optimisticItems: () => [],
    conversationScroller: {
      beforeRender: () => renderOrder.push('before'),
      afterRender: () => renderOrder.push('after'),
    },
  });
  ctx.document.createTextNode = (textContent) => ({textContent});
  vm.runInContext(legacy('messages.js', 'conversation.js'), ctx);
  ctx.renderComposer = () => renderOrder.push('composer');
  ctx.renderTeamFlowBar = () => {};

  const proposal = '### 方案\n  需要验证页面';
  const reply = {role: 'assistant', phase: 'final_answer', text: proposal, team_meta: {kind: 'role_reply'}};
  const checkpoint = designMessage(proposal);
  const compaction = {role: 'system', kind: 'compaction'};
  const restart = designMessage('', '', {checkpoint_kind: 'service_restart', checkpoint_id: 'old'});
  const render = (...items) => {
    ctx.serverMessages = [...items, checkpoint];
    ctx.renderConversation();
    return ctx.messages.children.at(-1);
  };

  const active = render(reply, compaction, restart);
  assert.deepEqual(renderOrder, ['before', 'composer', 'after']);
  assert.equal(active.hidden, false);
  assert.equal(active.querySelector('.team-design-body'), null);

  task.team.status = 'completed';
  task.team.checkpoint = null;
  const resolved = render(reply, compaction, restart);
  assert.equal(resolved.hidden, true);
  assert.equal(render(reply, compaction, restart), resolved);
  const changed = render({...reply, text: proposal + '\n附加背景'}, compaction, restart);
  assert.equal(changed.hidden, true);
  assert.notEqual(changed, resolved);
  const independent = render({...reply, text: '### 方案\n  需要验证接口'}, compaction, restart);
  assert.equal(independent.hidden, false);
  assert.equal(independent.querySelector('.team-design-body').textContent, proposal);
  assert.equal(independent.querySelector('.team-design-action-bar'), null);
  assert.equal(render(reply, compaction, restart).hidden, true);

  const foldedReply = {...reply, team_meta: {...reply.team_meta, is_intermediate: true}};
  assert.equal(render(reply, foldedReply, compaction).hidden, false);
  const fold = ctx.messages.querySelector('details.team-orchestration-group');
  assert.equal(fold.open, false);
  assert.equal(render(reply, {role: 'user', text: '补充需求'}).hidden, false);
  const divider = {role: 'assistant', kind: 'mode_divider', text: '切换编排模式'};
  assert.equal(render(reply, divider).hidden, false);
  const otherCheckpoint = designMessage('', '', {checkpoint_kind: 'stage_confirm', checkpoint_id: 'old'});
  assert.equal(render(reply, otherCheckpoint).hidden, false);
});

test('confirm button invokes continue_checkpoint and dismiss button invokes dismissDesignCheckpoint cleanly', async () => {
  const fetchCalls = [];
  let nextResp = {
    ok: true,
    data: {
      ok: true,
      team: {enabled: true, status: 'completed', checkpoint: null},
    },
  };
  const task = makeDesignTask({coordinator: '3-1'});
  const {ctx, refreshCalls, showTaskCalls, renderConversationCalls} = createTeamsContext({
    tasks: [task],
    fetchImpl: async (url, opts) => {
      fetchCalls.push({url, opts: {...opts, body: JSON.parse(opts.body)}});
      return nextResp;
    },
  });

  const card = ctx.renderTeamEventCard({
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'design_confirm',
      checkpoint_id: 'cp-design-1',
      design_gate_reason: 'plan_only',
      design_proposal: '方案内容',
      pending_wave_preview: [],
      has_pending_wave: false,
      design_coordinator_mention: '3-1',
    },
  }, 'team-1');

  const [confirmBtn, dismissBtn] = collectButtons(card);
  await dismissBtn.click();
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, '/api/sessions/team-1/team');
  assert.deepEqual(fetchCalls[0].opts.body, {
    action: 'dismiss_checkpoint',
    checkpoint_id: 'cp-design-1',
  });
  assert.equal(ctx.tasks[0].team.status, 'completed');
  assert.equal(ctx.tasks[0].team.checkpoint, null);
  assert.ok(showTaskCalls.length >= 1);
  assert.ok(renderConversationCalls.length >= 1);
  assert.equal(refreshCalls.at(-1)?.silent, true);

  // Verify 409 error handling on dismissDesignCheckpoint restores buttons and shows feedback
  fetchCalls.length = 0;
  const pausedAgain = makeDesignTask({checkpointId: 'cp-design-2'});
  ctx.tasks = [pausedAgain];
  const card2 = ctx.renderTeamEventCard({
    team_meta: {
      kind: 'checkpoint',
      checkpoint_kind: 'design_confirm',
      checkpoint_id: 'cp-design-2',
      design_gate_reason: 'premise_flip',
      design_proposal: '方案二',
    },
  }, 'team-1');
  nextResp = {ok: false, status: 409, data: {error: '当前检查点已失效'}};
  const [, dismissBtn2] = collectButtons(card2);
  await dismissBtn2.click();
  assert.equal(fetchCalls.length, 1);
  assert.deepEqual(fetchCalls[0].opts.body, {
    action: 'dismiss_checkpoint',
    checkpoint_id: 'cp-design-2',
  });
  assert.equal(ctx.tasks[0].team.status, 'paused_checkpoint');
  assert.equal(dismissBtn2.disabled, false);
  assert.equal(dismissBtn2.textContent, '暂不执行');
  assert.equal(card2.querySelector('.team-checkpoint-feedback').textContent, '当前检查点已失效');

  // Verify confirm button calls continue_checkpoint
  fetchCalls.length = 0;
  nextResp = {ok: true, data: {ok: true, team: {enabled: true, status: 'running', checkpoint: null}}};
  const [confirmBtn2] = collectButtons(card2);
  await confirmBtn2.click();
  assert.equal(fetchCalls.length, 1);
  assert.deepEqual(fetchCalls[0].opts.body, {
    action: 'continue_checkpoint',
    note: '',
    checkpoint_id: 'cp-design-2',
  });
});

test('teamStateSummaryText, buildTeamFlowModel, and composer placeholder reflect design_confirm', () => {
  const task = makeDesignTask({reason: 'architecture_choice', coordinator: '2-1'});
  const {ctx, $} = createTeamsContext({tasks: [task]});

  const summary = ctx.teamStateSummaryText(task);
  assert.equal(summary, '方案待确认：点击上方「确认开始」执行，或输入补充意见直达 @2-1。');

  const flow = ctx.buildTeamFlowModel(task, []);
  assert.equal(flow.tone, 'paused');
  assert.equal(flow.headline, '方案待确认 · 架构选型');
  const pausedNode = flow.nodes.find((it) => it.type === 'node' && it.state === 'paused');
  assert.ok(pausedNode);
  assert.equal(pausedNode.subtext, '方案待确认');

  const actionBtn = makeEl('button');
  ctx.renderClaudeComposer(task, actionBtn);
  assert.equal(
    $('prompt').placeholder,
    '待确认：点击上方「确认开始」，或直接输入补充意见直达 @2-1…',
  );

  // Fallback to @3-1 when design_coordinator_mention is absent
  const fallbackTask = makeDesignTask({coordinator: ''});
  ctx.renderClaudeComposer(fallbackTask, actionBtn);
  assert.equal(
    $('prompt').placeholder,
    '待确认：点击上方「确认开始」，或直接输入补充意见直达 @3-1…',
  );
});

test('non-coding design_confirm uses continue-execution wording without coding assumptions', () => {
  const task = makeDesignTask({reason: '', proposal: '', wavePreview: []});
  assert.equal(task.team.checkpoint.has_pending_wave, false);
  task.team.checkpoint.reason = '';
  const {ctx, $} = createTeamsContext({tasks: [task]});
  const summary = ctx.teamStateSummaryText(task);
  assert.equal(summary, '待确认：点击上方「确认开始」继续执行，或输入补充意见直达 @3-1。');
  const flow = ctx.buildTeamFlowModel(task, []);
  assert.equal(flow.headline, '待确认：等待确认后继续执行');
  const pausedNode = flow.nodes.find((it) => it.type === 'node' && it.state === 'paused');
  assert.ok(pausedNode);
  assert.equal(pausedNode.title, '当前事项待确认，确认后继续执行');
  ctx.renderClaudeComposer(task, makeEl('button'));
  assert.equal($('prompt').placeholder, '待确认：点击上方「确认开始」，或直接输入补充意见直达 @3-1…');
  assert.doesNotMatch([summary, flow.headline, pausedNode.title, $('prompt').placeholder].join('\n'), /开始编码/);

  // A pending execution wave still uses plan wording even without a reason label.
  const pendingTask = makeDesignTask({reason: ''});
  assert.equal(ctx.buildTeamFlowModel(pendingTask, []).headline, '方案待确认：等待确认后开始执行');
});

test('design_confirm uses borderless full-width prose styles without 360px truncation or overflow', () => {
  const mobileCss = fs.readFileSync(path.join(ROOT, 'web/src/styles/mobile.css'), 'utf8');
  const teamsCss = fs.readFileSync(path.join(ROOT, 'web/src/styles/teams.css'), 'utf8');

  assert.match(mobileCss, /\.markdown code,\.process-content code\{[^}]*background:var\(--bg-muted/);
  assert.doesNotMatch(teamsCss, /@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)/i);
  assert.doesNotMatch(teamsCss, /\.team-checkpoint-card\.is-design-confirm/);
  assert.doesNotMatch(teamsCss, /\.team-design-proposal/);
  assert.doesNotMatch(teamsCss, /max-height\s*:\s*(?:360|260)px/);
  assert.match(teamsCss, /\.team-design-plain\{[^}]*width:100%[^}]*max-width:100%[^}]*min-width:0[^}]*overflow-wrap:anywhere/);
  assert.match(teamsCss, /\.team-design-plain \.markdown table\{[^}]*max-width:100%[^}]*overflow-x:auto/);
  assert.match(teamsCss, /\.team-design-action-bar\{[^}]*border-top:1px solid/);
  assert.match(teamsCss, /\.team-checkpoint-feedback\{[^}]*color:#991B1B/);
  assert.match(teamsCss, /\.team-flow-node\.is-probing\{[^}]*background:#EFF6FF/);
  assert.match(teamsCss, /\.team-flow-gate-chip\.gate-accepted\{background:#dcfce7;color:#166534\}/);
});
