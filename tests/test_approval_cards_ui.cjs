// M2-3 frontend tests: unified approval cards, real-time sync, countdown expiry,
// strict action filtering, 409 conflict & restart-cancelled notices, sidebar approval badge,
// composer permission tier pill, per-session override selector, first-time Turbo confirmation,
// remote_cap_exceeded 403 handling, draft default-tier display, and strict CSP/transport invariants.
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

const ROOT = path.resolve(__dirname, '..');

function makeText(text) {
  return {
    nodeType: 3,
    tagName: '#TEXT',
    parentNode: null,
    _text: String(text ?? ''),
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v ?? ''); },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
  };
}

function matchesSimple(el, part) {
  if (!el || el.nodeType === 3) return false;
  let rest = part.trim();
  if (!rest) return false;
  const tagMatch = /^[a-z0-9-]+/i.exec(rest);
  if (tagMatch) {
    if (el.tagName !== tagMatch[0].toUpperCase()) return false;
    rest = rest.slice(tagMatch[0].length);
  }
  for (const m of rest.matchAll(/#([a-z0-9_-]+)/gi)) {
    if (el.id !== m[1]) return false;
  }
  for (const m of rest.matchAll(/\.([a-z0-9_-]+)/gi)) {
    if (!el.classList.contains(m[1])) return false;
  }
  for (const m of rest.matchAll(/\[([a-z0-9_-]+)(?:="([^"]*)")?\]/gi)) {
    let val = el.getAttribute(m[1]);
    if (val === null && m[1].startsWith('data-')) {
      const camel = m[1].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      if (Object.prototype.hasOwnProperty.call(el.dataset, camel)) val = String(el.dataset[camel]);
    }
    if (val === null || val === undefined) return false;
    if (m[2] !== undefined && val !== m[2]) return false;
  }
  return true;
}

function matchesSelector(el, selector) {
  for (const branch of selector.split(',')) {
    const parts = branch.trim().split(/\s+/).filter(Boolean);
    if (!parts.length) continue;
    if (!matchesSimple(el, parts[parts.length - 1])) continue;
    let cur = el.parentNode;
    let i = parts.length - 2;
    while (i >= 0 && cur) {
      if (matchesSimple(cur, parts[i])) i--;
      cur = cur.parentNode;
    }
    if (i < 0) return true;
  }
  return false;
}

function makeEl(tag, {id = ''} = {}) {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    id,
    parentNode: null,
    children: [],
    get childNodes() { return this.children; },
    dataset: {},
    style: {},
    value: '',
    title: '',
    placeholder: '',
    href: '',
    type: '',
    rows: 0,
    maxLength: 0,
    hidden: false,
    disabled: false,
    checked: false,
    open: false,
    focused: false,
    listeners,
    get className() { return [...classes].join(' '); },
    set className(v) {
      classes.clear();
      for (const c of String(v || '').split(/\s+/).filter(Boolean)) classes.add(c);
      if (classes.size) attrs.set('class', [...classes].join(' '));
      else attrs.delete('class');
    },
    classList: {
      add(...cs) { for (const c of cs) classes.add(c); attrs.set('class', [...classes].join(' ')); },
      remove(...cs) { for (const c of cs) classes.delete(c); attrs.set('class', [...classes].join(' ')); },
      toggle(c, on) {
        const next = on === undefined ? !classes.has(c) : !!on;
        if (next) classes.add(c); else classes.delete(c);
        attrs.set('class', [...classes].join(' '));
        return next;
      },
      contains(c) { return classes.has(c); },
    },
    get textContent() {
      return this.children.map((c) => c.textContent).join('');
    },
    set textContent(v) {
      for (const old of this.children) old.parentNode = null;
      this.children = [];
      if (v !== '' && v !== null && v !== undefined) {
        const t = makeText(String(v));
        t.parentNode = this;
        this.children.push(t);
      }
    },
    setAttribute(name, val) {
      attrs.set(name, String(val));
      if (name === 'id') this.id = String(val);
      if (name === 'class') this.className = String(val);
      if (name.startsWith('data-')) {
        const camel = name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        this.dataset[camel] = String(val);
      }
    },
    getAttribute(name) {
      if (name === 'id') return this.id || null;
      if (name === 'class') return this.className || null;
      return attrs.has(name) ? attrs.get(name) : null;
    },
    removeAttribute(name) {
      attrs.delete(name);
    },
    append(...nodes) {
      for (const node of nodes) {
        if (node === null || node === undefined) continue;
        const n = typeof node === 'string' ? makeText(node) : node;
        if (n.parentNode) n.remove?.();
        n.parentNode = this;
        this.children.push(n);
      }
    },
    prepend(...nodes) {
      const prepared = nodes.filter((n) => n !== null && n !== undefined).map((n) => {
        const node = typeof n === 'string' ? makeText(n) : n;
        if (node.parentNode) node.remove?.();
        node.parentNode = this;
        return node;
      });
      this.children.unshift(...prepared);
    },
    replaceChildren(...nodes) {
      for (const old of this.children) old.parentNode = null;
      this.children = [];
      this.append(...nodes);
    },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
    contains(target) {
      if (!target) return false;
      if (target === this) return true;
      for (const child of this.children) {
        if (child === target || (child.nodeType === 1 && child.contains(target))) return true;
      }
      return false;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(event) {
      const ev = {preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...event};
      for (const fn of (listeners.get(ev.type) || []).slice()) fn(ev);
      return ev;
    },
    click() {
      if (this.disabled) return;
      this.dispatchEvent({type: 'click'});
    },
    focus() { this.focused = true; },
    scrollIntoView() {},
    querySelectorAll(selector) {
      const out = [];
      const walk = (node) => {
        for (const child of node.children) {
          if (child.nodeType !== 1) continue;
          if (matchesSelector(child, selector)) out.push(child);
          walk(child);
        }
      };
      walk(this);
      return out;
    },
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    },
  };
  return el;
}

function makeFakeDoc() {
  const byId = new Map();
  const docListeners = new Map();
  const root = makeEl('div', {id: 'root'});

  const register = (tag, id, parent = root) => {
    const el = makeEl(tag, {id});
    byId.set(id, el);
    if (parent) parent.append(el);
    return el;
  };

  const stream = register('div', 'approval-stream');
  stream.hidden = true;

  const permControl = register('div', 'permission-control');
  permControl.hidden = true;
  const permPill = register('button', 'permission-pill', permControl);
  register('span', 'permission-pill-label', permPill);
  const overrideTag = register('span', 'permission-override-tag', permPill);
  overrideTag.hidden = true;
  register('span', 'permission-pill-chevron', permPill);

  const readonlyNote = register('div', 'permission-readonly-note');
  readonlyNote.hidden = true;
  const permPanel = register('div', 'permission-panel');
  permPanel.hidden = true;

  const doc = {
    body: root,
    createElement: (tag) => makeEl(tag),
    createTextNode: (text) => makeText(text),
    getElementById: (id) => byId.get(id) || null,
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    dispatchEvent(event) {
      for (const fn of (docListeners.get(event.type) || []).slice()) fn(event);
    },
    register,
  };
  return {doc, byId, stream, permControl, permPill, readonlyNote, permPanel};
}

function makeMemoryStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
    _map: map,
  };
}

function makeResponse(status, body) {
  const text = typeof body === 'string' ? body : JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => text,
    json: async () => JSON.parse(text),
  };
}

function samplePermissions(overrides = {}) {
  return {
    configured: true,
    tiers: {
      claude_app: 'ask',
      claude_cli: 'ask',
      codex_app: 'ask',
      codex_cli: 'auto_edit',
      antigravity_app: 'host',
      antigravity_cli: 'turbo',
      trae: 'host',
    },
    remote_cap: null,
    local: true,
    endpoints: {
      claude_app: {endpoint: 'claude_app', display_name: 'Claude 桌面端', tier: 'ask', allowed_tiers: ['ask', 'auto_edit', 'turbo'], readonly: false},
      claude_cli: {endpoint: 'claude_cli', display_name: 'Claude Code 命令行', tier: 'ask', allowed_tiers: ['ask', 'auto_edit', 'turbo'], readonly: false},
      codex_app: {endpoint: 'codex_app', display_name: 'Codex 桌面端', tier: 'ask', allowed_tiers: ['ask', 'auto_edit', 'turbo'], readonly: false},
      codex_cli: {endpoint: 'codex_cli', display_name: 'Codex 命令行', tier: 'auto_edit', allowed_tiers: ['ask', 'auto_edit', 'turbo'], readonly: false},
      antigravity_app: {endpoint: 'antigravity_app', display_name: 'Antigravity 桌面端', tier: 'host', allowed_tiers: ['host'], readonly: true},
      antigravity_cli: {endpoint: 'antigravity_cli', display_name: 'Antigravity 命令行', tier: 'turbo', allowed_tiers: ['ask', 'auto_edit', 'turbo'], readonly: false},
      trae: {endpoint: 'trae', display_name: 'TRAE IDE', tier: 'host', allowed_tiers: ['host'], readonly: true},
    },
    tier_options: [
      {id: 'ask', label: '每次询问', description: '执行命令或修改文件前在看板发起审批'},
      {id: 'auto_edit', label: '自动放行编辑', description: '工作区内文件编辑自动通过，命令与工作区外改动仍需审批'},
      {id: 'turbo', label: '完全免授权', description: '自动执行全部操作，仅在模型主动提问或触发安全底线时询问'},
      {id: 'host', label: '沿用宿主设置', description: '该端由宿主自身处理权限，看板不接管审批'},
    ],
    ...overrides,
  };
}

let cachedModules = null;
async function loadModules() {
  if (!cachedModules) {
    const [approvalsMod, i18nMod] = await Promise.all([
      import('../web/src/approvals/index.js'),
      import('../web/src/i18n/index.js'),
    ]);
    cachedModules = {approvalsMod, i18nMod};
  }
  return cachedModules;
}

test('pending approval card renders command/diff/risk/countdown, fetches missing detail on demand, and strictly filters buttons by ticket.actions', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  const requests = [];
  let nowSec = 10000;
  const intervals = [];
  const copied = [];

  const longCmd = Array.from({length: 12}, (_, i) => `echo line-${i + 1} && <script>alert(1)</script>`).join('\n');
  const ticketListSummary = {
    id: 'apr_0001',
    session_id: 'sess-1',
    endpoint: 'claude_cli',
    kind: 'command',
    tool: 'Bash',
    title: '<b>运行构建脚本</b>',
    summary: '需要运行生产构建并检查输出',
    detail: {}, // Intentionally empty in list payload to verify on-demand GET /api/approvals/<id>
    risk: {reason: '可能改动工作区外文件', flags: ['outside_workspace', 'network']},
    options: ['allow_once', 'allow_session', 'deny', 'deny_with_message', 'deny_and_stop'],
    actions: ['allow_once', 'deny', 'deny_and_stop'], // Subset: must NOT render allow_session or deny_with_message
    state: 'pending',
    expires_at: nowSec + 58 * 60 + 12,
  };
  const ticketFullDetail = {
    ...ticketListSummary,
    detail: {
      cwd: '/work/demo',
      command: longCmd,
      files: [
        {
          path: 'src/app.js',
          change: 'update',
          diff: '--- a/src/app.js\n+++ b/src/app.js\n@@ -1,2 +1,2 @@\n-oldLine()\n+newLine()',
        },
        {
          path: 'src/old.js',
          change: 'move',
          move_path: 'src/renamed.js',
          old_text: 'const a = 1;',
          new_text: 'const a = 2;',
        },
      ],
      files_truncated: 3,
      raw: {cmd: 'npm run build'},
    },
  };

  const net = {
    async request(url, init) {
      requests.push({url, method: init?.method || 'GET', body: init?.body || null});
      if (url === '/api/approvals?session_id=sess-1') {
        return makeResponse(200, {approvals: [ticketListSummary], count: 1});
      }
      if (url === '/api/approvals/apr_0001') {
        return makeResponse(200, ticketFullDetail);
      }
      if (url === '/api/permissions') {
        return makeResponse(200, samplePermissions());
      }
      throw new Error(`unexpected URL ${url}`);
    },
  };

  const ctrl = approvalsMod.createApprovals({
    net,
    i18n: i18nMod.createI18n(),
    document: doc,
    now: () => nowSec,
    setIntervalFn: (fn, ms) => { intervals.push({fn, ms}); return intervals.length; },
    clearIntervalFn: () => {},
    copyText: async (text) => { copied.push(text); return true; },
  });

  await ctrl.loadPermissions();
  await ctrl.selectSession('sess-1');

  assert.equal(stream.hidden, false);
  assert.ok(requests.some((r) => r.url === '/api/approvals?session_id=sess-1'), 'must fetch session tickets');
  assert.ok(requests.some((r) => r.url === '/api/approvals/apr_0001'), 'must lazily fetch full detail when missing on pending ticket');

  const card = stream.querySelector('.approval-card.is-pending');
  assert.ok(card, 'pending card rendered');
  assert.equal(card.querySelector('.approval-title').textContent, '<b>运行构建脚本</b>', 'plain textContent without HTML parsing');
  assert.equal(card.querySelector('.approval-kind').textContent, '命令执行');
  assert.equal(card.querySelector('.approval-tool').textContent, 'Bash');
  assert.equal(card.querySelector('.approval-endpoint').textContent, 'Claude Code 命令行');
  assert.equal(card.querySelector('.approval-cwd-value').textContent, '/work/demo');
  assert.match(card.querySelector('.approval-risk').textContent, /可能改动工作区外文件/);
  assert.deepEqual(card.querySelectorAll('.approval-risk-flag').map((el) => el.textContent), ['outside_workspace', 'network']);

  // Long command collapsed by default, toggles open, and copy button works
  const cmdPre = card.querySelector('.approval-code');
  assert.ok(cmdPre.classList.contains('is-collapsed'), 'long command starts collapsed');
  const foldBtn = card.querySelector('.approval-fold-btn');
  assert.match(foldBtn.textContent, /12 行/);
  foldBtn.click();
  assert.equal(cmdPre.classList.contains('is-collapsed'), false, 'command expands on fold click');
  card.querySelector('.approval-copy-btn').click();
  await Promise.resolve();
  assert.equal(copied[0], longCmd);

  // Files, diff lines, old/new text, and truncated note
  const fileItems = card.querySelectorAll('.approval-file-item');
  assert.equal(fileItems.length, 2);
  assert.equal(fileItems[0].querySelector('.approval-file-change').textContent, '修改');
  assert.equal(fileItems[0].querySelectorAll('.diff-add').length, 1);
  assert.equal(fileItems[0].querySelectorAll('.diff-del').length, 1);
  assert.equal(fileItems[1].querySelector('.approval-file-change').textContent, '移动');
  assert.match(fileItems[1].querySelector('.approval-file-path').textContent, /src\/old\.js → src\/renamed\.js/);
  assert.match(card.querySelector('.approval-files-truncated').textContent, /另有 3 个文件/);

  // Strictly render ONLY actions present in ticket.actions
  const actionButtons = card.querySelectorAll('.approval-card-actions button');
  assert.deepEqual(actionButtons.map((b) => b.dataset.decision), ['allow_once', 'deny', 'deny_and_stop']);
  assert.equal(card.querySelector('[data-decision="allow_session"]'), null);
  assert.equal(card.querySelector('[data-decision="deny_with_message"]'), null);

  // Countdown starts at 58:12, ticks in-place, turns urgent <= 60s, and auto-refreshes at 0
  const cd = card.querySelector('.approval-countdown');
  assert.equal(cd.textContent, '剩余 58:12');
  assert.equal(intervals.length, 1);
  nowSec += 57 * 60 + 20; // 52 seconds remaining
  ctrl.tickCountdowns();
  assert.equal(cd.textContent, '剩余 00:52');
  assert.ok(cd.classList.contains('is-urgent'));

  const beforeExpireReqs = requests.filter((r) => r.url === '/api/approvals?session_id=sess-1').length;
  nowSec += 60; // expired
  const expiredIds = ctrl.tickCountdowns();
  assert.deepEqual(expiredIds, ['apr_0001']);
  assert.equal(cd.textContent, '已到期，正在同步…');
  await new Promise((r) => setTimeout(r, 0));
  const afterExpireReqs = requests.filter((r) => r.url === '/api/approvals?session_id=sess-1').length;
  assert.equal(afterExpireReqs, beforeExpireReqs + 1, 'expiry triggers auto-refresh once');
  ctrl.dispose();
});

test('approval decisions: allow_once (anti-reentrancy + delivered=false), deny_with_message empty validation, 409 conflict refresh, remote_cap deny-only, and restart-cancelled notice', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  const posts = [];
  let pendingResolve = null;
  let ticketList = [
    {
      id: 'apr_allow',
      session_id: 'sess-2',
      endpoint: 'codex_cli',
      kind: 'command',
      tool: 'shell',
      title: '执行测试',
      detail: {command: 'npm test'},
      options: ['allow_once', 'allow_session', 'deny', 'deny_with_message', 'deny_and_stop'],
      actions: ['allow_once', 'allow_session', 'deny', 'deny_with_message', 'deny_and_stop'],
      state: 'pending',
      expires_at: 20000,
    },
    {
      id: 'apr_conflict',
      session_id: 'sess-2',
      endpoint: 'claude_cli',
      kind: 'file_change',
      tool: 'Edit',
      title: '修改配置文件',
      detail: {files: [{path: 'config.json', change: 'update'}]},
      options: ['allow_once', 'deny'],
      actions: ['allow_once', 'deny'],
      state: 'pending',
      expires_at: 20000,
    },
    {
      id: 'apr_capped',
      session_id: 'sess-2',
      endpoint: 'claude_cli',
      kind: 'command',
      tool: 'Bash',
      title: '远程受限命令',
      detail: {command: 'rm -rf dist'},
      options: ['allow_once', 'deny', 'deny_and_stop'],
      actions: ['deny', 'deny_and_stop'], // Remote cap stripped allow_once
      state: 'pending',
      expires_at: 20000,
    },
    {
      id: 'apr_restart',
      session_id: 'sess-2',
      endpoint: 'antigravity_cli',
      kind: 'command',
      tool: 'run_command',
      title: '重启前挂起的命令',
      state: 'cancelled',
      state_reason: '看板重启，请重新发起',
      actions: [],
    },
  ];
  let sessionsChanged = 0;

  const net = {
    async request(url, init) {
      if (url === '/api/approvals?session_id=sess-2') {
        return makeResponse(200, {approvals: ticketList, count: ticketList.length});
      }
      if (url === '/api/approvals/apr_allow/decide') {
        posts.push({id: 'apr_allow', body: JSON.parse(init.body)});
        return await new Promise((resolve) => { pendingResolve = resolve; });
      }
      if (url === '/api/approvals/apr_conflict/decide') {
        posts.push({id: 'apr_conflict', body: JSON.parse(init.body)});
        return makeResponse(409, {
          ok: false,
          code: 'already_decided',
          error: 'already_decided',
          message: '该审批请求已被处理，请刷新看板',
          ticket: {
            ...ticketList[1],
            state: 'approved',
            decision: 'allow_once',
            decided_by: {via: 'feishu', device_id: 'ou_123', at: 10050},
            actions: [],
          },
        });
      }
      if (url === '/api/approvals/apr_conflict') {
        return makeResponse(200, {
          ...ticketList[1],
          state: 'approved',
          decision: 'allow_once',
          decided_by: {via: 'feishu', device_id: 'ou_123', at: 10050},
          actions: [],
        });
      }
      throw new Error(`unexpected URL ${url}`);
    },
  };

  let focusedPrompt = 0;
  const ctrl = approvalsMod.createApprovals({
    net,
    i18n: i18nMod.createI18n(),
    document: doc,
    now: () => 10000,
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });
  ctrl.bindLegacy({
    onSessionsChanged: () => { sessionsChanged++; },
    onFocusPrompt: () => { focusedPrompt++; },
  });

  await ctrl.selectSession('sess-2');

  // 1) Remote-cap deny-only card shows gentle notice and only deny buttons
  const cappedCard = stream.querySelector('[data-ticket-id="apr_capped"]');
  assert.ok(cappedCard);
  assert.deepEqual(
    cappedCard.querySelectorAll('.approval-card-actions button').map((b) => b.dataset.decision),
    ['deny', 'deny_and_stop'],
  );
  assert.match(cappedCard.querySelector('.approval-remote-cap-notice').textContent, /远程权限上限保护仅允许拒绝/);

  // 2) Restart-cancelled card renders prominently (not collapsed) with D7 alert + focus button
  const restartCard = stream.querySelector('[data-ticket-id="apr_restart"]');
  assert.ok(restartCard.classList.contains('is-restart-cancelled'));
  assert.equal(restartCard.tagName, 'ARTICLE');
  assert.match(restartCard.querySelector('.approval-restart-alert').textContent, /看板重启导致该次待决审批已作废，请重新发送追问发起/);
  restartCard.querySelector('[data-action="focus-prompt"]').click();
  assert.equal(focusedPrompt, 1);

  // 3) deny_with_message validates non-empty explanation before submitting
  const allowCard = stream.querySelector('[data-ticket-id="apr_allow"]');
  allowCard.querySelector('[data-decision="deny_with_message"]').click();
  const denyForm = stream.querySelector('.approval-deny-form[data-ticket-id="apr_allow"]');
  assert.ok(denyForm, 'deny_with_message opens input form');
  const textarea = denyForm.querySelector('textarea');
  textarea.value = '   ';
  denyForm.dispatchEvent({type: 'submit'});
  assert.equal(posts.length, 0, 'empty explanation must NOT call decide API');
  assert.match(denyForm.querySelector('.approval-inline-error').textContent, /请先填写拒绝说明/);

  // Fill valid explanation and submit -> anti-reentrancy blocks second click while in flight
  textarea.value = '请改用单元测试命令';
  textarea.dispatchEvent({type: 'input'});
  denyForm.dispatchEvent({type: 'submit'});
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].body, {decision: 'deny_with_message', message: '请改用单元测试命令'});
  // Buttons disabled while loading
  const busyCard = stream.querySelector('[data-ticket-id="apr_allow"]');
  assert.ok(busyCard.querySelectorAll('.approval-card-actions button').every((b) => b.disabled));
  // Attempt duplicate decide while in flight
  await ctrl.decideTicket('apr_allow', 'allow_once');
  assert.equal(posts.length, 1, 'duplicate decide while submitting is ignored');

  // Resolve with delivered: false -> updates to terminal, expanded, with undelivered warning
  pendingResolve(makeResponse(200, {
    ok: true,
    code: 'decided',
    delivered: false,
    ticket: {
      ...ticketList[0],
      state: 'denied',
      decision: 'deny_with_message',
      message: '请改用单元测试命令',
      decided_by: {via: 'local', device_id: null, at: 10020},
      delivery: 'failed: process exited',
      actions: [],
    },
  }));
  await new Promise((r) => setTimeout(r, 0));

  const resolvedAllow = stream.querySelector('[data-ticket-id="apr_allow"]');
  assert.equal(resolvedAllow.tagName, 'DETAILS');
  assert.equal(resolvedAllow.open, true, 'undelivered ticket auto-expands so warning is visible');
  assert.match(resolvedAllow.textContent, /已拒绝并附说明/);
  assert.match(resolvedAllow.textContent, /未能送达宿主.*failed: process exited/);
  assert.equal(sessionsChanged, 1);

  // 4) 409 conflict: handled on Feishu -> refreshes latest ticket, expands, displays Feishu source
  const conflictCard = stream.querySelector('[data-ticket-id="apr_conflict"]');
  conflictCard.querySelector('[data-decision="allow_once"]').click();
  await new Promise((r) => setTimeout(r, 0));
  const resolvedConflict = stream.querySelector('[data-ticket-id="apr_conflict"]');
  assert.equal(resolvedConflict.tagName, 'DETAILS');
  assert.equal(resolvedConflict.open, true);
  assert.match(resolvedConflict.textContent, /该审批已被飞书处理/);
  assert.match(resolvedConflict.querySelector('.approval-via-pill').textContent, /飞书/);
  assert.equal(sessionsChanged, 2);

  ctrl.dispose();
});

test('composer permission pill: turbo warning style, host readonly pill, session override PUT, reset default, first-time turbo confirmation, remote_cap_exceeded 403, and draft defaults', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, permControl, permPill, readonlyNote, permPanel} = makeFakeDoc();
  const storage = makeMemoryStorage();
  const puts = [];
  let nextPutResponse = null;

  const net = {
    async request(url, init) {
      if (url === '/api/permissions') {
        return makeResponse(200, samplePermissions());
      }
      if (url.endsWith('/permission') && init?.method === 'PUT') {
        const body = JSON.parse(init.body);
        puts.push({url, body});
        if (nextPutResponse) {
          const resp = nextPutResponse;
          nextPutResponse = null;
          return resp;
        }
        const tier = body.tier === null ? 'ask' : body.tier;
        return makeResponse(200, {
          ok: true,
          session_id: 'sess-claude',
          endpoint: 'claude_cli',
          permission_tier: tier,
          permission_override: body.tier,
        });
      }
      throw new Error(`unexpected URL ${url}`);
    },
  };

  const updates = [];
  const ctrl = approvalsMod.createApprovals({
    net,
    i18n: i18nMod.createI18n(),
    document: doc,
    storage,
  });
  ctrl.bindLegacy({
    onTaskPermissionChanged: (sid, updated) => { updates.push({sid, updated}); },
  });
  await ctrl.loadPermissions();

  // 1) Fixed host endpoint (TRAE / Antigravity App): read-only pill, no switching dropdown
  const traeTask = {session_id: 'sess-trae', provider: 'trae', endpoint: 'trae', permission_tier: 'host', permission_override: null};
  ctrl.renderPermissionForTask(traeTask);
  assert.equal(permControl.hidden, false);
  assert.ok(permPill.classList.contains('tier-host'));
  assert.ok(permPill.classList.contains('is-readonly'));
  assert.equal(permPill.dataset.readonly, 'true');
  assert.equal(doc.getElementById('permission-pill-label').textContent, '沿用宿主设置');
  assert.equal(doc.getElementById('permission-pill-chevron').hidden, true);
  assert.match(permPill.title, /该端由桌面应用或 IDE 自身控制权限/);

  permPill.click();
  assert.equal(permPanel.hidden, true, 'host endpoint must NEVER open tier switching dropdown');
  assert.equal(readonlyNote.hidden, false, 'clicking host pill toggles compact read-only explanation');
  assert.match(readonlyNote.textContent, /该端由桌面应用或 IDE 自身控制权限/);

  // 2) Configurable endpoint (claude_cli) at ask -> switch to auto_edit -> shows override tag & reset button
  const claudeTask = {session_id: 'sess-claude', provider: 'claude', endpoint: 'claude_cli', permission_tier: 'ask', permission_override: null};
  ctrl.renderPermissionForTask(claudeTask);
  assert.equal(permPill.dataset.readonly, 'false');
  assert.ok(permPill.classList.contains('tier-ask'));
  assert.equal(doc.getElementById('permission-pill-label').textContent, '每次询问');
  assert.equal(doc.getElementById('permission-override-tag').hidden, true);

  permPill.click();
  assert.equal(permPanel.hidden, false);
  assert.deepEqual(
    permPanel.querySelectorAll('.permission-option').map((b) => b.dataset.tier),
    ['ask', 'auto_edit', 'turbo'],
  );
  assert.equal(permPanel.querySelector('[data-action="reset-default"]'), null, 'no reset button when no override');

  permPanel.querySelector('.permission-option[data-tier="auto_edit"]').click();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(puts.length, 1);
  assert.deepEqual(puts[0], {url: '/api/sessions/sess-claude/permission', body: {tier: 'auto_edit'}});
  assert.ok(permPill.classList.contains('tier-auto_edit'));
  assert.equal(doc.getElementById('permission-override-tag').hidden, false, 'override tag visible after temporary override');
  assert.equal(updates[0].updated.permission_override, 'auto_edit');

  // 3) First-time switch to turbo requires explicit risk confirmation before PUT
  permPill.click();
  assert.ok(permPanel.querySelector('[data-action="reset-default"]'), 'reset button shown when overridden');
  permPanel.querySelector('.permission-option[data-tier="turbo"]').click();
  assert.equal(puts.length, 1, 'must NOT submit PUT before first-time turbo confirmation');
  const confirmBox = permPanel.querySelector('.permission-turbo-confirm');
  assert.ok(confirmBox, 'inline turbo confirmation box rendered');
  assert.match(confirmBox.textContent, /模型将直接执行命令与修改文件而不再询问确认/);

  // Cancel confirmation -> still no PUT
  confirmBox.querySelector('[data-action="cancel-turbo"]').click();
  assert.equal(permPanel.querySelector('.permission-turbo-confirm'), null);
  assert.equal(puts.length, 1);

  // Confirm turbo -> persists flag and submits PUT
  permPanel.querySelector('.permission-option[data-tier="turbo"]').click();
  permPanel.querySelector('[data-action="confirm-turbo"]').click();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(puts.length, 2);
  assert.deepEqual(puts[1].body, {tier: 'turbo'});
  assert.equal(storage.getItem('tatai-turbo-risk-confirmed'), '1');
  assert.ok(permPill.classList.contains('tier-turbo'), 'turbo pill carries prominent warning class');
  assert.equal(doc.getElementById('permission-pill-label').textContent, '完全免授权 (Turbo)');

  // 4) Reset default sends {tier: null}
  permPill.click();
  permPanel.querySelector('[data-action="reset-default"]').click();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(puts.length, 3);
  assert.deepEqual(puts[2].body, {tier: null});
  assert.equal(doc.getElementById('permission-override-tag').hidden, true);
  assert.ok(permPill.classList.contains('tier-ask'));

  // 5) Subsequent turbo switch in same browser skips confirmation and handles 403 remote_cap_exceeded
  nextPutResponse = makeResponse(403, {
    error: 'remote_cap_exceeded',
    message: '远程设备不能将会话权限档位设置为高于远程上限',
  });
  permPill.click();
  permPanel.querySelector('.permission-option[data-tier="turbo"]').click();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(puts.length, 4, 'second turbo switch skips confirmation and calls PUT directly');
  assert.equal(permPanel.hidden, false, 'panel stays open to display 403 error');
  assert.match(permPanel.querySelector('.permission-error').textContent, /高于远程上限/);
  assert.ok(permPill.classList.contains('tier-ask'), 'pill remains at previous tier on 403');

  // 6) Draft mode shows default tier from GET /api/permissions for each host/transport
  const codexHint = ctrl.renderPermissionForDraft({host: 'codex'}, {antigravityUsesCli: false});
  assert.match(codexHint, /Codex 命令行.*自动放行编辑/);
  assert.equal(doc.getElementById('permission-pill-label').textContent, '默认：自动放行编辑');

  const agyAppHint = ctrl.renderPermissionForDraft({host: 'antigravity'}, {antigravityUsesCli: false});
  assert.match(agyAppHint, /沿用宿主设置/);
  assert.ok(permPill.classList.contains('tier-host'));

  const agyCliHint = ctrl.renderPermissionForDraft({host: 'antigravity'}, {antigravityUsesCli: true});
  assert.match(agyCliHint, /完全免授权/);
  assert.ok(permPill.classList.contains('tier-turbo'));

  ctrl.dispose();
});

test('sidebar task-row renders prominent 待审批（N） badge distinct from 待回答, and task-list signature reacts to pending_approvals', () => {
  const doc = makeFakeDoc().doc;
  const listEl = makeEl('div', {id: 'list'});
  const scope = {
    document: doc,
    list: listEl,
    selected: null,
    tasks: [],
    boardPath: (p) => p,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    usageText: () => '',
    hostIcon: () => makeEl('span'),
    navigateToTask() {},
    matchMedia: () => ({matches: false}),
    $: (id) => (id === 'list' ? listEl : makeEl('div', {id})),
  };
  vm.createContext(scope);
  vm.runInContext(legacy('task-row.js', 'task-list.js'), scope);

  // Task with pending_approvals=2 shows 待审批（2） badge
  const appTask = {
    session_id: 'aaaa0001-0000-4000-8000-000000000001',
    provider: 'claude',
    project_name: 'Tatai',
    title: '审批测试',
    status: 'running',
    needs_approval: true,
    pending_approvals: 2,
    updated_at: 1000,
    last_activity_at: 1000,
  };
  const rowApp = scope.taskRow(appTask);
  const badge = rowApp.querySelector('.approval-badge');
  assert.ok(badge, 'renders .approval-badge when pending_approvals > 0');
  assert.equal(badge.textContent, '待审批（2）');
  assert.equal(scope.isTaskPending(appTask), true);

  // Question-only task shows 待回答 without .approval-badge
  const qTask = {
    session_id: 'aaaa0002-0000-4000-8000-000000000002',
    provider: 'claude',
    project_name: 'Tatai',
    title: '提问测试',
    status: 'running',
    awaiting: 'question',
    pending_approvals: 0,
    updated_at: 999,
    last_activity_at: 999,
  };
  const rowQ = scope.taskRow(qTask);
  assert.equal(rowQ.querySelector('.approval-badge'), null);
  assert.match(rowQ.querySelector('.task-bottom').textContent, /待回答/);

  // Both question and approval ticket at once: distinguishes 待回答 and 待审批（1）
  const bothTask = {...qTask, session_id: 'aaaa0003-0000-4000-8000-000000000003', pending_approvals: 1, needs_approval: true};
  const rowBoth = scope.taskRow(bothTask);
  assert.equal(rowBoth.querySelector('.approval-badge').textContent, '待审批（1）');
  assert.match(rowBoth.querySelector('.task-bottom').textContent, /待回答/);
});

test('syncSession triggers on pending_approvals changes and session completion; 200 allow_once collapses terminal strip; 403/400 errors display cleanly', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  const calls = [];
  let currentTickets = [];
  let decideResponse = null;

  const net = {
    async request(url, init) {
      calls.push({url, method: init?.method || 'GET'});
      if (url === '/api/approvals?session_id=sess-sync') {
        return makeResponse(200, {approvals: currentTickets, count: currentTickets.length});
      }
      if (url.endsWith('/decide')) {
        return decideResponse;
      }
      throw new Error(`unexpected URL ${url}`);
    },
  };

  const ctrl = approvalsMod.createApprovals({
    net,
    i18n: i18nMod.createI18n(),
    document: doc,
    now: () => 1000,
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });

  // Open session with 0 approvals
  await ctrl.selectSession('sess-sync', {session_id: 'sess-sync', status: 'running', pending_approvals: 0, needs_approval: false});
  assert.equal(calls.length, 1);
  assert.equal(stream.hidden, true);

  // Unchanged poll while idle with no dirty event -> does not spam GET /api/approvals
  await ctrl.syncSession({session_id: 'sess-sync', status: 'running', pending_approvals: 0, needs_approval: false});
  assert.equal(calls.length, 1);

  // pending_approvals rises to 1 -> triggers fetch and renders card
  currentTickets = [{
    id: 'apr_sync_1',
    session_id: 'sess-sync',
    endpoint: 'codex_app',
    kind: 'network',
    tool: 'WebFetch',
    title: '访问外部文档',
    detail: {cwd: '/work/demo'},
    options: ['allow_once', 'deny'],
    actions: ['allow_once', 'deny'],
    state: 'pending',
    expires_at: 2000,
  }];
  await ctrl.syncSession({session_id: 'sess-sync', status: 'running', pending_approvals: 1, needs_approval: true});
  assert.equal(calls.length, 2);
  assert.equal(ctrl.hasPendingTickets('sess-sync'), true);
  assert.equal(stream.querySelector('.approval-kind').textContent, '网络请求');

  // 403 forbidden displays error notice without collapsing card
  decideResponse = makeResponse(403, {ok: false, code: 'forbidden', error: 'forbidden', message: '当前来源受远程权限上限限制，不能执行该操作'});
  await ctrl.decideTicket('apr_sync_1', 'allow_once');
  assert.match(stream.querySelector('.approval-card-notice.is-error').textContent, /远程权限上限限制/);

  // 200 allow_once (delivered: true) collapses into compact terminal <details> (closed by default)
  decideResponse = makeResponse(200, {
    ok: true,
    code: 'decided',
    delivered: true,
    ticket: {
      ...currentTickets[0],
      state: 'approved',
      decision: 'allow_once',
      decided_by: {via: 'local', device_id: null, at: 1010},
      delivery: 'sent',
      actions: [],
    },
  });
  currentTickets = [JSON.parse(await decideResponse.text()).ticket];
  await ctrl.decideTicket('apr_sync_1', 'allow_once');
  const terminal = stream.querySelector('[data-ticket-id="apr_sync_1"]');
  assert.equal(terminal.tagName, 'DETAILS');
  assert.equal(terminal.open, false, 'normal delivered decision collapses into compact strip');
  assert.match(terminal.querySelector('.approval-terminal-summary').textContent, /已批准.*访问外部文档.*本机/);

  // Session ends (running -> completed) -> triggers final approval refresh
  const beforeEnd = calls.length;
  await ctrl.syncSession({session_id: 'sess-sync', status: 'completed', pending_approvals: 0, needs_approval: false});
  assert.equal(calls.length, beforeEnd + 1, 'session completion triggers approval sync');
  ctrl.dispose();
});

test('legacy composer suppresses duplicate #approval card when unified pending tickets exist and forwards permission pill rendering', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, permPill, stream} = makeFakeDoc();
  const extraEls = new Map();
  const getAny = (id) => {
    const existing = doc.getElementById(id);
    if (existing) return existing;
    if (!extraEls.has(id)) extraEls.set(id, makeEl('div', {id}));
    return extraEls.get(id);
  };

  const net = {
    async request(url) {
      if (url === '/api/permissions') return makeResponse(200, samplePermissions());
      if (url === '/api/approvals?session_id=sess-comp') {
        return makeResponse(200, {
          approvals: [{
            id: 'apr_comp_1',
            session_id: 'sess-comp',
            endpoint: 'claude_cli',
            kind: 'command',
            tool: 'Bash',
            title: '运行 pytest',
            detail: {command: 'pytest'},
            options: ['allow_once', 'deny'],
            actions: ['allow_once', 'deny'],
            state: 'pending',
            expires_at: 9999999999,
          }],
          count: 1,
        });
      }
      throw new Error(`unexpected URL ${url}`);
    },
  };
  const i18n = i18nMod.createI18n();
  const approvals = approvalsMod.createApprovals({
    net,
    i18n,
    document: doc,
    now: () => 1000,
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });
  await approvals.loadPermissions();
  await approvals.selectSession('sess-comp');

  const task = {
    session_id: 'sess-comp',
    native_session_id: 'sess-comp',
    provider: 'claude',
    endpoint: 'claude_cli',
    permission_tier: 'turbo',
    permission_override: 'turbo',
    pending_approvals: 1,
    needs_approval: true,
    status: 'running',
  };
  const scope = {
    Tatai: {net, i18n, approvals},
    location: {hostname: '127.0.0.1'},
    boardBase: '',
    selected: 'sess-comp',
    draft: null,
    quote: null,
    tasks: [task],
    followup: {status: 'needs_approval', approval: {detail: 'legacy detail'}},
    busy: false,
    interruptBusy: false,
    interruptNotice: '',
    pendingPhotos: [],
    antigravityStatus: {transport_mode: 'app', sidecar_connected: true},
    transportSwitching: false,
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    modelCatalog: [],
    confirmationBySession: new Map(),
    optimisticBySession: new Map(),
    questionGroups: [],
    Option: class { constructor(text, value) { this.text = text; this.value = value; } },
    document: doc,
    hostIcon: () => makeEl('span'),
    $: getAny,
  };
  vm.createContext(scope);
  vm.runInContext(legacy('i18n.js', 'settings.js', 'hosts.js', 'approval.js', 'composer.js'), scope);

  scope.renderComposer(task);
  assert.equal(getAny('approval').hidden, true, 'legacy #approval box stays hidden when unified approval stream has pending tickets');
  assert.equal(stream.hidden, false);
  assert.match(getAny('followup-state').textContent, /上方审批卡中处理/);
  assert.ok(permPill.classList.contains('tier-turbo'));
  assert.equal(doc.getElementById('permission-override-tag').hidden, false);
  approvals.dispose();
});

test('bridge.js, shell.js, dashboard.html, and web/src/approvals/* uphold dual-entry parity, turbo warning CSS, and strict CSP/transport rules', () => {
  const bridgeSrc = fs.readFileSync(path.join(ROOT, 'web/src/bridge.js'), 'utf8');
  const shellSrc = fs.readFileSync(path.join(ROOT, 'web/src/shell.js'), 'utf8');
  const cssSrc = fs.readFileSync(path.join(ROOT, 'web/src/styles/approvals.css'), 'utf8');
  const html = page();

  assert.match(bridgeSrc, /createApprovals/);
  assert.match(shellSrc, /createApprovals/);
  for (const id of ['approval-stream', 'permission-control', 'permission-pill', 'permission-panel', 'permission-readonly-note']) {
    assert.match(html, new RegExp(`id="${id}"`), `dashboard skeleton must contain #${id}`);
  }
  // Turbo pill must carry prominent amber/orange-red warning CSS
  assert.match(cssSrc, /\.permission-pill\.tier-turbo\{[^}]*#dc5b16/);
  assert.match(cssSrc, /\.permission-pill\.tier-turbo \.permission-dot\{[^}]*#dc2626/);

  // Strict CSP & transport audit across all modules under web/src/approvals/
  const dir = path.join(ROOT, 'web/src/approvals');
  for (const name of fs.readdirSync(dir)) {
    if (!name.endsWith('.js')) continue;
    const raw = fs.readFileSync(path.join(dir, name), 'utf8');
    const codeOnly = raw.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|\s)\/\/.*$/gm, '');
    assert.doesNotMatch(codeOnly, /\binnerHTML\b|\bouterHTML\b|insertAdjacentHTML|document\.write/, `${name} must never use innerHTML`);
    assert.doesNotMatch(codeOnly, /setAttribute\s*\(\s*['"]style['"]|\sstyle\s*=/i, `${name} must never write inline style attributes`);
    assert.doesNotMatch(codeOnly, /\beval\s*\(|new\s+Function\s*\(/, `${name} must never use eval/Function`);
    assert.doesNotMatch(codeOnly, /\b(?:window\.|globalThis\.)?fetch\s*\(/, `${name} must route all HTTP through Tatai.net, never bare fetch()`);
  }
});

test('multiple resolved session-approved commands collapse into a single process pill instead of flooding top-level stream', async () => {
  const {i18nMod} = await loadModules();
  const cardsMod = await import(path.join(ROOT, 'web/src/approvals/cards.js'));
  const {doc, stream} = makeFakeDoc();
  const renderer = cardsMod.createApprovalCardsRenderer({doc, i18n: i18nMod.createI18n()});

  const tickets = Array.from({length: 5}, (_, idx) => ({
    id: `apr_batch_${idx + 1}`,
    session_id: 'sess-batch',
    endpoint: 'codex_app',
    kind: 'command',
    tool: 'Bash',
    title: `/bin/zsh -lc "git status --short #${idx + 1}"`,
    state: 'approved',
    decision: 'allow_session',
    delivery: 'delivered',
    decided_by: {via: 'remote'},
  }));

  renderer.render(stream, tickets, {sessionId: 'sess-batch'});
  assert.equal(stream.children.length, 1, 'all terminal approvals collapse into one top-level process group');
  const group = stream.querySelector('.approval-process-group');
  assert.ok(group);
  assert.equal(group.tagName, 'DETAILS');
  assert.equal(group.open, false, 'process approval group is collapsed by default');
  assert.match(group.querySelector('.approval-process-summary').textContent, /过程审批 · 已放行 5 条命令/);
  assert.equal(group.querySelectorAll('.approval-card.is-terminal').length, 5);

  // Toggling open persists across subsequent re-renders for the same session
  group.open = true;
  group.dispatchEvent({type: 'toggle'});
  renderer.render(stream, tickets, {sessionId: 'sess-batch'});
  assert.equal(stream.querySelector('.approval-process-group').open, true);

  // Delivery failure auto-opens the group even on a fresh session
  const failedTickets = [{...tickets[0], id: 'apr_fail_1', delivery: 'failed:host_offline'}];
  renderer.render(stream, failedTickets, {sessionId: 'sess-fail'});
  assert.equal(stream.querySelector('.approval-process-group').open, true);

  // Older terminal approvals from prior turns are retired once a newer user message arrives
  const timedTickets = [
    {...tickets[0], id: 'apr_old_1', created_at: 1700000100, updated_at: 1700000105, decided_by: {via: 'remote', at: 1700000105}},
    {...tickets[1], id: 'apr_old_2', created_at: 1700000110, updated_at: 1700000115, decided_by: {via: 'remote', at: 1700000115}},
  ];
  renderer.render(stream, timedTickets, {sessionId: 'sess-turns', latestUserMessageTime: 1700000200});
  assert.equal(stream.hidden, true, 'old resolved approvals must not stay pinned below a newer user message');
  assert.equal(stream.children.length, 0);

  // New-turn approvals after the latest user message still render in the process pill
  const mixedTurnTickets = [
    ...timedTickets,
    {...tickets[2], id: 'apr_new_1', created_at: 1700000205, updated_at: 1700000208, decided_by: {via: 'remote', at: 1700000208}},
  ];
  renderer.render(stream, mixedTurnTickets, {sessionId: 'sess-turns', latestUserMessageTime: 1700000200});
  assert.equal(stream.hidden, false);
  assert.equal(stream.querySelectorAll('.approval-card.is-terminal').length, 1);
  assert.ok(stream.querySelector('[data-ticket-id="apr_new_1"]'));
});

function businessTicket(overrides = {}) {
  return {
    id: 'apr_business', session_id: 'ad43f3d0-a986-4bb0-9434-881d708118cb',
    kind: 'business_action', channel: 'business_api', state: 'pending',
    title: '<b>执行发布</b>', summary: '请核对本次业务动作',
    metadata: {action_code: 'publish-42', revision: 0, draft_id: 'draft-17', payload_sha256: 'a'.repeat(64), extra: 'must not send'},
    options: [{id: 'approve', label: '确认执行'}, {id: 'reject', label: '暂不执行'}, {id: 'allow_once', label: '宿主放行'}],
    actions: ['approve', 'reject', 'allow_once', 'deny_with_message'],
    ...overrides,
  };
}

test('business cards render bound metadata and custom options, isolated from host decisions', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  const decisions = [];
  const renderer = approvalsMod.createApprovalCardsRenderer({doc, i18n: i18nMod.createI18n(), onDecide: (...args) => decisions.push(args)});
  const ticket = businessTicket();
  renderer.render(stream, [ticket]);
  const card = stream.querySelector('.approval-card.is-business');
  assert.equal(card.dataset.ticketKind, 'business_action');
  assert.equal(card.querySelector('.approval-status-pill').textContent, '待授权');
  assert.equal(card.querySelector('.approval-title').textContent, ticket.title);
  assert.equal(card.querySelector('.approval-summary').textContent, ticket.summary);
  assert.deepEqual(card.querySelectorAll('.approval-business-binding-value').map(el => el.textContent), ['publish-42', '0', 'draft-17', 'aaaaaaaaaaaa…aaaaaaaaaaaa']);
  assert.equal(card.querySelectorAll('.approval-business-binding-value')[3].title, ticket.metadata.payload_sha256);
  assert.deepEqual(card.querySelectorAll('.approval-btn').map(el => el.textContent), ['确认执行', '暂不执行']);
  assert.equal(card.querySelector('.approval-deny-form'), null);
  card.querySelector('[data-decision="reject"]').dispatchEvent({type: 'click'});
  assert.deepEqual(decisions, [[ticket, 'reject', null]]);
  assert.equal(approvalsMod.hasTicketDetail(ticket), true);
  assert.equal(approvalsMod.isRemoteCappedPending({...ticket, actions: ['reject']}), false);
  assert.deepEqual(approvalsMod.resolveBusinessOptions({...ticket, actions: ['reject']}), [{id: 'reject', label: '暂不执行'}]);
  assert.deepEqual(approvalsMod.resolveBusinessOptions({...ticket, actions: undefined}), []);
  assert.deepEqual(approvalsMod.resolveBusinessOptions({...ticket, options: ['approve', {id: 'reject'}]}), [{id: 'reject', label: '暂不执行'}]);
  renderer.render(stream, [{...ticket, kind: 'command', channel: 'host', options: ['allow_once', 'deny_with_message'], detail: {command: 'echo ok'}}]);
  assert.deepEqual(stream.querySelectorAll('.approval-btn').map(el => el.dataset.decision), ['allow_once', 'deny_with_message']);
  renderer.render(stream, [{...ticket, kind: 'other'}]);
  assert.ok(stream.querySelector('.is-business'), 'business channel alone must classify business cards');
});

test('business button sends session and only binding tuple; undelivered response is not a host warning', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  for (const decision of ['approve', 'reject']) {
    const {doc, stream} = makeFakeDoc();
    const ticket = businessTicket();
    const requests = [];
    const ctrl = approvalsMod.createApprovals({document: doc, i18n: i18nMod.createI18n(), net: {
      async request(url, init) {
        requests.push({url, init});
        if (init.method === 'POST') return makeResponse(200, {ok: true, delivered: false});
        if (url.startsWith('/api/approvals?')) return makeResponse(200, {approvals: [ticket]});
        throw new Error(`unexpected request ${url}`);
      },
    }});
    await ctrl.selectSession(ticket.session_id);
    assert.equal(ctrl.hasPendingTickets(ticket.session_id), false, 'business authorization must not block composer');
    stream.querySelector(`[data-decision="${decision}"]`).dispatchEvent({type: 'click'});
    await new Promise(resolve => setImmediate(resolve));
    const post = requests.find(req => req.init.method === 'POST');
    assert.equal(post.url, '/api/approvals/apr_business/decide');
    assert.deepEqual(JSON.parse(post.init.body), {decision, session_id: ticket.session_id, metadata: {
      draft_id: 'draft-17', action_code: 'publish-42', revision: 0, payload_sha256: 'a'.repeat(64),
    }});
    assert.equal(requests.length, 2, 'business ticket needs no detail fetch');
    assert.doesNotMatch(stream.textContent, /未能送达宿主|未送达宿主/);
    assert.equal(ctrl.getSessionTickets(ticket.session_id)[0].state, decision === 'reject' ? 'denied' : 'approved');
    ctrl.dispose();
  }
});

test('terminal business cards show outcomes, bound action and decision identity without host delivery errors', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  const renderer = approvalsMod.createApprovalCardsRenderer({doc, i18n: i18nMod.createI18n()});
  for (const [state, decision, text] of [['approved', 'approve', '已授权执行'], ['denied', 'reject', '暂不执行']]) {
    renderer.render(stream, [businessTicket({state, decision, delivery: 'failed:host_offline', decided_by: {via: 'remote', device_id: 'device-42', at: 1700000100}})]);
    const card = stream.querySelector('.approval-card.is-terminal');
    assert.equal(card.querySelector('.approval-status-pill').textContent, text);
    assert.match(card.querySelector('.approval-resolution-line').textContent, /远程设备.*device-42.*\d{2}:\d{2}:\d{2}/);
    assert.match(card.querySelector('.approval-business-binding').textContent, /publish-42.*版本0.*draft-17/);
    assert.doesNotMatch(stream.textContent, /条命令|未送达宿主|未能送达宿主/);
  }
});

test('external confirmation keeps custom labels, styles and decisions without host detail or delivery alerts', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  const calls = [];
  const ticket = {
    id: 'apr_external', session_id: 'sess-external', channel: 'external', state: 'pending',
    title: '发送邮件', summary: '<script>不可执行</script>', metadata: {platform: 'PersonalAI', short_id: 'A123'},
    options: [
      {id: 'send_mail', label: '确认发送', style: 'primary'},
      {id: 'cancel_mail', label: '取消发送', style: 'danger-outline'},
      {id: 'deny_with_message', label: '直接拒绝', style: 'danger'},
      {id: 'later', label: '稍后处理', style: 'secondary'},
    ],
    actions: ['send_mail', 'cancel_mail', 'deny_with_message', 'later', 'send_mail', '', null],
  };
  const ctrl = approvalsMod.createApprovals({
    net: {async request(url, init) {
      calls.push({url, init});
      if (url.includes('?session_id=')) return makeResponse(200, {approvals: [ticket]});
      if (url.endsWith('/decide')) return makeResponse(200, {ok: true, delivered: false, ticket: {
        ...ticket, state: 'decided', decision: JSON.parse(init.body).decision, delivery: 'recorded',
        decided_by: {principal: 'owner', device_id: 'device-1', via: 'local'}, actions: [],
      }});
      throw Error('must not fetch external details');
    }},
    i18n: i18nMod.createI18n(), document: doc, setIntervalFn: () => 1, clearIntervalFn: () => {},
  });
  await ctrl.selectSession(ticket.session_id);
  assert.equal(calls.length, 1);
  assert.match(stream.textContent, /外部确认/);
  assert.match(stream.textContent, /PersonalAI.*A123/);
  const buttons = stream.querySelectorAll('.approval-btn');
  assert.deepEqual(buttons.map(b => b.textContent), ['确认发送', '取消发送', '直接拒绝', '稍后处理']);
  for (const [i, style] of ['is-primary', 'is-danger-outline', 'is-danger', 'is-secondary'].entries()) {
    assert.ok(buttons[i].classList.contains(style));
  }
  buttons[0].click();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.deepEqual(JSON.parse(calls[1].init.body), {decision: 'send_mail'});
  const terminal = stream.querySelector('[data-ticket-id="apr_external"]');
  assert.equal(terminal.dataset.state, 'decided');
  assert.match(terminal.textContent, /已处理 · 确认发送/);
  assert.match(terminal.textContent, /owner.*device-1/);
  assert.match(stream.querySelector('.approval-process-summary').textContent, /1 条已处理/);
  assert.doesNotMatch(stream.textContent, /未能送达宿主|未送达宿主|宿主连接已断开/);
  ctrl.dispose();
});

test('external actions bypass host caps, preserve order, and submit deny_with_message directly', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  const decisions = [];
  const ticket = {id: 'external-options-only', state: 'pending', options: [{id: 'deny_with_message', label: '取消'}], actions: ['deny_with_message']};
  assert.equal(approvalsMod.isExternalTicket(ticket), true);
  assert.equal(approvalsMod.isRemoteCappedPending(ticket), false);
  assert.deepEqual(approvalsMod.filterAllowedActions(['custom', 'custom', ' ', 1, 'deny'], ticket), ['custom', 'deny']);
  assert.deepEqual(approvalsMod.filterAllowedActions(['custom', 'deny']), ['deny']);
  const renderer = approvalsMod.createApprovalCardsRenderer({doc, i18n: i18nMod.createI18n(), onDecide: (...args) => decisions.push(args)});
  renderer.render(stream, [ticket]);
  stream.querySelector('.approval-btn').click();
  assert.deepEqual(decisions[0], [ticket, 'deny_with_message', null]);
  assert.equal(stream.querySelector('.approval-deny-form'), null);
  assert.equal(approvalsMod.outcomeKeyForTicket({state: 'decided'}), 'decided');
});

// Run storage assertions under the same isolated HOME/guard as the JS suite; never touch runtime data.
test('Schema V6 human ledger migrates V5, enforces provenance, persists idempotent ascending cursors', () => {
  const {spawnSync} = require('node:child_process');
  const python = [process.env.PYTHON, 'python3.13', 'python3.12', 'python3.11', 'python3'].filter(Boolean).find(candidate =>
    spawnSync(candidate, ['-B', '-c', 'import sqlite3; assert hasattr(sqlite3, "SQLITE_CORRUPT")'], {encoding: 'utf8'}).status === 0);
  assert.ok(python, 'a supported Python interpreter is required');
  const result = spawnSync(python, ['-B', '-c', String.raw`
import sys, tempfile, sqlite3
from pathlib import Path
sys.path.insert(0, 'scripts')
from tatai import storage
from tatai.storage.schema import MIGRATIONS
with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    assert storage.list_human_input_events(base, 's') == []
    assert not storage.db_exists(base)
    # An actual V5 database must acquire the V6 table on first writable access.
    with sqlite3.connect(storage.db_path(base)) as conn:
        for version, name, ddl in MIGRATIONS:
            if version <= 5:
                conn.executescript(ddl)
                conn.execute('INSERT INTO schema_migrations VALUES (?, ?, ?)', (version, name, 1))
        conn.execute('PRAGMA user_version=5')
    event = storage.record_human_input_event(base, session_id='s', request_id='r1', source='board', text='确认', principal='owner', event_ts=1700000000, turn_id='turn')
    assert event['event_id'] == 'hin_000000000001'
    assert event['timestamp'] == event['event_ts'] == 1700000000.0
    assert event['created_at'] == 1700000000.0
    assert event['created_at_iso'] == '2023-11-14T22:13:20+00:00'
    assert event['provenance_verified'] is True and event['input_kind'] == 'human'
    assert event['turn_id'] == 'turn'
    assert storage.record_human_input_event(base, session_id='s', request_id='r1', source='board', text='changed') == event
    other = storage.record_human_input_event(base, session_id='other', request_id='r2', source='desktop_native', text='other')
    last = storage.record_human_input_event(base, session_id='s', request_id='r3', source='board_desktop', text='取消')
    assert storage.list_human_input_events(base, 's') == [event, last]
    assert storage.list_human_input_events(base, 's', after_event_id=event['event_id']) == [last]
    for cursor in ('1', 'hin_1', other['event_id']):
        assert storage.list_human_input_events(base, 's', after_event_id=cursor) == []
    assert storage.list_human_input_events(base, 's', after_event_id='unknown') == []
    assert storage.list_human_input_events(base, 's', limit=1) == [event]
    for field, value in [('source', 'bridge_api'), ('text', ' '), ('request_id', ''), ('event_ts', float('nan')), ('event_ts', float('inf'))]:
        args = dict(session_id='s', request_id='bad', source='board', text='text')
        args[field] = value
        try:
            storage.record_human_input_event(base, **args)
        except ValueError:
            pass
        else:
            raise AssertionError(field)
    with storage.open_db(base, readonly=False) as conn:
        assert storage.read_schema_version(conn) == 6
        for field, value in [('source', 'bridge_api'), ('input_kind', 'system'), ('provenance_verified', 0)]:
            try:
                conn.execute('UPDATE human_input_events SET ' + field + '=? WHERE seq=1', (value,))
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError('missing CHECK: ' + field)
`], {cwd: ROOT, encoding: 'utf8'});
  assert.equal(result.status, 0, result.stderr || result.stdout);
});


test('external recorded optimistic response falls back to decided without a host warning', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  const ticket = {id: 'external-fallback', session_id: 'fallback', state: 'pending', channel: 'external',
    options: [{id: 'confirm', label: '确认'}, {id: 'cancel', label: '取消'}], actions: ['confirm', 'cancel']};
  const ctrl = approvalsMod.createApprovals({
    net: {async request(url) {
      return makeResponse(200, url.endsWith('/decide') ? {ok: true, delivered: false} : {approvals: [ticket]});
    }},
    document: doc, i18n: i18nMod.createI18n(), setIntervalFn: () => 1, clearIntervalFn: () => {},
  });
  await ctrl.selectSession('fallback');
  assert.ok(stream.querySelector('[data-decision="confirm"]').classList.contains('is-primary'));
  assert.ok(stream.querySelector('[data-decision="cancel"]').classList.contains('is-danger-outline'));
  await ctrl.decideTicket(ticket.id, 'cancel');
  assert.equal(stream.querySelector('[data-ticket-id="external-fallback"]').dataset.state, 'decided');
  assert.match(stream.textContent, /已处理 · 取消/);
  assert.doesNotMatch(stream.textContent, /未送达宿主|未能送达宿主|宿主连接已断开/);
  ctrl.dispose();
});

test('business card renders metadata.preview with anti-XSS, strict URL protocol filtering, max 10 items, folded tech details, and paired options', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  const renderer = approvalsMod.createApprovalCardsRenderer({doc, i18n: i18nMod.createI18n()});

  const manyItems = Array.from({length: 13}, (_, idx) => ({
    label: `字段${idx + 1}`,
    value: idx === 0 ? '<img src=x onerror=alert(1)>变更值' : `值${idx + 1}`,
  }));
  const ticket = businessTicket({
    title: '向项目群发送周报',
    summary: 'fallback summary should not override preview',
    metadata: {
      action_code: 'A1',
      revision: 1,
      draft_id: 'draft-preview-1',
      payload_sha256: 'd'.repeat(64),
      preview: {
        action_label: '发送飞书消息',
        target: '研发周报群 <script>alert(1)</script>',
        message_text: '第一行：本周进展\n第二行：<b>下周计划</b>',
        items: manyItems,
        url: 'https://example.com/docs/report?id=42',
        url_label: '查看草稿原文',
        risk_note: '确认后将立即发送给群内 28 名成员',
      },
    },
    options: [
      {id: 'approve', label: '确认发送', style: 'primary'},
      {id: 'reject', label: '暂不发送', style: 'secondary'},
    ],
    actions: ['approve', 'reject'],
  });

  renderer.render(stream, [ticket]);
  const card = stream.querySelector('.approval-card.is-business.is-pending');
  assert.ok(card);
  assert.equal(card.querySelector('.approval-preview-action-badge').textContent, '发送飞书消息');
  assert.equal(card.querySelector('.approval-preview-target').textContent, '研发周报群 <script>alert(1)</script>');
  const quote = card.querySelector('blockquote.approval-preview-quote');
  assert.ok(quote);
  assert.equal(quote.textContent, '第一行：本周进展\n第二行：<b>下周计划</b>');
  assert.equal(card.querySelector('script'), null, 'XSS payload must never become an element');
  assert.equal(card.querySelector('img'), null, 'XSS img payload must never become an element');

  const items = card.querySelectorAll('.approval-preview-item');
  assert.equal(items.length, 10, 'preview.items must be capped at 10 entries');
  assert.equal(items[0].querySelector('.approval-preview-item-label').textContent, '字段1');
  assert.equal(items[0].querySelector('.approval-preview-item-value').textContent, '<img src=x onerror=alert(1)>变更值');

  const link = card.querySelector('a.approval-preview-link');
  assert.ok(link);
  assert.equal(link.href, 'https://example.com/docs/report?id=42');
  assert.equal(link.getAttribute('target'), '_blank');
  assert.equal(link.getAttribute('rel'), 'noopener noreferrer');
  assert.equal(link.textContent, '查看草稿原文');

  assert.equal(card.querySelector('.approval-preview-risk').textContent, '确认后将立即发送给群内 28 名成员');
  assert.equal(card.querySelector('.approval-summary'), null, 'preview takes precedence over raw summary');

  // Technical binding fields are collapsed inside details.approval-tech-details by default
  const tech = card.querySelector('details.approval-tech-details');
  assert.ok(tech);
  assert.equal(tech.open, false, 'technical details must be collapsed by default');
  assert.equal(tech.querySelector('summary').textContent, '技术详情（#A1-v1）');
  assert.ok(tech.querySelector('.approval-business-binding'));

  // Action buttons respect option label & style
  const buttons = card.querySelectorAll('.approval-card-actions .approval-btn');
  assert.deepEqual(buttons.map(b => b.textContent), ['确认发送', '暂不发送']);
  assert.ok(buttons[0].classList.contains('is-primary'));
  assert.ok(buttons[1].classList.contains('is-secondary'));

  // Illegal URL protocols must be strictly blocked; default url_label falls back to 查看详情
  for (const badUrl of ['javascript:alert(1)', 'data:text/html,<script>alert(1)</script>', 'vbscript:msgbox(1)', 'file:///etc/passwd', '//evil.example/x']) {
    renderer.render(stream, [businessTicket({
      metadata: {...ticket.metadata, preview: {action_label: '链接测试', url: badUrl, url_label: '点我'}},
    })]);
    assert.equal(stream.querySelector('a.approval-preview-link'), null, `must reject unsafe URL protocol: ${badUrl}`);
  }
  renderer.render(stream, [businessTicket({
    metadata: {...ticket.metadata, preview: {action_label: '链接测试', url: 'http://example.org/a'}},
  })]);
  const defaultLink = stream.querySelector('a.approval-preview-link');
  assert.ok(defaultLink);
  assert.equal(defaultLink.textContent, '查看详情');
  assert.equal(defaultLink.href, 'http://example.org/a');

  // Without metadata.preview, summary renders as pre-wrap paragraph and tech details still fold by default
  renderer.render(stream, [businessTicket({summary: '第一行摘要\n第二行摘要'})]);
  assert.equal(stream.querySelector('.approval-summary').textContent, '第一行摘要\n第二行摘要');
  assert.equal(stream.querySelector('details.approval-tech-details').open, false);
  const cssSrc = fs.readFileSync(path.join(ROOT, 'web/src/styles/approvals.css'), 'utf8');
  assert.match(cssSrc, /\.approval-preview-quote\{[^}]*white-space:pre-wrap/);
  assert.match(cssSrc, /\.approval-summary\{[^}]*white-space:pre-wrap/);
});

test('terminal business cards show feishu/system sync sources cleanly and remove action buttons immediately', async () => {
  const {approvalsMod, i18nMod} = await loadModules();
  const {doc, stream} = makeFakeDoc();
  let currentTickets = [businessTicket({
    metadata: {
      action_code: 'A1', revision: 1, draft_id: 'draft-sync-ui', payload_sha256: 'e'.repeat(64),
      preview: {action_label: '发送邮件', target: '合作方', message_text: '请查收附件'},
    },
  })];
  const ctrl = approvalsMod.createApprovals({
    document: doc,
    i18n: i18nMod.createI18n(),
    net: {
      async request(url) {
        if (url.startsWith('/api/approvals?')) return makeResponse(200, {approvals: currentTickets, count: currentTickets.length});
        throw new Error(`unexpected request ${url}`);
      },
    },
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });

  await ctrl.selectSession(currentTickets[0].session_id, {session_id: currentTickets[0].session_id, status: 'running', pending_approvals: 1});
  assert.equal(stream.querySelectorAll('.approval-card.is-pending .approval-btn').length, 2);

  // External sync via Feishu transitions ticket to approved -> buttons removed, folded strip shows 经飞书确认
  currentTickets = [{
    ...currentTickets[0],
    state: 'approved',
    decision: 'approve',
    actions: [],
    decided_by: {via: 'feishu', principal: 'ou_feishu_user', at: 1700000200},
  }];
  await ctrl.syncSession({session_id: currentTickets[0].session_id, status: 'running', pending_approvals: 0}, {hadEvent: true});
  assert.equal(stream.querySelectorAll('.approval-btn').length, 0, 'terminal card must remove all action buttons');
  const feishuTerminal = stream.querySelector('details.approval-card.is-terminal');
  assert.ok(feishuTerminal);
  assert.match(feishuTerminal.querySelector('.approval-via-pill').textContent, /经飞书确认.*ou_feishu_user/);
  assert.equal(feishuTerminal.querySelector('details.approval-tech-details').open, false);

  // External sync via system cancel -> folded strip shows 经系统同步 and state_reason
  currentTickets = [{
    ...currentTickets[0],
    state: 'cancelled',
    decision: null,
    state_reason: '外部草稿已撤回',
    actions: [],
    decided_by: {via: 'system', principal: 'sync_daemon', at: 1700000300},
  }];
  await ctrl.refreshSessionApprovals(currentTickets[0].session_id, {force: true});
  assert.equal(stream.querySelectorAll('.approval-btn').length, 0);
  const sysTerminal = stream.querySelector('details.approval-card.is-terminal');
  assert.match(sysTerminal.querySelector('.approval-via-pill').textContent, /经系统同步.*sync_daemon/);
  assert.match(sysTerminal.textContent, /外部草稿已撤回/);
  ctrl.dispose();
});
