'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

const html = page();

function makeEl(tag, id = '') {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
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
    listeners,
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
    get firstChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
    setAttribute(name, value) {
      attrs.set(name, String(value));
      if (name === 'id') this.id = String(value);
    },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    append(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === 'object') {
          if (n.parentNode) n.remove();
          n.parentNode = this;
        }
        this.children.push(n);
      }
    },
    prepend(...nodes) {
      for (const n of [...nodes].reverse()) {
        if (n && typeof n === 'object') {
          if (n.parentNode) n.remove();
          n.parentNode = this;
        }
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
    contains(target) {
      let cur = target;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    },
    matches(sel) {
      for (const part of sel.split(',')) {
        const s = part.trim();
        if (!s) continue;
        if (s.startsWith('.')) {
          if (this.classList.contains(s.slice(1))) return true;
        } else if (s.includes('.')) {
          const [t, c] = s.split('.');
          if ((!t || this.tagName === t.toUpperCase()) && this.classList.contains(c)) return true;
        } else if (this.tagName === s.toUpperCase()) {
          return true;
        }
      }
      return false;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (cur.matches && cur.matches(sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelector(sel) {
      const walk = (node) => {
        for (const child of node.children || []) {
          if (!child || typeof child !== 'object') continue;
          if (child.matches && child.matches(sel)) return child;
          const found = walk(child);
          if (found) return found;
        }
        return null;
      };
      return walk(this);
    },
    querySelectorAll(sel) {
      const out = [];
      const walk = (node) => {
        for (const child of node.children || []) {
          if (!child || typeof child !== 'object') continue;
          if (child.matches && child.matches(sel)) out.push(child);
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
    dispatch(type, event = {}) {
      const ev = {
        target: this,
        currentTarget: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...event,
      };
      for (const fn of listeners.get(type) || []) fn(ev);
      return ev;
    },
  };
  return el;
}

test('1. Quota buttons show each host and open the usage dashboard with working filters', async () => {
  assert.match(html, /class="mark brand-icon"[^>]*><svg viewBox="0 0 (?:16 16|24 24)"/);
  assert.ok(!html.includes("document.querySelector('.brand-icon').replaceChildren(hostIcon('claude'))"));
  for (const host of ['codex', 'claude', 'antigravity']) {
    assert.match(html, new RegExp('<button[^>]*id="quota-pill-' + host + '"[^>]*data-quota-host="' + host + '"'));
  }
  assert.match(html, /id="quota-usage-backdrop" hidden/);

  const elements = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) {
      const el = makeEl('div', id);
      if (id === 'quota-usage-backdrop') el.hidden = true;
      elements.set(id, el);
    }
    return elements.get(id);
  };
  const payloads = {
    '/api/usage-limits': {
      windows: [
        {windowDurationMins: 300, remainingPercent: 84, resetsAt: Date.now() / 1000 + 3600},
        {windowDurationMins: 10080, remainingPercent: 53, resetsAt: Date.now() / 1000 + 86400},
      ],
    },
    '/api/claude-usage-limits': {
      sampledAt: Date.now() / 1000 - 60,
      windows: [
        {windowDurationMins: 300, remainingPercent: 100, resetsAt: Date.now() / 1000 + 3600},
        {windowDurationMins: 10080, remainingPercent: 10, resetsAt: Date.now() / 1000 + 172800},
      ],
    },
    '/api/antigravity-usage-limits': {
      sampledAt: Date.now() / 1000 - 30,
      planTier: 'Pro',
      windows: [
        {windowDurationMins: 300, remainingPercent: 76, resetsAt: Date.now() / 1000 + 7200},
        {windowDurationMins: 10080, remainingPercent: 92, resetsAt: Date.now() / 1000 + 300000},
      ],
    },
  };

  const doc = {
    getElementById: getEl,
    createTextNode: value => String(value),
    createElement(tag) {
      const element = makeEl(tag);
      Object.defineProperty(element, 'lastElementChild', {get: () => element.children.at(-1)});
      element.focus = () => { doc.activeElement = element; };
      return element;
    },
    querySelectorAll: () => [],
    addEventListener(type, fn) { this[type] = fn; },
    removeEventListener(type) { delete this[type]; },
  };
  const clicks = [];
  getEl('quota-usage-close').focus = () => { doc.activeElement = getEl('quota-usage-close'); };
  const quotaPaths = [];
  const breakdown = {uncachedInputTokens: 10, cacheReadTokens: 80, cacheWriteTokens: 1, outputTokens: 20};
  const rows = [
    {...breakdown, sessionId: 'weighted-first', title: '测试会话甲', projectId: '/Users/test/project', projectName: '<img src=x>', projectPath: '/Users/test/project', models: ['gemini'], weighted: 140, weightedShare: 0.7, tokens: 100, tokenShare: 0.25, navigable: true, mergedCount: 2, lastActiveAt: 1},
    {...breakdown, sessionId: 'tokens-first', title: '测试会话乙', projectId: 'unknown', projectName: '未归属项目', projectPath: '', models: ['unknown'], weighted: 60, weightedShare: 0.3, tokens: 300, tokenShare: 0.75, navigable: true, mergedCount: 1},
  ];
  const {createQuotaUsage} = await import('../web/src/quota-usage/index.js');
  const quotaUsage = createQuotaUsage({document: doc, net: {
    async request(url) {
      quotaPaths.push(url);
      const query = new URLSearchParams(url.split('?')[1]);
      const empty = query.get('window') === '5h';
      const filtered = query.get('model') === 'unknown';
      const selected = empty ? [] : filtered ? [{...rows[1], tokenShare: 1, weightedShare: 1}] : rows;
      return {ok: true, json: async () => ({
        ok: true, sessions: selected, projectHome: '/Users/test',
        projects: selected.map(row => ({...row, id: row.projectId, name: row.projectName, path: row.projectPath, sessionCount: 1})),
        totals: {...breakdown, weighted: 200, tokens: 400, sessionCount: selected.length},
        models: empty ? [] : [
          {id: 'gemini', label: 'gemini', ...rows[0]}, {id: 'unknown', label: '未标注模型', ...rows[1]},
        ],
      })};
    },
  }});
  const scope = {
    Date, Math, Number, Object, Array, Map, Set, JSON,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    setTimeout() { return 1; },
    clearTimeout() {},
    $: getEl,
    document: doc,
    navigateToTask: (...args) => clicks.push(args),
    fetch: async (url) => {
      const payload = payloads[url.split('?')[0]] || {};
      const windows = url.endsWith('?refresh=1') ? payload.windows.map(w => ({...w, remainingPercent: 42})) : payload.windows;
      return {ok: true, text: async () => JSON.stringify({...payload, windows})};
    },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('api.js', 'usage.js', 'composer-bindings.js'), scope);
  scope.Tatai.quotaUsage = quotaUsage;

  await Promise.all([
    scope.loadUsageLimits(),
    scope.loadClaudeUsage(false),
    scope.loadAntigravityUsage(false),
  ]);

  assert.equal(getEl('quota-pill-codex').className, 'quota-pill');
  assert.equal(getEl('quota-pill-codex-win').textContent, '7d');
  assert.equal(getEl('quota-pill-codex-val').textContent, '53%');

  assert.equal(getEl('quota-pill-claude').className, 'quota-pill low');
  assert.equal(getEl('quota-pill-claude-win').textContent, '7d');
  assert.equal(getEl('quota-pill-claude-val').textContent, '10%');

  assert.equal(getEl('quota-pill-antigravity').className, 'quota-pill');
  assert.equal(getEl('quota-pill-antigravity-win').textContent, '5h');
  assert.equal(getEl('quota-pill-antigravity-val').textContent, '76%');

  scope.updateQuotaSummaryPill('claude', [{windowDurationMins: 300, remainingPercent: 15}]);
  assert.equal(getEl('quota-pill-claude').className, 'quota-pill low');
  scope.updateQuotaSummaryPill('claude', [{windowDurationMins: 300, remainingPercent: 16}]);
  assert.equal(getEl('quota-pill-claude').className, 'quota-pill');

  const flushed = () => new Promise(resolve => setImmediate(resolve));
  const query = () => new URLSearchParams(quotaPaths.at(-1).split('?')[1]);
  const buttonContaining = (id, key, value) => getEl(id).children.find(node => node.dataset[key] === value);
  const results = getEl('quota-usage-results');
  for (const host of ['codex', 'claude', 'antigravity']) {
    getEl('quota-pill-' + host).dispatch('click');
    await flushed();
    assert.equal(getEl('quota-usage-backdrop').hidden, false);
    assert.equal(query().get('host'), host);
    assert.equal(query().get('window'), '7d');
    assert.equal(buttonContaining('quota-usage-hosts', 'quotaHostTab', host).getAttribute('aria-pressed'), 'true');
    assert.equal(getEl(host + '-quota').hidden, false);
  }
  assert.equal(buttonContaining('quota-usage-hosts', 'quotaHostTab', 'antigravity').lastElementChild.textContent, '76%');
  const agyWindows = getEl('antigravity-quota-windows');
  agyWindows.children.at(-1).dispatch('click');
  await flushed();
  assert.equal(agyWindows.children[0].children[1].textContent, '42%');
  assert.equal(getEl('quota-pill-antigravity-val').textContent, '42%');
  assert.equal(buttonContaining('quota-usage-hosts', 'quotaHostTab', 'antigravity').lastElementChild.textContent, '42%');
  buttonContaining('quota-usage-models', 'quotaModel', 'gemini').dispatch('click');
  await flushed();
  assert.equal(query().get('model'), 'gemini');
  buttonContaining('quota-usage-hosts', 'quotaHostTab', 'claude').dispatch('click');
  await flushed();
  assert.equal(query().get('host'), 'claude');
  assert.equal(query().get('model'), 'all');
  const windows = getEl('claude-quota-windows');
  assert.equal(windows.children[0].children[1].textContent, '100%');
  assert.match(windows.children[0].children[2].textContent, /重置/);
  assert.equal(windows.lastElementChild?.className || windows.children.at(-1).className, 'quota-age quota-jump');
  windows.children.at(-1).dispatch('click');
  await flushed();
  assert.equal(windows.children[0].children[1].textContent, '42%');
  assert.equal(getEl('quota-pill-claude-val').textContent, '42%');
  assert.equal(buttonContaining('quota-usage-hosts', 'quotaHostTab', 'claude').lastElementChild.textContent, '42%');

  const ranking = () => results.querySelector('.quota-usage-ranking');
  const first = () => ranking().children[0];
  assert.equal(first().querySelector('.quota-usage-percent').textContent, '70%');
  assert.match(first().querySelector('.quota-usage-session-meta').textContent, /^<img src=x>/);
  const dimension = value => buttonContaining('quota-usage-groups', 'quotaGroup', value);
  const requests = quotaPaths.length;
  dimension('projects').dispatch('click');
  const topProject = () => first().querySelector('.quota-usage-project-link');
  assert.equal(topProject().textContent, '<img src=x>');
  const folder = first().querySelector('.quota-usage-session-meta');
  assert.equal(folder.textContent, '~/project');
  assert.equal(folder.title, '/Users/test/project');
  topProject().dispatch('click');
  assert.equal(topProject().getAttribute('aria-expanded'), 'true');
  assert.equal(first().querySelector('.quota-usage-project-sessions').children[0]
    .querySelector('.quota-usage-percent').textContent, '70%');
  buttonContaining('quota-usage-metrics', 'quotaMetric', 'tokens').dispatch('click');
  assert.equal(topProject().textContent, '未归属项目');
  assert.equal(first().querySelector('.quota-usage-percent').textContent, '75%');
  assert.equal(quotaPaths.length, requests);
  dimension('sessions').dispatch('click');
  assert.equal(quotaPaths.length, requests);
  buttonContaining('quota-usage-metrics', 'quotaMetric', 'tokens').dispatch('click');
  assert.equal(first().querySelector('.quota-usage-percent').textContent, '75%');
  assert.equal(first().querySelector('.quota-usage-session-link').dataset.quotaSession, 'tokens-first');

  buttonContaining('quota-usage-models', 'quotaModel', 'unknown').dispatch('click');
  await flushed();
  assert.equal(query().get('model'), 'unknown');
  assert.equal(ranking().children.length, 1);
  assert.equal(first().querySelector('.quota-usage-percent').textContent, '100%');

  dimension('projects').dispatch('click');
  buttonContaining('quota-usage-hosts', 'quotaHostTab', 'codex').dispatch('click');
  await flushed();
  assert.equal(dimension('projects').getAttribute('aria-pressed'), 'true');
  buttonContaining('quota-usage-models', 'quotaModel', 'unknown').dispatch('click');
  await flushed();
  buttonContaining('quota-usage-windows', 'quotaWindow', '5h').dispatch('click');
  await flushed();
  assert.equal(dimension('projects').getAttribute('aria-pressed'), 'true');
  assert.equal(query().get('window'), '5h');
  assert.equal(new URLSearchParams(quotaPaths.at(-2).split('?')[1]).get('model'), 'unknown');
  assert.equal(query().get('model'), 'all');
  assert.match(results.querySelector('.quota-usage-status').children.join(''), /过去 5 小时没有可统计/);
  getEl('quota-usage-refresh').dispatch('click');
  await flushed();
  assert.equal(query().get('refresh'), '1');

  buttonContaining('quota-usage-windows', 'quotaWindow', '7d').dispatch('click');
  await flushed();
  topProject().dispatch('click');
  first().querySelector('.quota-usage-project-sessions').children[0]
    .querySelector('.quota-usage-session-link').dispatch('click');
  assert.deepEqual(clicks, [['tokens-first', true]]);
  assert.equal(quotaUsage.isOpen(), false);
  assert.equal(results.children.length, 0);

  await quotaUsage.open('codex');
  doc.keydown({key: 'Escape', preventDefault() {}, stopImmediatePropagation() {}});
  assert.equal(quotaUsage.isOpen(), false);
  await quotaUsage.open('codex');
  getEl('quota-usage-backdrop').dispatch('click', {target: getEl('quota-usage-dialog')});
  assert.equal(quotaUsage.isOpen(), true);
  getEl('quota-usage-backdrop').dispatch('click');
  assert.equal(quotaUsage.isOpen(), false);
});

test('2. Process logs default collapsed with step count & snippet, preserve manual expand, and obey 精简过程 toggle', () => {
  const elements = new Map();
  const storage = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) elements.set(id, makeEl('div', id));
    return elements.get(id);
  };
  const messagesEl = getEl('messages');
  const task = {session_id: 'sess-proc', provider: 'antigravity', status: 'running'};

  const scope = {
    JSON, Map, Set, Date, Number, Intl,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    selected: 'sess-proc',
    tasks: [task],
    followup: null,
    selectedProvider: () => 'antigravity',
    providerName: () => 'Antigravity',
    assistantLabel(label, _p, proc) { label.textContent = proc ? '过程记录' : 'Antigravity'; },
    boardPath: (p) => p,
    renderMarkdown(el, src) { el.textContent = src; },
    finalOnly: false,
    finalOnlyKey: 'codex-session-board-final-only:',
    localStorage: {
      getItem: (k) => storage.get(k) ?? null,
      setItem: (k, v) => storage.set(k, String(v)),
    },
    serverMessages: [
      {role: 'user', text: '跑回归测试'},
      {role: 'assistant', phase: 'commentary', text: '读取 `scripts/server.py`', reply_source: 'app'},
      {role: 'system', kind: 'compaction', compaction_meta: {before_tokens: 516000, after_tokens: 26000}},
      {role: 'assistant', phase: 'commentary', text: '写入 `m1-ui-verification.md`', reply_source: 'app'},
      {role: 'assistant', phase: 'final_answer', text: '第一轮完成', reply_source: 'app'},
      {role: 'user', text: '继续检查预算开关'},
      {role: 'assistant', phase: 'commentary', text: 'Run budget preferences tests', reply_source: 'cli'},
    ],
    messageNodes: new Map(),
    messages: messagesEl,
    $: getEl,
    empty: (text) => Object.assign(makeEl('div'), {className: 'detail-empty', textContent: text}),
    conversationScroller: {beforeRender() {}, afterRender() {}},
    optimisticBySession: new Map(),
    document: {createElement: makeEl},
    setTimeout, clearTimeout,
  };

  vm.createContext(scope);
  vm.runInContext(legacy('usage.js', 'messages.js', 'outbox.js', 'conversation.js', 'detail-bindings.js'), scope);

  scope.renderConversation();
  assert.equal(messagesEl.children.length, 5);

  const doneProc = messagesEl.children[1];
  const doneDetails = doneProc.querySelector('.process-details');
  assert.equal(doneDetails.open, false);
  assert.equal(doneProc.dataset.live, undefined);
  assert.match(doneProc.querySelector('.process-summary-text').textContent, /已执行 2 步工具调用 · 写入 m1-ui-verification\.md/);
  assert.equal(doneProc.querySelector('.folded-compactions').children[0].textContent, '上下文自动压缩（516K → 26K）');
  assert.equal(doneProc.querySelector('.process-pill-src').textContent, 'App');

  const liveProc = messagesEl.children[4];
  const liveDetails = liveProc.querySelector('.process-details');
  assert.equal(liveDetails.open, false);
  assert.equal(liveProc.dataset.live, '1');
  assert.match(liveProc.querySelector('.process-summary-text').textContent, /正在执行第 1 步 · Run budget preferences tests/);
  assert.equal(liveProc.querySelector('.process-pill-src').textContent, 'CLI');

  doneDetails.open = true;
  liveDetails.open = true;
  scope.serverMessages.push({role: 'assistant', phase: 'commentary', text: 'Verify edge cases', reply_source: 'cli'});
  scope.renderConversation();
  assert.equal(messagesEl.children[1].querySelector('.process-details').open, true);
  assert.equal(messagesEl.children[4].querySelector('.process-details').open, true);
  assert.match(messagesEl.children[4].querySelector('.process-summary-text').textContent, /正在执行第 2 步 · Verify edge cases/);

  getEl('final-only-btn').dispatch('click');
  assert.equal(scope.finalOnly, true);
  assert.equal(getEl('final-only').checked, true);
  assert.equal(getEl('final-only-btn').getAttribute('aria-pressed'), 'true');
  assert.equal(getEl('final-only-btn').classList.contains('active'), true);
  assert.equal(messagesEl.classList.contains('final-only-mode'), true);
  assert.equal(storage.get('codex-session-board-final-only:sess-proc'), 'true');
  assert.match(html, /\.final-only-mode \.message\.process:not\(\[data-live="1"\]\)[^{]*\{display:none\}/);

  task.status = 'completed';
  scope.renderConversation();
  assert.equal(messagesEl.children[4].dataset.live, undefined);
  assert.match(messagesEl.children[4].querySelector('.process-summary-text').textContent, /已执行 2 步工具调用 · Verify edge cases/);
  assert.equal(messagesEl.classList.contains('final-only-mode'), true);

  getEl('final-only-btn').dispatch('click');
  assert.equal(scope.finalOnly, false);
  assert.equal(messagesEl.classList.contains('final-only-mode'), false);
});

test('context badge reports token usage, compression count, and warning thresholds', () => {
  const target = makeEl('div', 'detail-usage');
  const badge = makeEl('span', 'detail-context-usage');
  const scope = {Date, Intl, numberFormat: new Intl.NumberFormat('zh-CN'),
    $: (id) => id === 'detail-context-usage' ? badge : target};
  vm.createContext(scope);
  vm.runInContext(legacy('usage.js'), scope);
  for (const [tokens, context, exact, severity] of [
    [357999, '358K/512K (69%)', '357,999', 'context-usage'],
    [358400, '358K/512K (70%)', '358,400', 'context-usage is-warning'],
    [435199, '435K/512K (84%)', '435,199', 'context-usage is-warning'],
    [435200, '435K/512K (85%)', '435,200', 'context-usage is-danger'],
  ]) {
    scope.renderDetailUsage({context_tokens: tokens, context_limit: 512000, compaction_count: 2});
    assert.equal(badge.hidden, false);
    assert.equal(badge.className, severity);
    assert.equal(badge.textContent, `上下文 ${context} · 压缩 2 次`);
    assert.equal(badge.title, `上下文 ${exact} / 512,000 Token · 已压缩 2 次`);
  }
  for (const [fields, count] of [
    [{}, 0],
    [{compaction_count: 0}, 0],
    [{compaction_count: -1}, 0],
    [{compaction_count: '2'}, 0],
    [{compaction_count: NaN}, 0],
    [{compaction_count: Infinity}, 0],
    [{compaction_count: 2.9}, 2],
  ]) {
    scope.renderDetailUsage({context_tokens: 358400, context_limit: 512000, ...fields});
    assert.equal(badge.className, 'context-usage is-warning');
    assert.equal(badge.textContent, count > 0 ? `上下文 358K/512K (70%) · 压缩 ${count} 次` : '上下文 358K/512K (70%)');
    assert.equal(badge.title, `上下文 358,400 / 512,000 Token · 已压缩 ${count} 次`);
  }
  scope.renderDetailUsage({
    status: 'completed', last_turn_duration_ms: 12000, last_turn_tokens: 42000,
    team: {enabled: true, status: 'idle'},
  });
  assert.equal(target.hidden, true);
  assert.equal(target.textContent, '');
  scope.renderDetailUsage({status: 'completed', last_turn_duration_ms: 12000, last_turn_tokens: 42000});
  assert.equal(target.hidden, false);
  assert.equal(target.textContent, '耗时 12秒 · 42K tok');
  scope.renderDetailUsage({});
  assert.equal(badge.hidden, true);
});

test('3. Detail ⋯ overflow menu exposes terminal command, open-app, session ID copy, archive toggle, and clean titles', async () => {
  const elements = new Map();
  const docListeners = new Map();
  const copied = [];
  const archivedCalls = [];
  const getEl = (id) => {
    if (!elements.has(id)) {
      const el = makeEl('div', id);
      if (['detail-more-menu', 'lightbox', 'file-preview-modal', 'new-task-modal', 'settings-panel'].includes(id)) {
        el.hidden = true;
      }
      elements.set(id, el);
    }
    return elements.get(id);
  };
  const wrap = getEl('detail-more-wrap');
  wrap.append(getEl('detail-more-btn'), getEl('detail-more-menu'));
  getEl('detail-more-menu').append(
    getEl('copy-screen'), getEl('open-app'), getEl('copy-session-id'), getEl('detail-archive-btn'),
  );

  const task = {
    session_id: '11111111-1111-4111-8111-111111111111',
    native_session_id: 'native-abc-1234',
    provider: 'claude',
    project_name: 'SessionBoard',
    title: 'SessionBoard-V2 极简重构验收',
    status: 'completed',
    board_archived: false,
    desktop_local_id: 'local_xyz99',
    resume_command: 'cd /work/sb && claude --resume native-abc-1234',
  };

  const scope = {
    Date, Math, Number, String, Array, Map, Set, Object, Promise, Error, Intl, RegExp,
    Option: function(t, v) { this.text = t; this.value = v; },
    selected: task.session_id,
    draft: null,
    tasks: [task],
    followup: null,
    busy: false,
    interruptBusy: false,
    interruptNotice: '',
    quote: null,
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    modelCatalog: [],
    pendingPhotos: [],
    questionGroups: [],
    confirmationBySession: new Map(),
    optimisticBySession: new Map(),
    location: {hostname: '127.0.0.1'},
    boardBase: '',
    $: getEl,
    document: {
      createElement: makeEl,
      createTextNode: (text) => ({tagName: '#TEXT', textContent: String(text), parentNode: null}),
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    hostIcon: () => makeEl('span'),
    usageText: () => '1.2M tok · 45秒',
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    copyText: async (text) => { copied.push(text); return true; },
    setArchived: async (id, archived) => { archivedCalls.push([id, archived]); task.board_archived = archived; scope.showTask(); },
    setTimeout: (fn) => { fn(); return 1; },
    clearTimeout() {},
  };

  vm.createContext(scope);
  vm.runInContext(legacy(
    'settings.js',
    'hosts.js',
    'task-row.js',
    'task-view.js',
    'composer.js',
    'approval.js',
    'detail-bindings.js',
    'overlays.js',
    'overlay-bindings.js',
  ), scope);

  assert.equal(scope.cleanTaskTitle(task), 'V2 极简重构验收');
  assert.equal(scope.cleanTaskTitle({project_name: 'eat', title: 'eat-eat问题优化'}), 'eat问题优化');
  assert.equal(scope.cleanTaskTitle({project_name: '吃饭有谱', title: 'M1 验收'}), 'M1 验收');

  scope.showTask();
  assert.equal(getEl('detail-title').textContent, 'SessionBoard · V2 极简重构验收');
  assert.equal(getEl('copy-screen').hidden, false);
  assert.match(getEl('copy-screen').dataset.cmd, /claude --resume native-abc-1234/);
  assert.equal(getEl('open-app').hidden, false);
  assert.equal(getEl('open-app').textContent, '在 Claude 中打开 ↗');
  assert.equal(getEl('detail-archive-btn').textContent, '归档此会话');

  assert.equal(getEl('detail-more-menu').hidden, true);
  getEl('detail-more-btn').dispatch('click');
  assert.equal(getEl('detail-more-menu').hidden, false);
  assert.equal(getEl('detail-more-btn').getAttribute('aria-expanded'), 'true');

  getEl('copy-session-id').dispatch('click');
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(copied, [task.session_id]);

  if (getEl('detail-more-menu').hidden) getEl('detail-more-btn').dispatch('click');
  getEl('detail-archive-btn').dispatch('click');
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(archivedCalls, [[task.session_id, true]]);
  assert.equal(getEl('detail-archive-btn').textContent, '取消归档');
  assert.equal(getEl('detail-more-menu').hidden, true);

  getEl('detail-more-btn').dispatch('click');
  assert.equal(getEl('detail-more-menu').hidden, false);
  const outsideTarget = makeEl('div');
  for (const fn of docListeners.get('pointerdown') || []) fn({target: outsideTarget});
  assert.equal(getEl('detail-more-menu').hidden, true);

  const upgraded = {
    session_id: '22222222-2222-4222-8222-222222222222',
    native_session_id: '33333333-3333-4333-8333-333333333333',
    provider: 'antigravity',
    team: {enabled: true},
  };
  scope.tasks.push(upgraded);
  scope.selected = upgraded.session_id;
  getEl('copy-session-id').dispatch('click');
  await Promise.resolve();
  assert.deepEqual(copied, [task.session_id, upgraded.session_id]);
});

test('4. Mobile left-swipe on .task reveals swipe action tray while ignoring vertical scroll', async () => {
  const markedRead = [];
  const archiveRequests = [];
  const navigated = [];

  const tasks = [
    {session_id: 's1', provider: 'claude', project_name: '记账', title: '家庭预算', status: 'completed', unread: true, last_activity_at: 1700000200},
    {session_id: 's2', provider: 'codex', project_name: '热点', title: '索引巡检', status: 'completed', unread: false, last_activity_at: 1700000100},
  ];
  const scope = {
    Date, Math, Number, String, Array, Map, Set, Object, Intl, JSON,
    tasks,
    selected: null,
    boardPath: (p) => p,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    localStorage: {getItem: () => null, setItem() {}},
    document: {
      createElement: makeEl,
      createTextNode: (text) => ({tagName: '#TEXT', textContent: String(text), parentNode: null}),
      querySelectorAll: () => [],
    },
    $: () => makeEl('div'),
    list: makeEl('nav'),
    hostIcon: () => makeEl('span'),
    usageText: () => '',
    matchMedia: () => ({matches: true}),
    requestAnimationFrame: (fn) => { fn(); return 1; },
    cancelAnimationFrame() {},
    navigateToTask: (id) => navigated.push(id),
    markRead: (id) => markedRead.push(id),
    fetch: async (url, opts) => {
      archiveRequests.push([url, JSON.parse(opts.body)]);
      return {ok: true, status: 200, text: async () => '{"ok":true}'};
    },
    setTimeout() { return 1; },
    clearTimeout() {},
  };
  vm.createContext(scope);
  vm.runInContext(legacy('task-row.js', 'task-list.js'), scope);

  const wrap1 = scope.listRow(tasks[0]);
  const row1 = wrap1.querySelector('a.task');
  const tray1 = wrap1.querySelector('.task-swipe-tray');
  assert.equal(wrap1.dataset.trayCount, '3');
  assert.equal(tray1.querySelector('.swipe-read').textContent, '已读');
  assert.equal(tray1.querySelector('.swipe-rename').textContent, '改名');
  assert.equal(tray1.querySelector('.swipe-archive').textContent, '归档');

  row1.dispatch('touchstart', {touches: [{clientX: 240, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 230, clientY: 230}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 225, clientY: 220}]});
  assert.equal(wrap1.classList.contains('swiped'), false);

  row1.dispatch('touchstart', {touches: [{clientX: 260, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 215, clientY: 240}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 215, clientY: 240}]});
  assert.equal(wrap1.classList.contains('swiped'), false);

  row1.dispatch('touchstart', {touches: [{clientX: 280, clientY: 300}]});
  row1.dispatch('touchmove', {touches: [{clientX: 215, clientY: 306}]});
  row1.dispatch('touchend', {changedTouches: [{clientX: 215, clientY: 306}]});
  assert.equal(wrap1.classList.contains('swiped'), true);
  assert.equal(tray1.getAttribute('aria-hidden'), 'false');

  row1.dispatch('click');
  assert.equal(navigated.length, 0);

  const wrap2 = scope.listRow(tasks[1]);
  const row2 = wrap2.querySelector('a.task');
  assert.equal(wrap2.dataset.trayCount, '2');
  assert.equal(wrap2.querySelector('.swipe-rename').textContent, '改名');
  row2.dispatch('touchstart', {touches: [{clientX: 280, clientY: 360}]});
  row2.dispatch('touchmove', {touches: [{clientX: 210, clientY: 365}]});
  row2.dispatch('touchend', {changedTouches: [{clientX: 210, clientY: 365}]});
  assert.equal(wrap2.classList.contains('swiped'), true);
  assert.equal(wrap1.classList.contains('swiped'), false);

  tray1.querySelector('.swipe-read').dispatch('click');
  assert.deepEqual(markedRead, ['s1']);
  wrap2.querySelector('.swipe-archive').dispatch('click');
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(archiveRequests, [['/api/sessions/s2/archive', {archived: true}]]);
  assert.equal(tasks[1].board_archived, true);
  assert.equal(wrap2.classList.contains('swiped'), false);

  tray1.querySelector('.swipe-rename').dispatch('click');
  assert.equal(wrap1.classList.contains('swiped'), false);
  assert.equal(scope.list.querySelector('.row-title-input')?.dataset?.sessionId, 's1');

  assert.match(html, /\.row-actions,\.mark-read,\.row-archive\{display:none!important\}/);
  assert.match(html, /\.row-rename\{display:none!important\}/);
  assert.match(html, /\.task-swipe\.swiped\[data-tray-count="3"\] \.task\{transform:translateX\(-204px\)\}/);
});

test('5. Mobile typing (keyboard-open) UX: compact 38px prompt, slim header/pill CSS, first-tap send, blank-tap/drag blur, and scroll-follow', () => {
  const input = {value: '', clientWidth: 280, scrollTop: 0, scrollHeight: 38, clientHeight: 38, style: {height: ''}};
  const css = {minHeight: '', maxHeight: '112px', font: '16px sans-serif', lineHeight: '23px', borderTopWidth: '0', borderBottomWidth: '0'};
  const resizeEnv = {$: () => input, getComputedStyle: () => css, JSON};
  vm.createContext(resizeEnv);
  vm.runInContext(legacy('prompt-size.js'), resizeEnv);
  resizeEnv.resizePrompt();
  assert.equal(input.style.height, '38px');

  input.value = '第一行\n第二行\n第三行';
  input.scrollHeight = 84;
  resizeEnv.resizePrompt();
  assert.equal(input.style.height, '84px');

  input.value = 'a\nb\nc\nd\ne\nf';
  input.scrollHeight = 160;
  resizeEnv.resizePrompt();
  assert.equal(input.style.height, '112px');

  assert.match(html, /\.compose-box textarea:placeholder-shown\{white-space:nowrap;overflow:hidden;text-overflow:ellipsis\}/);
  assert.match(html, /#model-chips \.chip\{[^}]*align-items:center/);
  assert.match(html, /\.chip \.chip-main\{[^}]*white-space:nowrap\}/);
  assert.match(html, /\.chip \.chip-sub\{[^}]*white-space:nowrap;flex:none\}/);
  assert.match(html, /\.effort-track \.chip\{[^}]*flex:1 0 auto;white-space:nowrap/);
  assert.match(html, /\.shell\{[^}]*grid-template-columns:384px minmax\(0,1fr\)/);
  assert.match(html, /\.keyboard-open \.detail-head\{height:38px;min-height:38px;padding:4px 10px/);
  assert.match(html, /\.keyboard-open \.detail-meta,\.keyboard-open \.detail-actions\{display:none!important\}/);
  assert.match(html, /\.keyboard-open \.composer-area\{[^}]*padding:4px 8px 4px/);
  assert.match(html, /\.keyboard-open \.compose-bar,\.keyboard-open \.compose-bar-left\{display:contents\}/);
  assert.match(html, /\.keyboard-open \.settings-toggle\{display:none!important\}/);

  let focused = false;
  let keepBottomCalls = 0;
  let closeSettingsCalls = 0;
  const values = new Map();
  const root = {
    clientHeight: 800,
    style: {
      getPropertyValue: (k) => values.get(k) || '',
      setProperty: (k, v) => values.set(k, v),
      removeProperty: (k) => values.delete(k),
    },
  };
  const shell = makeEl('main', 'shell');
  const viewport = {height: 800, scale: 1, offsetTop: 0};
  const vpScope = {
    Number, Math, innerHeight: 800,
    document: {documentElement: root, activeElement: {matches: () => focused}},
    window: {visualViewport: viewport},
    $: () => shell,
    matchMedia: () => ({matches: true}),
    resizePrompt() {},
    closeSettings() { closeSettingsCalls++; },
    conversationScroller: {keepBottomIfNear() { keepBottomCalls++; }},
  };
  vm.createContext(vpScope);
  vm.runInContext(legacy('viewport-state.js', 'viewport.js'), vpScope);

  vpScope.syncMobileViewport();
  assert.equal(keepBottomCalls, 0);
  assert.equal(closeSettingsCalls, 0);

  focused = true;
  viewport.height = 390;
  vpScope.syncMobileViewport();
  assert.equal(shell.classList.contains('keyboard-open'), true);
  assert.equal(keepBottomCalls, 1);
  assert.equal(closeSettingsCalls, 1);

  viewport.height = 388;
  vpScope.syncMobileViewport();
  assert.equal(keepBottomCalls, 1);

  focused = false;
  viewport.height = 800;
  vpScope.syncMobileViewport();
  assert.equal(shell.classList.contains('keyboard-open'), false);
  focused = true;
  viewport.height = 390;
  vpScope.syncMobileViewport();
  assert.equal(keepBottomCalls, 2);

  let blurs = 0;
  let selectedText = '';
  let inputFocused = true;
  const conv = makeEl('div', 'conversation');
  const blankArea = makeEl('div');
  const linkEl = makeEl('a');
  const btnEl = makeEl('button');
  const summaryEl = makeEl('summary');
  const codeRef = makeEl('code');
  codeRef.className = 'file-code-ref';
  const nextStep = makeEl('div');
  nextStep.className = 'next-step';
  const nextStepChild = makeEl('span');
  nextStep.append(nextStepChild);
  conv.append(blankArea, linkEl, btnEl, summaryEl, codeRef, nextStep);

  const sendBtn = makeEl('button', 'send');
  const promptEl = makeEl('textarea', 'prompt');
  const elems = new Map([['send', sendBtn], ['prompt', promptEl]]);
  const dismissScope = {
    Number, Math,
    conversation: conv,
    textEntryFocused: () => inputFocused,
    window: {getSelection: () => ({toString: () => selectedText})},
    document: {
      activeElement: {blur() { blurs++; inputFocused = false; }},
      addEventListener() {},
      querySelectorAll: () => [],
    },
    addEventListener() {},
    schedulePromptResize() {},
    closeSettings() { closeSettingsCalls++; },
    $: (id) => elems.get(id) || makeEl('div', id),
  };
  vm.createContext(dismissScope);
  vm.runInContext(legacy('viewport-bindings.js', 'composer-bindings.js'), dismissScope);

  const beforeFocusClose = closeSettingsCalls;
  promptEl.dispatch('focus');
  assert.equal(closeSettingsCalls, beforeFocusClose + 1);

  for (const interactive of [linkEl, btnEl, summaryEl, codeRef, nextStepChild]) {
    inputFocused = true;
    conv.dispatch('click', {target: interactive});
    assert.equal(blurs, 0);
  }

  selectedText = '选中的文字';
  conv.dispatch('click', {target: blankArea});
  assert.equal(blurs, 0);
  selectedText = '';

  conv.dispatch('click', {target: blankArea});
  assert.equal(blurs, 1);

  inputFocused = true;
  conv.dispatch('touchstart', {touches: [{clientY: 300}]});
  conv.dispatch('touchmove', {touches: [{clientY: 285}]});
  assert.equal(blurs, 1);
  conv.dispatch('touchmove', {touches: [{clientY: 270}]});
  assert.equal(blurs, 2);
  conv.dispatch('touchend', {});

  sendBtn.disabled = false;
  assert.equal(sendBtn.dispatch('mousedown').defaultPrevented, true);
  sendBtn.disabled = true;
  assert.equal(sendBtn.dispatch('mousedown').defaultPrevented, false);
});

test('10. Quota bar hides uninstalled hosts, aligns desktop host filters, and iconifies detail header without mobile clipping', async () => {
  // Structural & CSS guarantees for items 1-7
  assert.match(html, /<div class="brand-row">[\s\S]*?id="task-search-toggle"[\s\S]*?id="open-settings"[\s\S]*?<svg[\s\S]*?id="new-task"/);
  assert.doesNotMatch(html, /<div class="console-nav" id="console-nav"[^>]*>[\s\S]*?id="open-settings"/);
  assert.match(html, /\.console-nav:not\(:has\(button:not\(\[hidden\]\)\)\)\{display:none\}/);
  assert.match(html, /<div class="view-bar"><div class="list-mode"[\s\S]*?<\/div><div class="host-filters-slot" id="host-filters-slot" hidden><\/div><\/div><div class="quick-utils" id="list-quick-utils"><\/div>/);
  assert.match(html, /\.mark\.brand-icon,\.brand-row h1\{display:none\}/);
  assert.match(html, /\.sidebar-footer\{[^}]*backdrop-filter:none;-webkit-backdrop-filter:none/);
  assert.match(html, /\.detail-head\{[^}]*backdrop-filter:none;-webkit-backdrop-filter:none/);
  assert.match(html, /\.detail-actions\{[^}]*overflow:visible/);
  assert.match(html, /id="pin-task"[\s\S]*?id="auto-deploy-toggle"[\s\S]*?id="detail-more-wrap"/);
  assert.match(html, /id="auto-deploy-toggle"[^>]+aria-pressed="true"[^>]+hidden/);
  assert.match(html, /:not\(\.pin-toggle\):not\(\.auto-deploy-toggle\)/);
  assert.match(html, /html:not\(\[data-theme="peach-cat"\]\) \.auto-deploy-toggle\{[^}]*#34D399/);
  for (const id of ['share-session-btn', 'team-mode-btn', 'final-only-btn', 'chat-search-toggle', 'pin-task']) {
    assert.match(html, new RegExp(`class="pill-toggle icon-action[^"]*" id="${id}"[\\s\\S]*?<svg[\\s\\S]*?<span class="sr-only"`));
  }

  const elements = new Map();
  const getEl = id => {
    if (!elements.has(id)) elements.set(id, makeEl('div', id));
    return elements.get(id);
  };

  const payloads = {
    '/api/usage-limits': {installed: true, windows: [{windowDurationMins: 10080, remainingPercent: 85}]},
    '/api/claude-usage-limits': {installed: false, cliMissing: true, windows: [], sampledAt: null},
    '/api/antigravity-usage-limits': {installed: true, cliMissing: true, windows: [], sampledAt: null},
  };
  const scope = {
    Date, Math, Number, Object, Array, Map, Set, JSON,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    setTimeout() { return 1; },
    clearTimeout() {},
    window: {innerWidth: 390, innerHeight: 844, addEventListener() {}},
    tasks: [{session_id: 's1', provider: 'antigravity', status: 'completed'}],
    $: getEl,
    document: {
      createElement: makeEl,
      querySelectorAll: () => [],
    },
    fetch: async (url) => ({ok: true, text: async () => JSON.stringify(payloads[url] || {})}),
  };
  vm.createContext(scope);
  vm.runInContext(legacy('api.js', 'usage.js', 'composer-bindings.js'), scope);

  await Promise.all([
    scope.loadUsageLimits(),
    scope.loadClaudeUsage(false),
    scope.loadAntigravityUsage(false),
  ]);

  assert.equal(getEl('quota-pill-codex').hidden, false);
  assert.equal(getEl('quota-pill-claude').hidden, true, 'uninstalled claude pill must hide');
  assert.equal(getEl('quota-pill-antigravity').hidden, false);

  // Switching to a machine where Claude IS installed restores it immediately
  scope.setInstalledHosts({codex: true, claude: true, antigravity: false});
  scope.tasks = [{session_id: 's2', provider: 'claude', status: 'completed'}];
  scope.syncQuotaVisibility();
  assert.equal(getEl('quota-pill-claude').hidden, false);
  assert.equal(getEl('quota-pill-antigravity').hidden, true);
  // Mobile CSS hides redundant connected pill when online while preserving loading/error states
  assert.match(html, /\.brand-title-wrap:has\(\.connection:not\(\.loading\):not\(\.error\)\)\{display:none\}/);
  assert.match(html, /\.connection\.error\{display:inline-flex/);
  // Loading spinner animations must reference the defined @keyframes status-spin (never nonexistent img-spin)
  assert.match(html, /@keyframes status-spin\{/);
  assert.match(html, /\.sync-state\.loading::before\{[^}]*animation:status-spin\b/);
  assert.match(html, /\.queued-thumb\.is-img-loading::after\{[^}]*animation:status-spin\b/);
  assert.doesNotMatch(html, /animation:img-spin\b/);

  // Item 6: mobile list-view tabBadge format includes online status indicator
  const tabBadgeMod = await import('../web/src/tab-badge.js');
  assert.equal(tabBadgeMod.formatTabTitle(0, 'Tower', '', {compact: true, connectionStatus: 'online'}), '🟢 Tower');
  assert.equal(tabBadgeMod.formatTabTitle(0, 'Tower', '', {compact: true, connectionStatus: 'error'}), '🔴 Tower · 离线');
  assert.equal(tabBadgeMod.formatTabTitle(0, 'Tower', 'SessionBoard · tower', {compact: true, connectionStatus: 'online'}), 'SessionBoard · tower');
});

test('11. Aiden Gemini Neon 24h quota pill splits cleanly from Codex, stays hidden when unconfigured, and opens 24h gemini-4-neon usage dashboard', async () => {
  assert.match(html, /<button[^>]*id="quota-pill-aiden_neon"[^>]*data-quota-host="aiden_neon"[^>]*hidden/);
  assert.match(html, /<div[^>]*id="aiden_neon-quota"[^>]*hidden/);

  const elements = new Map();
  const getEl = id => {
    if (!elements.has(id)) {
      const el = makeEl('div', id);
      if (id === 'quota-usage-backdrop' || id === 'quota-pill-aiden_neon' || id === 'aiden_neon-quota') el.hidden = true;
      elements.set(id, el);
    }
    return elements.get(id);
  };
  const doc = {
    getElementById: getEl,
    createTextNode: value => String(value),
    createElement(tag) {
      const element = makeEl(tag);
      Object.defineProperty(element, 'lastElementChild', {get: () => element.children.at(-1)});
      element.focus = () => { doc.activeElement = element; };
      return element;
    },
    querySelectorAll: () => [],
    addEventListener(type, fn) { this[type] = fn; },
    removeEventListener(type) { delete this[type]; },
  };
  getEl('quota-usage-close').focus = () => { doc.activeElement = getEl('quota-usage-close'); };

  const quotaPaths = [];
  let aidenResponse = {status: 200, ok: true, body: {installed: false, windows: []}};
  const {createQuotaUsage} = await import('../web/src/quota-usage/index.js');
  const quotaUsage = createQuotaUsage({document: doc, net: {
    async request(url) {
      quotaPaths.push(url);
      const query = new URLSearchParams(url.split('?')[1]);
      const isEmpty24h = query.get('window') === '5h';
      const rows = isEmpty24h ? [] : [{
        uncachedInputTokens: 100, cacheReadTokens: 200, cacheWriteTokens: 0, outputTokens: 50,
        sessionId: 'neon-s1', title: 'Neon 会话', projectId: '/Users/test/p', projectName: 'p',
        projectPath: '/Users/test/p', models: ['gemini-4-neon'], weighted: 370, weightedShare: 1,
        tokens: 350, tokenShare: 1, navigable: true, mergedCount: 1, lastActiveAt: 1,
      }];
      return {ok: true, json: async () => ({
        ok: true, sessions: rows, projectHome: '/Users/test',
        projects: rows.map(r => ({...r, id: r.projectId, name: r.projectName, path: r.projectPath, sessionCount: 1})),
        totals: {uncachedInputTokens: rows.length ? 100 : 0, cacheReadTokens: rows.length ? 200 : 0, cacheWriteTokens: 0, outputTokens: rows.length ? 50 : 0, weighted: rows.length ? 370 : 0, tokens: rows.length ? 350 : 0, sessionCount: rows.length},
        models: rows.length ? [{id: 'gemini-4-neon', label: 'gemini-4-neon', ...rows[0]}] : [],
      })};
    },
  }});

  const fetchUrls = [];
  const scope = {
    Date, Math, Number, Object, Array, Map, Set, JSON,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    setTimeout() { return 1; },
    clearTimeout() {},
    $: getEl,
    document: doc,
    navigateToTask() {},
    fetch: async url => {
      fetchUrls.push(url);
      if (url.startsWith('/api/aiden-usage-limits')) {
        const body = url.endsWith('?refresh=1') && aidenResponse.body.windows?.length
          ? {...aidenResponse.body, windows: [{...aidenResponse.body.windows[0], remainingPercent: 12.4}]}
          : aidenResponse.body;
        return {status: aidenResponse.status, ok: aidenResponse.ok, text: async () => JSON.stringify(body)};
      }
      return {status: 200, ok: true, text: async () => JSON.stringify({installed: true, windows: []})};
    },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('api.js', 'usage.js', 'composer-bindings.js'), scope);
  scope.Tatai.quotaUsage = quotaUsage;

  // 1. Unconfigured Aiden stays hidden
  await scope.loadAidenUsage(false);
  assert.equal(getEl('quota-pill-aiden_neon').hidden, true);

  // 2. Old remote backend returning 404 also stays quietly hidden
  aidenResponse = {status: 404, ok: false, body: {error: 'not found'}};
  await scope.loadAidenUsage(false);
  assert.equal(getEl('quota-pill-aiden_neon').hidden, true);

  // 3. Configured Aiden with 24h gemini-4-neon quota renders pill with 24h label & opens 24h neon view
  const resetsAt = Date.now() / 1000 + 22 * 3600;
  aidenResponse = {
    status: 200, ok: true,
    body: {
      installed: true, configured: true, gatewayOffline: false, updatedAt: Date.now() / 1000,
      windows: [{windowDurationMins: 1440, windowLabel: '24 小时', shortWindowLabel: '24h', remainingPercent: 95.86, resetsAt, windowStartAt: resetsAt - 86400}],
    },
  };
  await scope.loadAidenUsage(false);
  assert.equal(getEl('quota-pill-aiden_neon').hidden, false);
  assert.equal(getEl('quota-pill-aiden_neon-win').textContent, '24h');
  assert.equal(getEl('quota-pill-aiden_neon-val').textContent, '96%');
  assert.match(getEl('quota-pill-aiden_neon').title, /95\.86%/);
  assert.match(getEl('quota-pill-aiden_neon').title, /无周额度限制/);

  const flushed = () => new Promise(resolve => setImmediate(resolve));
  const buttonContaining = (id, key, value) => getEl(id).children.find(node => node.dataset[key] === value);
  getEl('quota-pill-aiden_neon').dispatch('click');
  await flushed();
  assert.equal(getEl('quota-usage-backdrop').hidden, false);
  assert.equal(getEl('aiden_neon-quota').hidden, false);
  assert.equal(getEl('codex-quota').hidden, true);
  const neonTab = buttonContaining('quota-usage-hosts', 'quotaHostTab', 'aiden_neon');
  assert.equal(neonTab.hidden, false);
  assert.equal(neonTab.getAttribute('aria-pressed'), 'true');
  assert.equal(neonTab.lastElementChild.textContent, '96%');
  assert.equal(buttonContaining('quota-usage-windows', 'quotaWindow', '24h').getAttribute('aria-pressed'), 'true');
  const lastQuery = () => new URLSearchParams(quotaPaths.at(-1).split('?')[1]);
  assert.equal(lastQuery().get('host'), 'codex');
  assert.equal(lastQuery().get('window'), '24h');
  assert.equal(lastQuery().get('model'), 'gemini-4-neon');

  // Empty 5h window in Neon tab keeps model=gemini-4-neon instead of falling back to all
  buttonContaining('quota-usage-windows', 'quotaWindow', '5h').dispatch('click');
  await flushed();
  assert.equal(lastQuery().get('window'), '5h');
  assert.equal(lastQuery().get('model'), 'gemini-4-neon');
  assert.match(getEl('quota-usage-results').querySelector('.quota-usage-status').children.join(''), /过去 5 小时没有可统计/);

  // Detail row shows precise percent and click-to-refresh updates low-quota styling (<=15%)
  const neonWindows = getEl('aiden_neon-quota-windows');
  assert.equal(neonWindows.children[0].children[1].textContent, '95.86%');
  assert.equal(neonWindows.children[0].className, 'quota-window');
  neonWindows.children.at(-1).dispatch('click');
  await flushed();
  assert.equal(fetchUrls.at(-1), '/api/aiden-usage-limits?refresh=1');
  assert.equal(neonWindows.children[0].children[1].textContent, '12.4%');
  assert.equal(neonWindows.children[0].className, 'quota-window alert');
  assert.equal(getEl('quota-pill-aiden_neon').className, 'quota-pill low');
  assert.equal(getEl('quota-pill-aiden_neon-val').textContent, '12%');
  assert.equal(neonTab.lastElementChild.textContent, '12%');

  // 4. Offline gateway shows prominent alert styling + offline hint + sync button while keeping pill visible
  aidenResponse = {status: 200, ok: true, body: {installed: true, configured: true, gatewayOffline: true, windows: []}};
  await scope.loadAidenUsage(false);
  assert.equal(getEl('quota-pill-aiden_neon').hidden, false);
  assert.match(getEl('quota-pill-aiden_neon').className, /\blow\b/);
  assert.match(getEl('quota-pill-aiden_neon').className, /\bis-offline\b/);
  assert.equal(getEl('quota-pill-aiden_neon-val').textContent, '离线');
  assert.match(getEl('quota-pill-aiden_neon').title, /离线/);
  assert.match(neonWindows.children[0].textContent, /本地网关未启动/);
  assert.equal(neonWindows.children[1].textContent, '点此同步');

  // 5. Non-offline empty windows stays neutral unavailable ('--')
  aidenResponse = {status: 200, ok: true, body: {installed: true, configured: true, gatewayOffline: false, windows: []}};
  await scope.loadAidenUsage(false);
  assert.equal(getEl('quota-pill-aiden_neon').className, 'quota-pill unavailable');
  assert.equal(getEl('quota-pill-aiden_neon-val').textContent, '--');
});

test('Claude high-context & cold-cache watermark, sidebar indicator, and one-click carry-over draft', () => {
  const nowMs = Date.UTC(2026, 11, 15, 12, 0, 0);
  const nowSec = nowMs / 1000;
  const target = makeEl('div', 'detail-usage');
  const badge = makeEl('span', 'detail-context-usage');
  const carryBtn = makeEl('button', 'carry-over-btn');
  carryBtn.hidden = true;
  const promptEl = makeEl('textarea', 'prompt');
  promptEl.value = '帮我 commit 并 push';

  const savedPrompts = [];
  const addedRefs = [];
  const startedDrafts = [];
  const toasts = [];
  const clearedRefKeys = [];

  const heavyColdTask = {
    session_id: '6184e7b0-7007-4300-8000-000000000001',
    provider: 'claude',
    model: 'claude-opus-5-5',
    status: 'completed',
    title: '吃饭有谱亲友点菜 UI 审查',
    project_name: 'jofun_eat',
    cwd: '/Users/test/jofun_eat',
    context_tokens: 558000,
    context_limit: 1000000,
    compaction_count: 0,
    last_turn_tokens: 900000,
    last_activity_at: nowSec - 7200,
  };
  const teamHeavyTask = {
    ...heavyColdTask,
    session_id: 'e6dbe5a6-cc50-4bf7-8ccd-58cf5cf91624',
    team: {enabled: true, status: 'idle', roles: []},
  };
  const normalTask = {
    ...heavyColdTask,
    session_id: '11111111-1111-4111-8111-111111111111',
    context_tokens: 60000,
    last_activity_at: nowSec - 120,
  };

  const els = {
    'detail-usage': target,
    'detail-context-usage': badge,
    'carry-over-btn': carryBtn,
    'prompt': promptEl,
  };
  const scope = {
    Date,
    Intl,
    Math,
    Set,
    Array,
    String,
    Number,
    Object,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    $: (id) => els[id] || null,
    selected: heavyColdTask.session_id,
    tasks: [heavyColdTask, teamHeavyTask, normalTask],
    draft: null,
    pendingPhotos: [],
    DRAFT_HOSTS: ['codex', 'claude', 'antigravity', 'team', 'trae'],
    isShareGuest: () => false,
    claudeModelName: (m) => (m === 'claude-opus-5-5' ? 'Opus 5.5' : ''),
    promptDrafts: {save: (k, v) => savedPrompts.push([k, v])},
    getActiveSessionRefs: () => [],
    clearSessionRefsForKey: (k) => clearedRefKeys.push(k),
    addSessionRef: (item) => { addedRefs.push(item); return true; },
    startDraft: (preset) => {
      startedDrafts.push(preset);
      scope.selected = null;
      scope.draft = {root: preset.root, scope: '', host: preset.host};
      promptEl.value = '';
    },
    saveOpenDraftPrompt: (d, text) => savedPrompts.push(['new:' + d.root, text]),
    syncActiveDraftState: () => {},
    schedulePromptResize: () => {},
    Tatai: {toast: {show: (msg) => toasts.push(msg)}},
  };
  vm.createContext(scope);
  vm.runInContext(legacy('usage.js'), scope);
  vm.runInContext(legacy('task-row.js'), scope);
  vm.runInContext(legacy('composer.js'), scope);

  // 1. Detail context badge shows danger + cold cache warning even at 55% of 1M window
  scope.renderDetailUsage(heavyColdTask, nowMs);
  assert.equal(badge.hidden, false);
  assert.equal(badge.className, 'context-usage is-danger');
  assert.equal(badge.textContent, '上下文 558K/1000K (55%) · 缓存已冷');
  assert.match(badge.title, /已压缩 0 次/);
  assert.match(badge.title, /全量缓存重写/);

  // 2. Warm Claude at 190K shows warning; idle 60m at 130K shows warning + cold cache
  scope.renderDetailUsage({...heavyColdTask, context_tokens: 190000, last_activity_at: nowSec - 60}, nowMs);
  assert.equal(badge.className, 'context-usage is-warning');
  assert.doesNotMatch(badge.textContent, /缓存已冷/);

  scope.renderDetailUsage({...heavyColdTask, context_tokens: 130000, last_activity_at: nowSec - 3600}, nowMs);
  assert.equal(badge.className, 'context-usage is-warning');
  assert.match(badge.textContent, /缓存已冷/);

  // 3. Sidebar compactRowUsage shows high context watermark instead of last_turn_tokens
  assert.equal(scope.compactRowUsage(heavyColdTask), 'Opus 5.5 · 上下文 558K · 已冷');
  assert.equal(scope.compactRowUsage(normalTask), 'Opus 5.5 · 900K tok');

  // 4. Composer toolbar carry-over button shows on heavy single session, hides on team & normal sessions
  scope.syncCarryOverButton(heavyColdTask);
  assert.equal(carryBtn.hidden, false);
  assert.equal(carryBtn.classList.contains('is-danger'), true);
  assert.equal(carryBtn.textContent, '缓存已冷 · 新会话接力');

  scope.syncCarryOverButton(teamHeavyTask);
  assert.equal(carryBtn.hidden, true);
  scope.syncCarryOverButton(normalTask);
  assert.equal(carryBtn.hidden, true);

  // 5. Clicking carryOverToFreshSession opens fresh same-project draft, migrates prompt, attaches @session ref
  scope.selected = heavyColdTask.session_id;
  scope.draft = null;
  promptEl.value = '帮我 commit 并 push';
  assert.equal(scope.carryOverToFreshSession(), true);
  assert.equal(startedDrafts.length, 1);
  assert.deepEqual({...startedDrafts[0]}, {root: '/Users/test/jofun_eat', name: 'jofun_eat', host: 'claude', target: null});
  assert.equal(promptEl.value, '帮我 commit 并 push');
  assert.equal(addedRefs.length, 1);
  assert.equal(addedRefs[0].session_id, heavyColdTask.session_id);
  assert.ok(savedPrompts.some(([k, v]) => k === heavyColdTask.session_id && v === ''));
  assert.ok(toasts.some((msg) => msg.includes('新开轻量会话')));
});

test('12. Health panel Aiden gateway & concurrency overview, team flow degradation pill, assistant head tags, and preflight fallback diagnostic exclusion', async () => {
  const flattenText = node => {
    if (!node) return '';
    if (typeof node === 'string') return node;
    return [node.textContent || '', ...(node.children || []).map(flattenText)].filter(Boolean).join(' ');
  };
  const findAll = (node, pred, out = []) => {
    if (!node || typeof node !== 'object') return out;
    if (pred(node)) out.push(node);
    for (const ch of node.children || []) findAll(ch, pred, out);
    return out;
  };

  // A. Health panel: Aiden gateway card (unconfigured -> online -> offline) & concurrency lanes overview
  const {createHealth} = await import('../web/src/health/index.js');
  const root = makeEl('div', 'console-modal-root');
  const doc = {
    body: root,
    documentElement: root,
    getElementById: id => (id === 'console-modal-root' ? root : null),
    createElement: tag => makeEl(tag),
    createTextNode: text => String(text),
    addEventListener() {},
    removeEventListener() {},
  };

  let healthPayload = {
    overall_status: 'ok',
    issue_count: 0,
    checked_at: Date.now() / 1000,
    hosts: {},
    remote: {enabled: false, state: 'disabled'},
    feishu: {enabled: false, connection_state: 'idle'},
    aiden_gateway: {
      configured: false, online: false, base_url: '',
      available_models: [], cooldowns: {}, aiden_61_ready: false, last_ensure_error: null,
    },
    concurrency: {
      codex_bridge: {active_total: 1, limit_total: 4, queued: 0, total_acquired: 5, max_wait_ms: 12, total_timeouts: 0},
      codex_exec: {active_total: 0, limit_total: 3, queued: 0, total_acquired: 2, max_wait_ms: 0, total_timeouts: 0},
      antigravity: {active_total: 1, limit_total: 2, queued: 2, total_acquired: 4, max_wait_ms: 85, total_timeouts: 0},
      global_worker: {active_total: 2, limit_total: 6, queued: 2, total_acquired: 9, max_wait_ms: 85, total_timeouts: 0},
    },
    hook_failures: {total: 0, recent_24h: 0, categories: {}, recent: []},
    spool_pending: 0,
  };
  const net = {
    transport: 'local',
    async request() {
      return {ok: true, status: 200, json: async () => healthPayload, text: async () => JSON.stringify(healthPayload)};
    },
  };
  const health = createHealth({net, document: doc});
  await health.open({probe: false, refresh: false});

  const aidenCardUnconf = findAll(root, n => n.dataset?.healthChannel === 'aiden_gateway')[0];
  assert.ok(aidenCardUnconf, 'Aiden gateway card rendered');
  assert.match(flattenText(aidenCardUnconf), /Aiden 轻快网关/);
  assert.match(flattenText(aidenCardUnconf), /未配置/);
  assert.doesNotMatch(aidenCardUnconf.className, /cn-card-highlight/);

  const concCard = findAll(root, n => n.dataset?.section === 'concurrency-lanes')[0];
  assert.ok(concCard, 'Concurrency overview card rendered');
  const concText = flattenText(concCard);
  assert.match(concText, /并发槽位概览/);
  assert.match(concText, /Codex Bridge/);
  assert.match(concText, /Antigravity/);
  assert.match(concText, /全局 Worker/);
  assert.match(concText, /活跃 1\/4/);
  assert.match(concText, /排队 2/);

  // Online with cooldown
  healthPayload = {
    ...healthPayload,
    aiden_gateway: {
      configured: true, online: true, base_url: 'http://127.0.0.1:4141/v1',
      available_models: ['gpt-6.1-sol', 'team-gpt-6.1', 'gemini-4-neon'],
      cooldowns: {'gpt-6.1-sol': {remaining_secs: 42.3, reason: 'rate_limit'}},
      aiden_61_ready: true, last_ensure_error: null,
    },
  };
  await health.load({probe: false, refresh: false});
  const aidenCardOnline = findAll(root, n => n.dataset?.healthChannel === 'aiden_gateway')[0];
  assert.match(flattenText(aidenCardOnline), /在线/);
  assert.match(flattenText(aidenCardOnline), /可用模型 3 个 · 冷却中 1 个/);
  assert.match(flattenText(aidenCardOnline), /gpt-6\.1-sol \(43s\)/);

  // Offline warning state
  healthPayload = {
    ...healthPayload,
    overall_status: 'warn',
    issue_count: 1,
    aiden_gateway: {
      configured: true, online: false, base_url: 'http://127.0.0.1:4141/v1',
      available_models: [], cooldowns: {}, aiden_61_ready: false,
      last_ensure_error: 'gateway exit 1',
    },
  };
  await health.load({probe: false, refresh: false});
  const aidenCardOffline = findAll(root, n => n.dataset?.healthChannel === 'aiden_gateway')[0];
  assert.match(aidenCardOffline.className, /cn-card-highlight/);
  assert.match(flattenText(aidenCardOffline), /已离线/);
  assert.match(flattenText(aidenCardOffline), /已退回官方模型/);
  assert.match(flattenText(aidenCardOffline), /gateway exit 1/);
  health.close();

  // B. Team flow bar degradation pill + assistant head lightweight tags + followups.js exclusion
  const nodes = new Map();
  const detailParent = makeEl('div', 'detail-root');
  const conv = makeEl('div', 'conversation');
  detailParent.append(conv);
  conv.parentElement = detailParent;
  nodes.set('conversation', conv);
  const teamDoc = {
    getElementById: id => nodes.get(id) || null,
    createElement: tag => {
      const e = makeEl(tag);
      Object.defineProperty(e, 'parentElement', {get: () => e.parentNode, set(v) { e.parentNode = v; }});
      return e;
    },
    createTextNode: text => String(text),
    activeElement: null,
  };
  const teamScope = {
    Date, Math, Number, Object, Array, Map, Set, JSON, String, Boolean, RegExp, Intl,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    document: teamDoc,
    window: {innerWidth: 1280},
    $: id => nodes.get(id) || null,
    serverMessages: [],
    selected: 'team-deg-1',
    providerName: p => ({codex: 'Codex', claude: 'Claude', antigravity: 'Antigravity'}[p] || p),
    hostIcon: h => makeEl('span', `icon-${h}`),
    exactTokensText: n => String(n),
    renderTeamGateRulingBar: () => {},
  };
  vm.createContext(teamScope);
  vm.runInContext(legacy('followups.js', 'teams.js'), teamScope);

  // B1. followups.js excludes aiden_codex_preflight_fallback as diagnostic
  assert.equal(teamScope.isTeamOrchestrationDiagnostic({role: 'system', team_meta: {kind: 'aiden_codex_preflight_fallback'}}), true);
  const accepted = {createdAt: 1797000000, baselineCount: 0, requestId: 'req-preflight'};
  assert.equal(teamScope.acceptedOutboxWasSuperseded('team-deg-1', accepted, [{
    role: 'system',
    timestamp: accepted.createdAt + 2,
    team_meta: {kind: 'aiden_codex_preflight_fallback'},
  }]), false);

  // B2. renderTeamFlowBar renders degraded pill when aiden_degraded_channels is non-empty, omits when empty
  const baseTeamTask = {
    session_id: 'team-deg-1',
    status: 'running',
    team: {
      enabled: true,
      status: 'running',
      active_role_id: 'coder',
      active_role_name: '开发者',
      active_mention: 'coder',
      step_count: 1,
      max_steps: 6,
      roles: [{id: 'coder', name: '开发者', mention: 'coder', host: 'codex'}],
      aiden_degraded_channels: [],
      aiden_degraded_models: [],
      aiden_degraded_reason: null,
    },
  };
  teamScope.renderTeamFlowBar(baseTeamTask);
  const flowBar = detailParent.children.find(c => c.id === 'team-flow-bar');
  assert.ok(flowBar);
  nodes.set('team-flow-bar', flowBar);
  assert.equal(findAll(flowBar, n => n.dataset?.aidenDegraded).length, 0);

  teamScope.renderTeamFlowBar({
    ...baseTeamTask,
    team: {
      ...baseTeamTask.team,
      aiden_degraded_channels: ['aiden_codex'],
      aiden_degraded_models: ['gpt-6.1-sol'],
      aiden_degraded_reason: 'aiden_gw_unavailable',
    },
  });
  const degPills = findAll(flowBar, n => n.dataset?.aidenDegraded);
  assert.equal(degPills.length, 1);
  assert.match(degPills[0].textContent, /Aiden 离线.*已退回官方/);
  assert.match(degPills[0].title, /Aiden Codex/);
  assert.match(degPills[0].title, /gpt-6\.1-sol/);
  assert.match(degPills[0].title, /aiden_gw_unavailable/);

  // B3. decorateTeamAssistantHead renders lightweight tags only when fields exist
  const plainHead = makeEl('div');
  teamScope.decorateTeamAssistantHead(plainHead, makeEl('span'), {
    role: 'assistant',
    team_meta: {role_id: 'coder', role_name: '开发者', mention: 'coder', host: 'codex', model: 'gpt-5.4'},
  }, false);
  assert.equal(findAll(plainHead, n => n.dataset?.teamTag).length, 0);

  const taggedHead = makeEl('div');
  teamScope.decorateTeamAssistantHead(taggedHead, makeEl('span'), {
    role: 'assistant',
    team_meta: {
      role_id: 'coder',
      role_name: '开发者',
      mention: 'coder',
      host: 'codex',
      model: 'gpt-5.4',
      effective_effort: 'medium',
      aiden_fallback_from: 'gpt-6.1-sol',
      aiden_unavailable_reason: 'aiden_gw_unavailable',
      effort_clamped_from: 'high',
      effort_clamp_reason: 'lightweight_step',
      rework_effort_escalated: true,
    },
  }, false);
  const fallbackTag = findAll(taggedHead, n => n.dataset?.teamTag === 'aiden-fallback')[0];
  const clampTag = findAll(taggedHead, n => n.dataset?.teamTag === 'effort-clamped')[0];
  const reworkTag = findAll(taggedHead, n => n.dataset?.teamTag === 'rework-escalated')[0];
  assert.equal(fallbackTag?.textContent, '退回官方');
  assert.match(fallbackTag?.title || '', /gpt-6\.1-sol/);
  assert.match(fallbackTag?.title || '', /aiden_gw_unavailable/);
  assert.equal(clampTag?.textContent, '智能调档');
  assert.match(clampTag?.title || '', /高.*中/);
  assert.match(clampTag?.title || '', /lightweight_step/);
  assert.equal(reworkTag?.textContent, '返工升档');
  assert.match(reworkTag?.title || '', /返工步骤/);
});
