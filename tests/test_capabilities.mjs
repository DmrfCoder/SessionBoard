import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {createRequire} from 'node:module';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const {createCapabilities} = await import('../web/src/capabilities.js');
const {createHealth} = await import('../web/src/health/index.js');
const {createApprovals} = await import('../web/src/approvals/index.js');
const {createI18n} = await import('../web/src/i18n/index.js');
const {legacy} = require('./harness/frontend.cjs');

function makeNode(tag, id = '') {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  return {
    tagName: tag.toUpperCase(),
    id,
    children: [],
    dataset: {},
    style: {},
    textContent: '',
    innerHTML: '',
    get className() { return [...classes].join(' '); },
    set className(v) {
      classes.clear();
      String(v || '').split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
    },
    hidden: false,
    disabled: false,
    classList: {
      add: (...cs) => cs.forEach((c) => classes.add(c)),
      remove: (...cs) => cs.forEach((c) => classes.delete(c)),
      toggle: (c, on) => {
        const next = on === undefined ? !classes.has(c) : !!on;
        if (next) classes.add(c);
        else classes.delete(c);
        return next;
      },
      contains: (c) => classes.has(c),
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    append(...kids) { this.children.push(...kids); },
    prepend(...kids) { this.children.unshift(...kids); },
    replaceChildren(...kids) { this.children = kids; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    querySelector(sel) {
      for (const child of this.children) {
        if (!child || typeof child !== 'object') continue;
        if (sel.startsWith('.') && child.classList?.contains(sel.slice(1))) return child;
        if (child.tagName === 'A' && sel === 'a.task') return child;
        const found = child.querySelector?.(sel);
        if (found) return found;
      }
      return null;
    },
  };
}

test('capabilities detects SessionBoard vs Tatai backends and stops 404 polling cleanly', async () => {
  const caps = createCapabilities({isRelay: false});
  assert.deepEqual(caps.get(), {console: null, approvals: null, pin: null});

  // 1. Legacy SessionBoard backend: 404 on /api/admin/health and /api/permissions
  const calls = [];
  const legacyNet = {
    async request(url) {
      calls.push(url);
      return {ok: false, status: 404, text: async () => ''};
    },
  };
  const health = createHealth({net: legacyNet, capabilities: caps});
  await health.refreshSummary();
  assert.equal(caps.get().console, false);
  // Subsequent refreshSummary short-circuits without network request
  await health.refreshSummary();
  assert.equal(calls.filter((u) => u.startsWith('/api/admin/health')).length, 1);

  const approvals = createApprovals({net: legacyNet, i18n: createI18n(), capabilities: caps});
  await approvals.loadPermissions();
  assert.equal(caps.get().approvals, false);
  // syncSession on SessionBoard task skips /api/approvals fetch
  await approvals.syncSession({session_id: 's1', status: 'completed'});
  assert.equal(calls.some((u) => u.startsWith('/api/approvals')), false);

  // detectFromSessions marks pin=false when console=false and sessions lack pinned field
  caps.detectFromSessions([{session_id: 's1', provider: 'codex', title: 'Old board'}]);
  assert.equal(caps.get().pin, false);

  // 2. Tatai backend: 200 on /api/admin/health and /api/permissions
  const tataiCaps = createCapabilities({isRelay: false});
  const tataiNet = {
    async request(url) {
      if (url.startsWith('/api/admin/health')) {
        return {ok: true, status: 200, text: async () => JSON.stringify({overall_status: 'ok', issue_count: 0})};
      }
      if (url === '/api/permissions') {
        return {ok: true, status: 200, text: async () => JSON.stringify({configured: true, endpoints: {}})};
      }
      return {ok: true, status: 200, text: async () => '{}'};
    },
  };
  const tataiHealth = createHealth({net: tataiNet, capabilities: tataiCaps});
  await tataiHealth.refreshSummary();
  assert.equal(tataiCaps.get().console, true);
  assert.equal(tataiCaps.get().pin, true);
  const tataiApprovals = createApprovals({net: tataiNet, i18n: createI18n(), capabilities: tataiCaps});
  await tataiApprovals.loadPermissions();
  assert.equal(tataiCaps.get().approvals, true);
});

test('console-bindings, task-view, and task-list hide console-nav & pin buttons when capabilities are false', async () => {
  const els = new Map();
  const $ = (id) => {
    if (!els.has(id)) els.set(id, makeNode('div', id));
    return els.get(id);
  };
  const consoleNav = $('console-nav');
  consoleNav.hidden = true;
  const caps = createCapabilities({isRelay: false});
  const clearedIntervals = [];
  const doc = {
    createElement: (tag) => makeNode(tag),
    createTextNode: (t) => ({tagName: '#TEXT', textContent: String(t)}),
  };
  const task = {session_id: '11111111-1111-4111-8111-111111111111', provider: 'codex', title: 'SessionBoard Task', status: 'completed', updated_at: 1000};
  const scope = {
    Date, Math, Number, String, Array, Map, Set, Object, Intl, JSON, Promise,
    $: $,
    document: doc,
    list: $('list'),
    selected: task.session_id,
    draft: null,
    quote: null,
    tasks: [task],
    followup: null,
    busy: false,
    interruptBusy: false,
    interruptNotice: '',
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    modelCatalog: [],
    pendingPhotos: [],
    questionGroups: [],
    confirmationBySession: new Map(),
    optimisticBySession: new Map(),
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    localStorage: {getItem: () => null, setItem() {}},
    boardPath: (p) => p,
    localBoard: () => true,
    hostIcon: () => makeNode('span'),
    providerName: () => 'Codex',
    usageText: () => '',
    renderComposer() {},
    navigateToTask() {},
    matchMedia: () => ({matches: false}),
    setInterval: () => 42,
    clearInterval: (id) => clearedIntervals.push(id),
    Tatai: {
      capabilities: caps,
      net: {request: async () => ({ok: false, status: 404, text: async () => ''})},
      health: {
        async refreshSummary() {
          caps.set({console: false});
          return null;
        },
      },
      settings: {bindHooks() {}},
      onboarding: {bindHooks() {}, maybeAutoOpen() {}},
    },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('task-row.js', 'task-list.js', 'task-view.js', 'console-bindings.js'), scope);
  await new Promise((r) => setTimeout(r, 10));

  // Console nav remains hidden on SessionBoard backend
  assert.equal(consoleNav.hidden, true);

  // Detect from SessionBoard sessions -> pin becomes false, hiding #pin-task and omitting .row-pin
  caps.detectFromSessions([task]);
  scope.showTask();
  assert.equal($('pin-task').hidden, true);
  const wrap = scope.listRow(task);
  assert.equal(wrap.querySelector('.row-pin'), null);

  // When capabilities upgrade to Tatai backend -> console-nav & pin become visible
  caps.set({console: true, pin: true});
  assert.equal(consoleNav.hidden, false);
  scope.showTask();
  assert.equal($('pin-task').hidden, false);
  const wrapTatai = scope.listRow(task);
  assert.ok(wrapTatai.querySelector('.row-pin'));
});
