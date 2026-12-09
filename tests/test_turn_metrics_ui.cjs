'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy} = require('./harness/frontend.cjs');

function makeEl(tag = 'div', id = '') {
  const attrs = new Map();
  const classes = new Set();
  const el = {
    tagName: tag.toUpperCase(),
    id,
    hidden: false,
    title: '',
    textContent: '',
    innerHTML: '',
    dataset: {},
    children: [],
    parentNode: null,
    _className: '',
    get className() { return this._className; },
    set className(v) {
      this._className = String(v || '');
      classes.clear();
      for (const c of this._className.split(/\s+/).filter(Boolean)) classes.add(c);
    },
    classList: {
      add(...cs) { for (const c of cs) classes.add(c); el._className = [...classes].join(' '); },
      remove(...cs) { for (const c of cs) classes.delete(c); el._className = [...classes].join(' '); },
      toggle(c, force) {
        const next = force === undefined ? !classes.has(c) : !!force;
        if (next) classes.add(c); else classes.delete(c);
        el._className = [...classes].join(' ');
        return next;
      },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    addEventListener() {},
    removeEventListener() {},
    append(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === 'object') {
          n.parentNode = el;
          el.children.push(n);
        }
      }
    },
    prepend(...nodes) {
      for (let i = nodes.length - 1; i >= 0; i--) {
        const n = nodes[i];
        if (n && typeof n === 'object') {
          n.parentNode = el;
          el.children.unshift(n);
        }
      }
    },
    insertBefore(node, ref) {
      if (!node) return node;
      node.parentNode = el;
      const idx = ref ? el.children.indexOf(ref) : -1;
      if (idx >= 0) el.children.splice(idx, 0, node);
      else el.children.push(node);
      return node;
    },
    replaceChildren(...nodes) {
      el.children = [];
      el.append(...nodes);
    },
    remove() {
      if (!el.parentNode) return;
      const idx = el.parentNode.children.indexOf(el);
      if (idx >= 0) el.parentNode.children.splice(idx, 1);
      el.parentNode = null;
    },
    querySelector(sel) {
      const wantClass = sel.startsWith('.') ? sel.slice(1).split(/[\s.]/)[0] : '';
      const walk = node => {
        for (const child of node.children || []) {
          if (wantClass && child.classList?.contains(wantClass)) return child;
          const nested = walk(child);
          if (nested) return nested;
        }
        return null;
      };
      return walk(el);
    },
  };
  return el;
}

function createHarness() {
  const byId = new Map();
  const getEl = (id, tag = 'div') => {
    if (!byId.has(id)) byId.set(id, makeEl(tag, id));
    return byId.get(id);
  };
  const scope = {
    $: id => getEl(id),
    document: {
      visibilityState: 'visible',
      createElement: tag => makeEl(tag),
      createTextNode: text => ({nodeType: 3, textContent: String(text || '')}),
      getElementById: id => getEl(id),
      querySelector: () => null,
    },
    numberFormat: new Intl.NumberFormat('zh-CN'),
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    selected: 's1',
    draft: false,
    tasks: [],
    serverMessages: [],
    currentTurnMetrics: null,
    followup: null,
    selectedProvider: () => 'antigravity',
    providerName: () => 'Antigravity',
    assistantLabel: el => { el.textContent = 'Antigravity'; },
    renderMarkdown: (el, text) => { el.textContent = String(text || ''); },
    copyText: async () => true,
    nextStepNode: () => makeEl('div'),
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    Date,
    Math,
    Number,
    String,
    Array,
    Map,
    Set,
    JSON,
    Intl,
  };
  scope.globalThis = scope;
  scope.window = scope;
  vm.createContext(scope);
  vm.runInContext(legacy('usage.js', 'messages.js'), scope);
  return {scope, getEl};
}

test('usageText and usageTooltip render live elapsed time + tokens while running and breakdown when completed', () => {
  const {scope, getEl} = createHarness();
  const nowMs = 1_700_000_065_000;
  const runningTask = {
    session_id: 's1',
    status: 'running',
    turn_started_at: 1_700_000_000, // 65s ago
    current_turn_tokens: 260_400,
    current_turn_usage: {
      total_tokens: 260_400,
      input_tokens: 15_900,
      cache_read_tokens: 243_200,
      cache_write_tokens: 0,
      output_tokens: 1_300,
      steps: 4,
    },
  };
  scope.tasks = [runningTask];
  scope.renderDetailUsage(runningTask, nowMs);
  const el = getEl('detail-usage', 'span');
  assert.equal(el.textContent, '已用时 1分05秒 · 260K tok');
  assert.equal(el.classList.contains('is-live'), true);
  assert.match(el.title, /当前处理耗时：1分05秒/);
  assert.match(el.title, /输入 15,900/);
  assert.match(el.title, /缓存命中 243,200/);
  assert.match(el.title, /输出 1,300/);
  assert.match(el.title, /模型调用：4 步/);

  const doneTask = {
    session_id: 's1',
    status: 'completed',
    last_turn_duration_ms: 42300,
    last_turn_tokens: 274200,
    last_turn_usage: {
      total_tokens: 274200,
      input_tokens: 15959,
      cache_read_tokens: 244693,
      output_tokens: 1261,
    },
    total_tokens: 1250000,
  };
  scope.renderDetailUsage(doneTask, nowMs);
  assert.equal(el.textContent, '耗时 42秒 · 274K tok');
  assert.equal(el.classList.contains('is-live'), false);
  assert.match(el.title, /处理耗时：42秒/);
  assert.match(el.title, /会话累计：1,250,000 tok/);
});

test('messageNode renders per-turn duration + token badge on assistant replies and updateProcessSummary shows live metrics', () => {
  const {scope} = createHarness();
  const msg = {
    role: 'assistant',
    phase: 'final_answer',
    text: '全部改好了',
    timestamp: '2026-11-28T00:30:00Z',
    reply_source: 'app',
    turn_metrics: {
      duration_ms: 18400,
      tokens: 12850,
      input_tokens: 1500,
      cache_read_tokens: 11000,
      output_tokens: 350,
      steps: 2,
    },
  };
  const node = scope.messageNode(msg, 'm0');
  const badge = node.querySelector('.msg-turn-metrics');
  assert.ok(badge, 'assistant final reply should render .msg-turn-metrics');
  assert.equal(badge.textContent, '18秒 · 13K tok');
  assert.match(badge.title, /处理耗时：18秒/);
  assert.match(badge.title, /Token 消耗：12,850 tok/);
  assert.match(badge.title, /模型调用：2 步/);

  // Live process pill gets .process-pill-metrics when live, hides when completed
  const procItem = {
    role: 'assistant',
    phase: 'commentary',
    text: '检查日志中',
    timestamp: '2026-11-28T00:30:05Z',
    reply_source: 'app',
  };
  const procNode = scope.messageNode(procItem, 'p0');
  scope.updateProcessSummary(procNode, [procItem], 'app', true, 0, [], '已用时 9秒 · 12K tok', '当前处理耗时：9秒');
  const liveMetric = procNode.querySelector('.process-pill-metrics');
  assert.ok(liveMetric);
  assert.equal(liveMetric.hidden, false);
  assert.equal(liveMetric.textContent, '已用时 9秒 · 12K tok');

  scope.updateProcessSummary(procNode, [procItem], 'app', false, 0, [], '', '');
  assert.equal(liveMetric.hidden, true);

  // Live thinking card works cleanly before first tool step appears
  const thinkNode = scope.liveThinkingCardNode('已用时 4秒', '当前处理耗时：4秒');
  const thinkMetric = thinkNode.querySelector('.live-thinking-metrics');
  assert.equal(thinkMetric.textContent, '已用时 4秒');
  scope.updateLiveThinkingCard(thinkNode, '已用时 11秒 · 5K tok', '当前处理耗时：11秒');
  assert.equal(thinkMetric.textContent, '已用时 11秒 · 5K tok');
});

test('durationText carries rounded seconds cleanly across 10s, 60s, and 60m boundaries without 60秒', () => {
  const {scope} = createHarness();
  assert.equal(scope.durationText(0), '0.0秒');
  assert.equal(scope.durationText(9949), '9.9秒');
  assert.equal(scope.durationText(9950), '10秒');
  assert.equal(scope.durationText(59499), '59秒');
  assert.equal(scope.durationText(59500), '1分0秒');
  assert.equal(scope.durationText(2039600), '34分0秒');
  assert.equal(scope.durationText(3599600), '1小时0分');
  assert.equal(scope.durationText(3661000), '1小时1分');
});
