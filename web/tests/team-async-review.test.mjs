import assert from 'node:assert/strict';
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
  let clsName = '';
  const classSet = new Set();
  const el = {
    tagName: tag.toUpperCase(),
    get className() { return clsName; },
    set className(val) {
      clsName = String(val || '');
      classSet.clear();
      for (const c of clsName.split(/\s+/).filter(Boolean)) classSet.add(c);
    },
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
      add(...cls) {
        for (const c of cls) classSet.add(c);
        clsName = [...classSet].join(' ');
      },
      remove(...cls) {
        for (const c of cls) classSet.delete(c);
        clsName = [...classSet].join(' ');
      },
      toggle(c, f) {
        if (f === undefined ? !classSet.has(c) : f) classSet.add(c);
        else classSet.delete(c);
        clsName = [...classSet].join(' ');
      },
      contains(c) { return classSet.has(c); },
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
    const m = /^(\w*)((?:\.[\w-]+)+)$/.exec(trimmed);
    if (!m) return false;
    if (m[1] && node.tagName !== m[1].toUpperCase()) return false;
    const classes = m[2].slice(1).split('.');
    return classes.every((cls) => node.classList?.contains(cls));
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

function createReviewContext({tasks = [], selected = 'team-1', fetchImpl, withConversation = false} = {}) {
  const nodes = new Map();
  const $ = (id) => {
    if (!nodes.has(id)) nodes.set(id, makeEl('div'));
    return nodes.get(id);
  };
  const refreshCalls = [];
  const refreshMessagesCalls = [];
  const showTaskCalls = [];

  const ctx = vm.createContext({
    $,
    tasks,
    selected,
    draft: null,
    followup: null,
    serverMessages: [],
    pendingPhotos: [],
    questionGroups: [],
    document: {
      createElement: makeEl,
      createTextNode: (textContent) => ({textContent}),
    },
    Tatai: {
      toast: {show: () => {}},
    },
    uiText: (_key, fallback) => fallback,
    currentComputerEpoch: () => '1:local',
    isCurrentComputerEpoch: () => true,
    fetch: fetchImpl || (async () => ({ok: true, data: {ok: true}})),
    readJson: async (res) => res.data ?? {},
    renderList: () => {},
    showTask: () => showTaskCalls.push(true),
    renderConversation: () => {},
    refreshMessages: () => refreshMessagesCalls.push(true),
    refresh: (opts) => { refreshCalls.push(opts); return Promise.resolve(); },
    renderTeamFlowBar: () => {},
    renderMarkdown: (el, src) => { el.textContent = src; },
    providerName: (p) => p,
    hostIcon: () => makeEl('span'),
    localBoard: () => true,
    AbortController,
    setTimeout,
    clearTimeout,
  });

  if (withConversation) {
    Object.assign(ctx, {
      messages: $('messages'),
      messageNodes: new Map(),
      finalOnly: false,
      selectedProvider: () => 'codex',
      optimisticItems: () => [],
      conversationScroller: {beforeRender: () => {}, afterRender: () => {}},
    });
    vm.runInContext(legacy('teams.js', 'messages.js', 'conversation.js'), ctx);
    ctx.renderComposer = () => {};
    ctx.renderTeamFlowBar = () => {};
  } else {
    vm.runInContext(legacy('teams.js'), ctx);
  }
  return {ctx, $, refreshCalls, refreshMessagesCalls, showTaskCalls};
}

function makeAlertItem(overrides = {}) {
  return {
    role: 'assistant',
    phase: 'final_answer',
    text: '',
    team_meta: {
      kind: 'async_review_alert',
      alert_id: 'alert-42',
      status: 'open',
      reviewer_host: 'claude',
      reviewer_model: 'claude/sonnet',
      checked_files: ['a.py', 'b.py', 'c.py', 'd.py', 'e.py'],
      summary: '检测到未加锁写入与空指针风险',
      findings: [
        {
          severity: 'P0',
          file: 'tatai/core/team_orchestrator.py',
          title: '并发写状态缺少锁保护',
          reason: '后台线程直接更新 session 状态 <script>alert(1)</script>',
          impact: '并发回调可能覆盖最新状态',
        },
        {
          severity: 'P1',
          file: 'web/src/legacy/teams.js',
          title: '缺少空值兜底',
          reason: 'findings 为 null 时未校验数组类型',
          impact: '渲染阶段可能抛异常',
        },
      ],
      ...overrides,
    },
  };
}

test('isTeamOrchestrationItem returns false and renderConversation renders alert outside orchestration fold', () => {
  const {ctx} = createReviewContext({
    tasks: [{session_id: 'team-1', provider: 'codex', status: 'completed', team: {enabled: true, status: 'completed'}}],
    withConversation: true,
  });

  const alertItem = makeAlertItem();
  assert.equal(ctx.isTeamOrchestrationItem(alertItem, false), false);

  ctx.serverMessages = [
    {role: 'user', text: '请帮我优化编队'},
    {role: 'assistant', phase: 'final_answer', text: '中间分工', team_meta: {kind: 'handoff', from_mention: '3-1', to_mention: '2-1'}},
    {role: 'assistant', phase: 'final_answer', text: '已完成全部改动。', team_meta: {kind: 'role_reply'}},
    alertItem,
  ];
  ctx.renderConversation();

  const directAlert = ctx.messages.children.find((node) => node.classList?.contains('team-async-review-card'));
  assert.ok(directAlert, 'alert card should be rendered as a top-level timeline child');
  assert.equal(ctx.messages.children.at(-1), directAlert);
  const fold = ctx.messages.querySelector('details.team-orchestration-group');
  assert.ok(fold, 'handoff remains folded in orchestration group');
  assert.equal(fold.querySelector('.team-async-review-card'), null);
});

test('open alert renders title, meta, summary, P0/P1 pills, file path, reason, impact, and action buttons', () => {
  const {ctx} = createReviewContext();
  const card = ctx.renderTeamEventCard(makeAlertItem(), 'team-1');

  assert.equal(card.tagName, 'SECTION');
  assert.equal(card.classList.contains('team-async-review-card'), true);
  assert.equal(card.classList.contains('is-resolved'), false);
  assert.equal(card.getAttribute('data-alert-id'), 'alert-42');

  assert.equal(card.querySelector('.team-async-review-title').textContent, '后台异构代码审查发现高危问题');
  assert.equal(card.querySelector('.team-async-review-meta').textContent, 'claude/sonnet · 5 个文件');
  assert.equal(card.querySelector('.team-async-review-status'), null);
  assert.equal(card.querySelector('.team-async-review-summary').textContent, '检测到未加锁写入与空指针风险');

  const rows = card.querySelectorAll('.team-async-review-finding');
  assert.equal(rows.length, 2);

  const p0 = rows[0].querySelector('.team-async-review-sev.is-p0');
  assert.ok(p0);
  assert.equal(p0.textContent, 'P0');
  assert.equal(rows[0].querySelector('code.team-async-review-file').textContent, 'tatai/core/team_orchestrator.py');
  assert.equal(
    rows[0].querySelector('.team-async-review-reason').textContent,
    '并发写状态缺少锁保护：后台线程直接更新 session 状态 <script>alert(1)</script>',
  );
  assert.equal(rows[0].querySelector('.team-async-review-reason').innerHTML, '');
  assert.equal(rows[0].querySelector('.team-async-review-impact').textContent, '影响：并发回调可能覆盖最新状态');

  const p1 = rows[1].querySelector('.team-async-review-sev.is-p1');
  assert.ok(p1);
  assert.equal(p1.textContent, 'P1');

  const buttons = collectButtons(card);
  assert.equal(buttons.length, 2);
  assert.equal(buttons[0].textContent, '一键让编队修复');
  assert.equal(buttons[0].classList.contains('is-primary'), true);
  assert.equal(buttons[1].textContent, '忽略');
  assert.equal(buttons[1].classList.contains('is-dismiss'), true);
});

test('resolved alerts render status badge and omit action buttons', () => {
  const {ctx} = createReviewContext();

  const fixedCard = ctx.renderTeamEventCard(makeAlertItem({status: 'fix_dispatched', reviewer_model: '', reviewer_host: 'codex', checked_files: []}), 'team-1');
  assert.equal(fixedCard.classList.contains('is-resolved'), true);
  assert.equal(fixedCard.querySelector('.team-async-review-status').textContent, '已派发修复');
  assert.equal(fixedCard.querySelector('.team-async-review-meta').textContent, 'codex');
  assert.equal(fixedCard.querySelector('.team-async-review-actions'), null);
  assert.equal(collectButtons(fixedCard).length, 0);

  const dismissedCard = ctx.renderTeamEventCard(makeAlertItem({status: 'dismissed'}), 'team-1');
  assert.equal(dismissedCard.classList.contains('is-resolved'), true);
  assert.equal(dismissedCard.querySelector('.team-async-review-status').textContent, '已忽略');
  assert.equal(dismissedCard.querySelector('.team-async-review-actions'), null);
  assert.equal(collectButtons(dismissedCard).length, 0);
});

test('fix and dismiss buttons disable during request, send exact POST payloads, resolve optimistically, and handle errors', async () => {
  const fetchCalls = [];
  let resolveFetch;
  const {ctx, refreshCalls, refreshMessagesCalls, showTaskCalls} = createReviewContext({
    tasks: [{session_id: 'team-1', status: 'completed', team: {enabled: true, status: 'completed'}}],
    fetchImpl: (url, opts) => {
      fetchCalls.push({url, method: opts.method, body: JSON.parse(opts.body)});
      return new Promise((resolve) => { resolveFetch = resolve; });
    },
  });

  // 1. Primary button: async_review_fix
  const fixCard = ctx.renderTeamEventCard(makeAlertItem({alert_id: 'alert-fix-1'}), 'team-1');
  const [fixBtn, dismissBtn1] = collectButtons(fixCard);
  const fixPromise = fixBtn.click();
  assert.equal(fixBtn.disabled, true);
  assert.equal(dismissBtn1.disabled, true);
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, '/api/sessions/team-1/team');
  assert.equal(fetchCalls[0].method, 'POST');
  assert.deepEqual(fetchCalls[0].body, {action: 'async_review_fix', alert_id: 'alert-fix-1'});

  resolveFetch({ok: true, data: {ok: true, team: {enabled: true, status: 'running'}}});
  await fixPromise;
  assert.equal(fixCard.classList.contains('is-resolved'), true);
  assert.equal(fixCard.querySelector('.team-async-review-status').textContent, '已派发修复');
  assert.equal(fixCard.querySelector('.team-async-review-actions'), null);
  assert.equal(ctx.tasks[0].team.status, 'running');
  assert.ok(showTaskCalls.length >= 1);
  assert.ok(refreshMessagesCalls.length >= 1);
  assert.equal(refreshCalls.at(-1)?.silent, true);

  // 2. Dismiss button: async_review_dismiss
  fetchCalls.length = 0;
  const dismissCard = ctx.renderTeamEventCard(makeAlertItem({alert_id: 'alert-dismiss-2'}), 'team-2');
  const [, dismissBtn2] = collectButtons(dismissCard);
  const dismissPromise = dismissBtn2.click();
  assert.deepEqual(fetchCalls[0], {
    url: '/api/sessions/team-2/team',
    method: 'POST',
    body: {action: 'async_review_dismiss', alert_id: 'alert-dismiss-2'},
  });
  resolveFetch({ok: true, data: {ok: true}});
  await dismissPromise;
  assert.equal(dismissCard.classList.contains('is-resolved'), true);
  assert.equal(dismissCard.querySelector('.team-async-review-status').textContent, '已忽略');
  assert.equal(dismissCard.querySelector('.team-async-review-actions'), null);

  // 3. Error handling: re-enables buttons and displays inline error text
  fetchCalls.length = 0;
  const errCard = ctx.renderTeamEventCard(makeAlertItem({alert_id: 'alert-err-3'}), 'team-1');
  const [errFixBtn, errDismissBtn] = collectButtons(errCard);
  const errPromise = errFixBtn.click();
  assert.equal(errFixBtn.disabled, true);
  assert.equal(errDismissBtn.disabled, true);
  resolveFetch({ok: false, status: 409, data: {error: '当前编队正在运行，请稍后重试'}});
  await errPromise;

  assert.equal(errCard.classList.contains('is-resolved'), false);
  assert.equal(errFixBtn.disabled, false);
  assert.equal(errDismissBtn.disabled, false);
  assert.ok(errCard.querySelector('.team-async-review-actions'));
  const errorNode = errCard.querySelector('.team-async-review-error');
  assert.equal(errorNode.hidden, false);
  assert.equal(errorNode.textContent, '当前编队正在运行，请稍后重试');
});
