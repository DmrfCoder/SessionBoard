// Multi-computer frontend tests: local peer manager, remote warm pool, switcher UI,
// zero-reload snapshot switching, and strict CSP/transport boundary checks.

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

import { createLocalComputerManager } from '../web/src/computers/local-manager.js';
import { mountComputerSwitcher } from '../web/src/computers/switcher.js';
import { createComputerPool } from '../web/src/remote/computer-pool.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

function makeMiniNode(tag, doc) {
  const attrs = new Map();
  const listeners = new Map();
  const classes = new Set();
  const node = {
    tagName: tag.toUpperCase(),
    nodeType: 1,
    children: [],
    parentNode: null,
    dataset: {},
    style: {},
    hidden: false,
    disabled: false,
    value: '',
    textContent: '',
    innerHTML: '',
    id: '',
    get className() {
      return [...classes].join(' ');
    },
    set className(v) {
      classes.clear();
      String(v || '').split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
    },
    classList: {
      add(...cs) { cs.forEach((c) => classes.add(c)); },
      remove(...cs) { cs.forEach((c) => classes.delete(c)); },
      contains(c) { return classes.has(c); },
      toggle(c, force) {
        const next = force === undefined ? !classes.has(c) : Boolean(force);
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
    },
    setAttribute(k, v) {
      attrs.set(k, String(v));
      if (k === 'id') node.id = String(v);
      if (k === 'class') node.className = String(v);
    },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = listeners.get(type);
      if (!arr) return;
      const i = arr.indexOf(fn);
      if (i >= 0) arr.splice(i, 1);
    },
    dispatchEvent(ev) {
      const e = {
        target: node,
        currentTarget: node,
        preventDefault() {},
        stopPropagation() {},
        ...ev,
      };
      for (const fn of [...(listeners.get(e.type) || [])]) fn(e);
    },
    click() {
      node.dispatchEvent({ type: 'click', target: node });
    },
    focus() { node._focused = (node._focused || 0) + 1; },
    select() { node._selected = (node._selected || 0) + 1; },
    append(...items) {
      for (const item of items) {
        if (!item) continue;
        if (item.parentNode) item.remove();
        item.parentNode = node;
        node.children.push(item);
      }
    },
    prepend(...items) {
      for (const item of [...items].reverse()) {
        if (!item) continue;
        if (item.parentNode) item.remove();
        item.parentNode = node;
        node.children.unshift(item);
      }
    },
    replaceChildren(...items) {
      for (const c of node.children) c.parentNode = null;
      node.children = [];
      node.append(...items);
    },
    replaceWith(other) {
      if (!node.parentNode) return;
      const p = node.parentNode;
      const idx = p.children.indexOf(node);
      if (idx >= 0) {
        node.parentNode = null;
        other.parentNode = p;
        p.children[idx] = other;
      }
    },
    remove() {
      if (!node.parentNode) return;
      const arr = node.parentNode.children;
      const idx = arr.indexOf(node);
      if (idx >= 0) arr.splice(idx, 1);
      node.parentNode = null;
    },
    getBoundingClientRect() {
      return { top: 40, left: 12, bottom: 76, right: 340, width: 328, height: 36 };
    },
    querySelector(sel) { return queryAll(node, sel)[0] || null; },
    querySelectorAll(sel) { return queryAll(node, sel); },
  };
  return node;
}

function matchesSimple(el, sel) {
  if (!el || el.nodeType !== 1) return false;
  if (sel.startsWith('#')) return el.id === sel.slice(1);
  if (sel.startsWith('.')) return sel.slice(1).split('.').every((c) => el.classList.contains(c));
  if (sel.includes('.')) {
    const [tag, cls] = sel.split('.');
    return el.tagName.toLowerCase() === tag.toLowerCase() && el.classList.contains(cls);
  }
  return el.tagName.toLowerCase() === sel.toLowerCase();
}

function queryAll(root, sel) {
  const parts = sel.trim().split(/\s+/);
  const out = [];
  function walk(n, depth) {
    for (const ch of n.children || []) {
      if (ch.nodeType !== 1) continue;
      if (matchesSimple(ch, parts[depth])) {
        if (depth === parts.length - 1) out.push(ch);
        else walk(ch, depth + 1);
      }
      walk(ch, depth);
    }
  }
  walk(root, 0);
  return out;
}

function makeMiniDom() {
  const doc = {
    createElement(tag) { return makeMiniNode(tag, doc); },
    createTextNode(text) { return { nodeType: 3, textContent: String(text), remove() {} }; },
    body: null,
    getElementById(id) { return queryAll(doc.body, `#${id}`)[0] || null; },
    querySelector(sel) { return queryAll(doc.body, sel)[0] || null; },
    querySelectorAll(sel) { return queryAll(doc.body, sel); },
  };
  doc.body = makeMiniNode('body', doc);
  const slot = makeMiniNode('div', doc);
  slot.id = 'computer-switcher-slot';
  const detail = makeMiniNode('section', doc);
  detail.className = 'detail';
  doc.body.append(slot, detail);

  const winListeners = new Map();
  const win = {
    innerWidth: 1280,
    setTimeout: (fn) => { fn(); return 1; },
    clearTimeout: () => {},
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = winListeners.get(type);
      if (!arr) return;
      const idx = arr.indexOf(fn);
      if (idx >= 0) arr.splice(idx, 1);
    },
    dispatchKey(opts) {
      const e = { preventDefault() {}, stopPropagation() {}, target: doc.body, ...opts };
      for (const fn of [...(winListeners.get('keydown') || [])]) fn(e);
    },
  };
  return { doc, win, slot, detail };
}

test('createLocalComputerManager switches transports via /api/peers/<id>, binds, renames, and removes cleanly', async () => {
  const stored = new Map();
  const storage = {
    getItem: (k) => (stored.has(k) ? stored.get(k) : null),
    setItem: (k, v) => stored.set(k, String(v)),
    removeItem: (k) => stored.delete(k),
  };

  let peers = [
    { id: 'peer-office-id', name: '公司 Mac', agentName: 'Office Mac', alias: '公司 Mac', slug: 'office', state: 'connected', totalCount: 3, runningCount: 1, unreadCount: 1, pendingCount: 0 },
  ];
  const fetchLog = [];
  const directFetch = async (url, init = {}) => {
    fetchLog.push({ url, method: init.method || 'GET', body: init.body });
    if (url === '/api/peers') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          local: { id: 'local', name: '家里 Mac', state: 'connected', totalCount: 2, runningCount: 0, unreadCount: 0, pendingCount: 0 },
          peers,
          default_relay_url: 'https://jofun.net/tower',
        }),
      };
    }
    if (url === '/api/peers/bind') {
      const req = JSON.parse(init.body);
      const added = { id: 'peer-studio-id', name: req.alias || 'Studio', agentName: 'Studio', alias: req.alias || '', slug: req.slug, state: 'connecting', totalCount: 0, runningCount: 0, unreadCount: 0, pendingCount: 0 };
      peers = [...peers, added];
      return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true, peer: added, peers }) };
    }
    if (url.endsWith('/rename')) {
      const req = JSON.parse(init.body);
      peers = peers.map((p) => (url.includes(p.id) ? { ...p, alias: req.alias, name: req.alias || p.agentName } : p));
      return { ok: true, status: 200, json: async () => ({ ok: true, peers }) };
    }
    if (url.endsWith('/remove')) {
      peers = peers.filter((p) => !url.includes(p.id));
      return { ok: true, status: 200, json: async () => ({ ok: true, peers }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  };

  const localTransport = { kind: 'local-direct', request: async () => ({ ok: true }) };
  let activeTransport = localTransport;
  const net = {
    isRelay: false,
    use(tr) { activeTransport = tr; },
  };
  const switches = [];

  const mgr = createLocalComputerManager({ directFetch, localTransport, net, storage });
  mgr.subscribeSwitch((detail) => switches.push(detail));
  await mgr.refreshPeers({ restoreSaved: true });

  assert.equal(mgr.list().length, 2);
  assert.equal(mgr.activeId(), 'local');
  assert.equal(mgr.isActiveRemote(), false);

  // Switch to remote peer
  await mgr.switchTo('peer-office-id');
  assert.equal(mgr.activeId(), 'peer-office-id');
  assert.equal(mgr.isActiveRemote(), true);
  assert.equal(net.isRelay, true);
  assert.notEqual(activeTransport, localTransport);
  assert.equal(switches.length, 1);
  assert.equal(switches[0].prevId, 'local');
  assert.equal(switches[0].id, 'peer-office-id');
  assert.equal(stored.get('tatai.local.activeComputer'), 'peer-office-id');

  // Bind another peer auto-switches to it
  const bound = await mgr.bind({ slug: 'studio', pin: '123456', alias: '工作室' });
  assert.equal(bound.id, 'peer-studio-id');
  assert.equal(mgr.activeId(), 'peer-studio-id');
  assert.equal(switches.length, 2);

  // Rename updates display name
  await mgr.rename('peer-studio-id', '影音工作室');
  assert.equal(mgr.active().name, '影音工作室');

  // Removing active peer falls back cleanly to local
  await mgr.remove('peer-studio-id');
  assert.equal(mgr.activeId(), 'local');
  assert.equal(mgr.isActiveRemote(), false);
  assert.equal(activeTransport, localTransport);

  // Report live active metrics
  mgr.reportActiveMetrics({ total: 5, running: 2, unread: 1, pending: 1 });
  assert.equal(mgr.active().runningCount, 2);
  assert.equal(mgr.active().pendingCount, 1);
  mgr.dispose();
});

test('createComputerPool manages warm multi-computer switching, aliases, URL sync, and graceful removal', async () => {
  const ls = new Map();
  const historyUrls = [];
  const win = {
    localStorage: {
      getItem: (k) => (ls.has(k) ? ls.get(k) : null),
      setItem: (k, v) => ls.set(k, String(v)),
      removeItem: (k) => ls.delete(k),
    },
    location: { pathname: '/tower/home-mac/' },
    history: {
      state: null,
      replaceState(_st, _t, url) { historyUrls.push(url); win.location.pathname = url; },
    },
  };

  function makeFakeConn(name) {
    const subs = new Set();
    return {
      status: { state: 'connected', reason: null, agentName: name },
      startedWith: null,
      stopped: false,
      nudged: 0,
      start(id) { this.startedWith = id; },
      stop() { this.stopped = true; },
      nudge() { this.nudged++; },
      subscribe(fn) { subs.add(fn); return () => subs.delete(fn); },
    };
  }

  const primaryConn = makeFakeConn('Home Mac');
  const primaryTr = { name: 'primary', dispose() {} };
  const usedTransports = [];
  const net = { use(tr) { usedTransports.push(tr); } };
  const deletedKeys = [];
  const keys = {
    delete: async (id) => { deletedKeys.push(id); },
  };
  let activeConnUpdates = 0;
  let emptyCalled = 0;

  const pool = createComputerPool({
    endpoint: 'wss://jofun.net/tower/v1/client',
    keys,
    doc: { querySelector: () => null },
    win,
    relayBase: '/tower',
    primaryConnection: primaryConn,
    primaryTransport: primaryTr,
    net,
    onActiveConnectionChange: () => { activeConnUpdates++; },
    onEmpty: () => { emptyCalled++; },
  });

  const kp = await globalThis.crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, false, ['sign', 'verify']);
  const pub65 = new Uint8Array(65);
  pub65[0] = 0x04;
  const recA = { agentId: 'agent-A', agentName: 'Home Mac', slug: 'home-mac', pairedAt: 100 };
  const recB = { agentId: 'agent-B', agentName: 'Work Mac', slug: 'work-mac', pairedAt: 200 };
  const validA = { ...recA, agentPublic: pub65, devicePublic: pub65, devicePrivateKey: kp.privateKey };
  const validB = { ...recB, agentPublic: pub65, devicePublic: pub65, devicePrivateKey: kp.privateKey };

  const switchEvents = [];
  pool.subscribeSwitch((d) => switchEvents.push(d));

  // Stub RelayConnection start on non-primary by passing only validA first, then checking single + switch via second
  // Note: for validB, RelayConnection constructor runs without connecting until start() triggers WS,
  // so provide a no-op WebSocket on globalThis for safe isolation.
  const origWS = globalThis.WebSocket;
  globalThis.WebSocket = class FakeWS {
    constructor() { this.readyState = 0; }
    close() { this.readyState = 3; }
    addEventListener() {}
  };
  try {
    pool.init(validA, [validA, validB]);
    assert.equal(pool.list().length, 2);
    assert.equal(pool.activeId(), 'agent-A');
    assert.equal(activeConnUpdates, 1);

    // Rename B and persist alias
    await pool.rename('agent-B', '公司主力');
    assert.equal(pool.list().find((x) => x.id === 'agent-B').name, '公司主力');

    // Switch zero-reload from A -> B
    await pool.switchTo('agent-B');
    assert.equal(pool.activeId(), 'agent-B');
    assert.equal(switchEvents.length, 1);
    assert.equal(switchEvents[0].prevId, 'agent-A');
    assert.equal(switchEvents[0].id, 'agent-B');
    assert.equal(historyUrls[historyUrls.length - 1], '/tower/work-mac/');

    // Remove active B auto-switches back to A
    await pool.remove('agent-B');
    assert.equal(pool.activeId(), 'agent-A');
    assert.deepEqual(deletedKeys, ['agent-B']);
    assert.equal(emptyCalled, 0);

    // Remove last remaining A triggers onEmpty
    await pool.remove('agent-A');
    assert.equal(pool.activeId(), null);
    assert.equal(emptyCalled, 1);
  } finally {
    globalThis.WebSocket = origWS;
    pool.dispose();
  }
});

test('mountComputerSwitcher renders trigger, popover, rename, 2-step unbind, bind modal, offline banner, and shortcuts', async () => {
  const { doc, win, detail } = makeMiniDom();
  let items = [
    { id: 'local', kind: 'local', name: '家里 Mac', agentName: '家里 Mac', alias: '', slug: 'home', state: 'connected', totalCount: 2, runningCount: 0, unreadCount: 0, pendingCount: 0 },
    { id: 'peer-2', kind: 'remote', name: '公司 Mac', agentName: 'Work Mac', alias: '公司 Mac', slug: 'work', state: 'connected', totalCount: 4, runningCount: 2, unreadCount: 1, pendingCount: 0 },
  ];
  let activeId = 'local';
  const subs = new Set();
  const notify = () => subs.forEach((fn) => fn(items, activeId));
  const calls = { switched: [], renamed: [], removed: [], bound: [], reconnected: [] };

  const manager = {
    mode: 'local',
    canCustomizeRelay: true,
    defaultRelayUrl: () => 'https://jofun.net/tower',
    list: () => items,
    active: () => items.find((x) => x.id === activeId) || items[0],
    activeId: () => activeId,
    subscribe: (fn) => { subs.add(fn); return () => subs.delete(fn); },
    async switchTo(id) {
      activeId = id;
      calls.switched.push(id);
      notify();
      return manager.active();
    },
    async rename(id, alias) {
      calls.renamed.push({ id, alias });
      items = items.map((x) => (x.id === id ? { ...x, alias, name: alias || x.agentName } : x));
      notify();
    },
    async remove(id) {
      calls.removed.push(id);
      items = items.filter((x) => x.id !== id);
      if (activeId === id) activeId = 'local';
      notify();
    },
    async bind(payload) {
      calls.bound.push(payload);
      const added = { id: 'peer-3', kind: 'remote', name: payload.alias || payload.slug, agentName: payload.slug, alias: payload.alias || '', slug: payload.slug, state: 'connected', totalCount: 0, runningCount: 0, unreadCount: 0, pendingCount: 0 };
      items = [...items, added];
      activeId = added.id;
      notify();
      return added;
    },
    reconnect(id) { calls.reconnected.push(id); },
  };

  const ui = mountComputerSwitcher({ manager, doc, win });
  const tabs = doc.querySelectorAll('.computer-tab');
  assert.equal(tabs.length, 2, 'all computers must render inline horizontally for one-click switching');
  assert.equal(tabs[0].getAttribute('aria-selected'), 'true');
  assert.equal(tabs[1].getAttribute('aria-selected'), 'false');
  assert.ok(tabs[1].querySelector('.computer-tab-badge.is-running'), 'running badge should render directly on peer tab');

  // Direct one-click switching on horizontal tab without opening any dropdown
  tabs[1].click();
  assert.deepEqual(calls.switched, ['peer-2']);
  assert.equal(activeId, 'peer-2');
  assert.equal(doc.getElementById('computer-popover'), null, 'direct tab switch must not open dropdown popover');

  // Switch back to 1st computer with one click
  doc.querySelectorAll('.computer-tab')[0].click();
  assert.equal(activeId, 'local');

  const trigger = doc.getElementById('computer-switcher-btn');
  assert.ok(trigger, 'manage menu button must render in #computer-switcher-slot');

  // Keyboard ⌘⇧M opens management popover
  win.dispatchKey({ key: 'm', metaKey: true, shiftKey: true });
  assert.ok(doc.getElementById('computer-popover'), '⌘⇧M should open popover');

  // Keyboard ⌥2 switches directly to 2nd computer
  win.dispatchKey({ code: 'Digit2', altKey: true });
  assert.equal(activeId, 'peer-2');

  // Quick "+" button opens bind modal directly
  const quickAdd = doc.getElementById('computer-quick-add');
  assert.ok(quickAdd, 'quick bind button should render in horizontal strip');
  quickAdd.click();
  assert.ok(doc.getElementById('computer-bind-backdrop'), 'quick add button opens bind modal directly');
  ui.closeBindModal();

  // Offline banner renders when active remote peer goes offline
  items = items.map((x) => (x.id === 'peer-2' ? { ...x, state: 'offline', reason: 'offline' } : x));
  notify();
  const banner = detail.querySelector('#computer-status-banner');
  assert.ok(banner, 'non-blocking offline status banner should appear inside section.detail');
  const retryBtn = banner.querySelectorAll('button')[0];
  retryBtn.click();
  assert.deepEqual(calls.reconnected, ['peer-2']);

  // Open Bind Modal & test advanced relay toggle (also guards against TDZ regressions!) + validation + submit
  ui.openBindModal();
  const modal = doc.getElementById('computer-bind-backdrop');
  assert.ok(modal, 'bind modal should open');
  const advToggle = modal.querySelector('.computer-advanced-toggle');
  assert.ok(advToggle, 'advanced relay toggle should render in local mode');
  advToggle.click();

  const slugInput = doc.getElementById('bind-computer-slug');
  const pinInput = doc.getElementById('bind-computer-pin');
  const aliasInput = doc.getElementById('bind-computer-alias');
  const form = modal.querySelector('form');

  // Short PIN should show validation error, not submit
  slugInput.dispatchEvent({ type: 'input', target: { value: 'https://jofun.net/tower/studio-mac' } });
  pinInput.dispatchEvent({ type: 'input', target: { value: '123' } });
  form.dispatchEvent({ type: 'submit' });
  assert.equal(calls.bound.length, 0);
  assert.equal(modal.querySelector('.computer-bind-error').hidden, false);

  // Valid 6-digit PIN submits cleanly
  pinInput.dispatchEvent({ type: 'input', target: { value: '654321' } });
  aliasInput.dispatchEvent({ type: 'input', target: { value: '录音棚 Mac' } });
  await form.dispatchEvent({ type: 'submit' });
  await Promise.resolve();
  assert.equal(calls.bound.length, 1);
  assert.equal(calls.bound[0].slug, 'https://jofun.net/tower/studio-mac');
  assert.equal(calls.bound[0].pin, '654321');
  assert.equal(calls.bound[0].alias, '录音棚 Mac');

  ui.dispose();
});

test('legacy computer-switch.js isolates per-computer snapshots and cache scopes with zero bleed', () => {
  const src = fs.readFileSync(path.join(ROOT, 'web/src/legacy/computer-switch.js'), 'utf8');
  let activeCompId = 'local';
  const savedDrafts = [];
  const listEl = { scrollTop: 120, replaceChildren(el) { this._children = [el]; } };
  const msgEl = { replaceChildren(el) { this._children = [el]; } };
  const shellEl = { classList: { add() {}, remove() {} } };
  const connEl = { textContent: '', className: '' };
  let renderCount = 0;
  let refreshCount = 0;
  let selectedCalls = [];

  const scope = {
    Map, Array, Date, Promise,
    setTimeout: () => 1,
    clearTimeout: () => {},
    matchMedia: () => ({ matches: true }),
    document: { createElement: () => ({ className: '', append() {} }) },
    $: (id) => ({ shell: shellEl, connection: connEl, 'task-search': { value: '' }, 'task-search-clear': { hidden: true }, prompt: { value: '草稿 A' } }[id] || null),
    Tatai: {
      computers: {
        activeId: () => activeCompId,
        subscribeSwitch(fn) { scope._onSwitch = fn; },
        reportActiveMetrics() {},
      },
    },
    tasks: [{ session_id: 'sid-a1', title: '本机会话 A1', status: 'completed' }],
    selected: 'sid-a1',
    hostFilter: 'codex',
    statusFilter: 'all',
    showArchived: false,
    taskSearchQuery: 'A1',
    antigravityStatus: { connected: true },
    modelCatalog: [{ id: 'gpt-5' }],
    list: listEl,
    messages: msgEl,
    promptDrafts: { save(sid, val) { savedDrafts.push({ sid, val, scope: scope.activeComputerScope() }); } },
    pollTimer: null,
    kickTimer: null,
    eventSource: { close() {} },
    liveEvents: true,
    messagesAbort: { abort() {} },
    messagesBusy: null,
    messagesAgain: false,
    refreshBusy: null,
    refreshAgain: false,
    syncFailed: false,
    staleSince: 0,
    shownStamp: 'x',
    lastSelectedSyncSig: 'sig',
    lastSelectedRunning: true,
    selectionGeneration: 1,
    messageNodes: new Map([['k', 'v']]),
    sessionNodeCaches: new Map([['sid-a1', {}]]),
    confirmationBySession: new Map(),
    optimisticBySession: new Map(),
    readingIds: new Set(),
    listSignature: 'sig-a',
    empty: (t) => ({ text: t }),
    renderList: () => { renderCount++; },
    select: (sid) => { scope.selected = sid; selectedCalls.push(sid); },
    connectEvents: () => {},
    schedulePoll: () => {},
    refresh: async () => { refreshCount++; },
    loadModels: () => {},
    loadUsageLimits: () => {},
    loadClaudeUsage: () => {},
    loadAntigravityUsage: () => {},
  };

  vm.createContext(scope);
  vm.runInContext(src, scope);

  assert.equal(scope.activeComputerScope(), '');
  activeCompId = 'peer-B';
  assert.equal(scope.activeComputerScope(), 'pc:peer-B:');

  // Switch local -> peer-B (first visit: snapshot A saved, caches cleared, skeleton shown)
  scope._onSwitch({ id: 'peer-B', prevId: 'local', next: { id: 'peer-B', name: '副机 B' } });
  assert.equal(scope.messageNodes.size, 0, 'message DOM nodes from Computer A must be cleared');
  assert.equal(scope.sessionNodeCaches.size, 0, 'session node caches from Computer A must be cleared');
  assert.equal(scope.tasks.length, 0);
  assert.equal(listEl._children[0].className, 'computer-skeleton-list');
  assert.equal(refreshCount, 1);

  // Simulate Computer B tasks loaded, then switch back peer-B -> local
  scope.tasks = [{ session_id: 'sid-b1', title: '副机会话 B1', status: 'running' }];
  scope.selected = 'sid-b1';
  activeCompId = 'local';
  scope._onSwitch({ id: 'local', prevId: 'peer-B', next: { id: 'local', name: '本机' } });

  // Instant restoration of Computer A snapshot!
  assert.equal(scope.tasks.length, 1);
  assert.equal(scope.tasks[0].session_id, 'sid-a1');
  assert.equal(scope.hostFilter, 'codex');
  assert.equal(scope.taskSearchQuery, 'A1');
  assert.equal(listEl.scrollTop, 120);
  assert.equal(selectedCalls[selectedCalls.length - 1], 'sid-a1');
  assert.ok(renderCount >= 1);
});

test('web/src/computers/* preserves direct-only local security boundary (zero relay or WebSocket symbols)', () => {
  const dir = path.join(ROOT, 'web/src/computers');
  for (const name of fs.readdirSync(dir)) {
    if (!name.endsWith('.js')) continue;
    const raw = fs.readFileSync(path.join(dir, name), 'utf8');
    for (const forbidden of ['RelayClient', 'RelayConnection', '/v1/client', 'createRelayTransport', 'new WebSocket', 'PairingFlow']) {
      assert.ok(!raw.includes(forbidden), `${name} must never reference ${forbidden}`);
    }
    assert.doesNotMatch(raw, /\beval\s*\(|new\s+Function\s*\(/, `${name} must never use eval/Function`);
  }
});
