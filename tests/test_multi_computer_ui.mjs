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
import { createHealth } from '../web/src/health/index.js';
import { createComputerPool } from '../web/src/remote/computer-pool.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const normalizeStatusFilter = vm.runInNewContext(
  fs.readFileSync(path.join(ROOT, 'web/src/legacy/task-list.js'), 'utf8') + '\nnormalizeStatusFilter',
);

function backgroundExecutionSessions() {
  const watch = {status: 'completed', async_watches: [{status: 'active'}]};
  return [
    {...watch, unread: true, last_error: '本轮报错'},
    {handoff_report_pending: true},
    {worktree_deploy_running: true},
    {worktree_conflict_running: true},
    {worktree: {deploy_callback: {state: 'armed', batch_state: 'started'}}},
    {is_draft_creating: true},
    {async_watches: [{status: 'paused_error'}]},
    {...watch, needs_approval: true},
    {...watch, awaiting: 'question'},
    {...watch, board_archived: true},
  ].map((task, index) => ({session_id: 'background-' + index, status: 'completed', ...task}));
}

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
  const primaryTr = {
    name: 'primary',
    async request(url) {
      if (url === '/api/summary') return {ok: false, status: 404};
      assert.equal(url, '/api/sessions');
      return {ok: true, json: async () => ({sessions: backgroundExecutionSessions()})};
    },
    dispose() {},
  };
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

    await pool.syncBackgroundMetrics('agent-A', {afterCurrent: true});
    const background = pool.list().find((item) => item.id === 'agent-A');
    assert.equal(background.runningCount, 6);
    assert.equal(background.unreadCount, 1);
    assert.equal(background.pendingCount, 2);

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

test('discovered computers are ordered, open PIN unlock, then upgrade to a paired tab', async (t) => {
  const {doc, win} = makeMiniDom();
  const requests = [];
  const unlocks = [];
  const kp = await globalThis.crypto.subtle.generateKey({name: 'ECDSA', namedCurve: 'P-256'}, false, ['sign', 'verify']);
  const publicKey = new Uint8Array(65);
  publicKey[0] = 4;
  const keys = {agentPublic: publicKey, devicePublic: publicKey, devicePrivateKey: kp.privateKey};
  const work = {...keys, agentId: 'agent-work', agentName: 'Work Mac', slug: 'work-mac', pairedAt: 1000};
  const mini = {...keys, agentId: 'agent-mini', agentName: 'Mac mini', slug: 'jingang', pairedAt: 2000};
  const primaryConnection = {
    status: {state: 'connected'}, subscribe() {}, start() {}, stop() {},
  };
  const pool = createComputerPool({
    endpoint: 'wss://jofun.net/tower/v1/client',
    relayBase: '/tower',
    keys: {},
    doc,
    win,
    primaryConnection,
    primaryTransport: {
      request(path, options) {
        requests.push({path, method: options.method, body: JSON.parse(options.body)});
        return Promise.resolve({ok: true});
      },
      dispose() {},
    },
    net: {use() {}},
    async unlock(options) {
      unlocks.push({slug: options.slug, pin: options.pin, expectedAgentId: options.expectedAgentId});
      return mini;
    },
  });
  const origWS = globalThis.WebSocket;
  globalThis.WebSocket = class {
    addEventListener() {}
    close() {}
  };
  t.after(() => { pool.dispose(); globalThis.WebSocket = origWS; });
  const ui = mountComputerSwitcher({manager: pool, doc, win});
  t.after(() => ui.dispose());
  pool.init(work, [work]);
  const discovered = {
    agent_id: 'agent-mini', slug: 'jingang', alias: 'mac_mini', relay_url: 'https://jofun.net/tower',
    access_pin: 'not-for-display', device_private_pkcs8: 'not-for-display',
  };
  const prefs = {
    computer_order: ['agent-mini', 'agent-work'],
    computer_order_updated_at: 42,
    known_computers: [
      {agent_id: 'agent-work', slug: 'work-mac'},
      {agent_id: 'missing-slug'},
      {agent_id: 'other-relay', slug: 'other-mac', relay_url: 'https://other.example/tower'},
      discovered,
      {...discovered, alias: 'duplicate'},
    ],
  };
  assert.equal(pool.syncPreferences(prefs, 'agent-work'), true);
  assert.deepEqual(pool.list().map((item) => item.id), ['agent-mini', 'agent-work']);
  assert.equal(pool.syncPreferences(prefs, 'agent-work'), false);
  assert.equal(await pool.switchTo('agent-mini'), null);
  assert.equal(pool.transportFor('agent-mini'), null);
  const locked = doc.querySelectorAll('.computer-tab')[0];
  assert.equal(locked.querySelector('.computer-tab-unlock').textContent, '待解锁');
  assert.equal(locked.classList.contains('is-offline'), false);
  assert.match(locked.getAttribute('title'), /待解锁/);
  locked.click();
  assert.equal(pool.activeId(), 'agent-work');

  const modal = doc.getElementById('computer-bind-backdrop');
  assert.equal(doc.getElementById('bind-computer-slug').value, 'jingang');
  assert.equal(doc.getElementById('bind-computer-alias').value, 'mac_mini');
  const pin = doc.getElementById('bind-computer-pin');
  assert.equal(pin._focused, 1);
  assert.equal(pin.value, '');
  pin.dispatchEvent({type: 'input', target: {value: '135790'}});
  modal.querySelector('form').dispatchEvent({type: 'submit'});
  await new Promise((resolve) => setImmediate(resolve));

  assert.deepEqual(unlocks, [{slug: 'jingang', pin: '135790', expectedAgentId: 'agent-mini'}]);
  assert.equal(doc.getElementById('computer-bind-backdrop'), null);
  assert.equal(pool.activeId(), 'agent-mini');
  assert.deepEqual(pool.list().map((item) => item.kind), ['remote', 'remote']);
  assert.equal(doc.querySelector('.computer-tab-unlock'), null);
  assert.deepEqual(requests, [{
    path: '/api/ui-preferences', method: 'POST',
    body: {known_computers: [{
      agent_id: 'agent-mini', slug: 'jingang', alias: 'mac_mini', agent_name: 'Mac mini',
      relay_url: 'https://jofun.net/tower', paired_at: 2,
    }]},
  }]);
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
  const peerBadge = () => doc.querySelectorAll('.computer-tab')[1].querySelector('.computer-tab-badge');
  assert.equal(peerBadge().className, 'computer-tab-badge is-unread');
  assert.equal(peerBadge().getAttribute('title'), '1 个未读');

  items[1] = {...items[1], unreadCount: 0};
  notify();
  assert.equal(peerBadge().className, 'computer-tab-badge is-running');
  assert.equal(peerBadge().getAttribute('title'), '2 个运行中');

  items[1] = {...items[1], unreadCount: 1, pendingCount: 3};
  notify();
  assert.equal(peerBadge().className, 'computer-tab-badge is-pending');
  assert.equal(peerBadge().getAttribute('title'), '3 个待处理');

  // Direct one-click switching on horizontal tab without opening any dropdown or jarring toast
  doc.querySelectorAll('.computer-tab')[1].click();
  assert.deepEqual(calls.switched, ['peer-2']);
  assert.equal(activeId, 'peer-2');
  assert.equal(doc.getElementById('computer-popover'), null, 'direct tab switch must not open dropdown popover');
  assert.equal(doc.querySelector('.computer-toast'), null, 'switching computers must never show a disruptive floating toast');

  // Switch back to 1st computer with one click
  doc.querySelectorAll('.computer-tab')[0].click();
  assert.equal(activeId, 'local');
  assert.equal(doc.querySelector('.computer-toast'), null, 'switching back must never show a floating toast');

  const trigger = doc.getElementById('computer-switcher-btn');
  assert.ok(trigger, 'manage menu button must render in #computer-switcher-slot');

  // Keyboard ⌘⇧M opens management popover
  win.dispatchKey({ key: 'm', metaKey: true, shiftKey: true });
  const popover = doc.getElementById('computer-popover');
  assert.ok(popover, '⌘⇧M should open popover');
  assert.deepEqual(
    popover.querySelectorAll('.computer-stat-chip').map(chip => chip.textContent),
    ['3 待处理', '1 未读', '2 运行'],
  );

  // Keyboard ⌥2 switches directly to 2nd computer
  win.dispatchKey({ code: 'Digit2', altKey: true });
  assert.equal(activeId, 'peer-2');

  // Quick "+" button opens bind modal directly
  const quickAdd = doc.getElementById('computer-quick-add');
  assert.ok(quickAdd, 'quick bind button should render in horizontal strip');
  quickAdd.click();
  assert.ok(doc.getElementById('computer-bind-backdrop'), 'quick add button opens bind modal directly');
  ui.closeBindModal();

  // A transient reconnect hides the banner until the grace period has expired.
  const originalSetTimeout = win.setTimeout;
  const originalClearTimeout = win.clearTimeout;
  const timers = new Map();
  let timerId = 0;
  win.setTimeout = (fn, delay) => { timers.set(++timerId, {fn, delay}); return timerId; };
  win.clearTimeout = (id) => timers.delete(id);
  const recoveryUntil = Date.now() + 2500;
  items = items.map((x) => (x.id === 'peer-2' ? { ...x, state: 'waiting', reason: 'interrupted', recoveryUntil } : x));
  notify();
  assert.equal(detail.querySelector('#computer-status-banner'), null);
  const expiry = [...timers.values()].find(({delay}) => delay > 2000 && delay <= 2500);
  assert.ok(expiry, 'grace period should schedule a redraw');
  const realNow = Date.now;
  try {
    Date.now = () => recoveryUntil;
    expiry.fn();
    assert.ok(detail.querySelector('#computer-status-banner'));
  } finally {
    Date.now = realNow;
    win.setTimeout = originalSetTimeout;
    win.clearTimeout = originalClearTimeout;
  }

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
  assert.equal(doc.querySelector('.computer-toast'), null, 'binding must not emit floating screen-bottom toasts');

  ui.dispose();
});

test('legacy computer-switch.js isolates per-computer snapshots and cache scopes with zero bleed', () => {
  const src = fs.readFileSync(path.join(ROOT, 'web/src/legacy/computer-switch.js'), 'utf8');
  const cacheSrc = fs.readFileSync(path.join(ROOT, 'web/src/legacy/message-cache.js'), 'utf8');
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
    tasksHydratedFromCache: false,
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
  scope.normalizeStatusFilter = normalizeStatusFilter;
  vm.runInContext(cacheSrc + '\n' + src, scope);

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

  assert.equal(refreshCount, 2, 'restoring a warm snapshot still refreshes the active list');

  // A peer loaded from disk must still hydrate after switching away before its list arrives.
  scope.boardSnapshotCache = {
    load: (key) => key === 'pc:peer-C:' ? {tasks: [{session_id: 'sid-c1', team: {enabled: true}}]} : null,
  };
  activeCompId = 'peer-C';
  scope._onSwitch({id: 'peer-C', prevId: 'local'});
  assert.equal(scope.selected, 'sid-c1');
  assert.equal(scope.tasksHydratedFromCache, true);
  const refreshAfterDiskRestore = refreshCount;
  activeCompId = 'local';
  scope._onSwitch({id: 'local', prevId: 'peer-C'});
  assert.equal(scope.tasksHydratedFromCache, false);
  activeCompId = 'peer-C';
  scope._onSwitch({id: 'peer-C', prevId: 'local'});
  assert.equal(scope.selected, 'sid-c1');
  assert.equal(scope.tasksHydratedFromCache, true);
  assert.equal(refreshAfterDiskRestore, 3, 'restoring a disk snapshot still refreshes the active list');
  assert.equal(refreshCount, refreshAfterDiskRestore + 2, 'each subsequent visible switch refreshes once');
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

test('remote mode clears local health warnings and hides the local-only health button', async () => {
  let remote = false;
  const summaries = [];
  const net = {
    async request() {
      const payload = { overall_status: 'warn', issue_count: 2, spool_pending: 0 };
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify(payload),
        json: async () => payload,
      };
    },
  };
  const health = createHealth({
    net,
    isRelay: false,
    isRemote: () => remote,
    onSummaryChange: (s) => summaries.push(s),
  });

  // On local computer: warning surfaces normally.
  await health.refreshSummary();
  assert.equal(summaries.length, 1);
  assert.equal(summaries[0].overall_status, 'warn');
  assert.equal(summaries[0].issue_count, 2);

  // Switching to remote computer actively emits a clean remote summary (zero stale warning!).
  remote = true;
  const remoteRes = await health.refreshSummary();
  assert.equal(remoteRes.overall_status, 'ok');
  assert.equal(remoteRes.issue_count, 0);
  assert.equal(remoteRes.remote, true);
  assert.equal(summaries.length, 2);
  assert.equal(summaries[1].overall_status, 'ok');
  assert.equal(summaries[1].issue_count, 0);

  // Verify console-bindings.js hides #open-health and clears warning classes in remote mode.
  const bindingsSrc = fs.readFileSync(path.join(ROOT, 'web/src/legacy/console-bindings.js'), 'utf8');
  const dot = makeMiniNode('span', {});
  dot.className = 'console-dot is-warn';
  const label = makeMiniNode('span', {});
  label.textContent = '健康状态';
  const badge = makeMiniNode('span', {});
  badge.hidden = false;
  badge.textContent = '2';
  const openHealthBtn = makeMiniNode('button', {});
  const openSettingsBtn = makeMiniNode('button', {});
  const consoleNav = makeMiniNode('div', {});
  let activeRemote = false;
  let healthHooks = null;
  const scope = {
    Promise, Number, String, Boolean, Array,
    $: (id) => ({
      'health-status-dot': dot,
      'health-status-label': label,
      'health-issue-badge': badge,
      'open-health': openHealthBtn,
      'open-settings': openSettingsBtn,
      'console-nav': consoleNav,
    }[id] || null),
    Tatai: {
      net: { isRelay: false, request: async () => ({ ok: false, status: 404 }) },
      capabilities: {
        get: () => ({ console: true }),
        supportsConsole: () => true,
        subscribe: () => {},
      },
      computers: { isActiveRemote: () => activeRemote },
      health: {
        bindHooks(h) { healthHooks = h; },
        refreshSummary: async () => null,
      },
      settings: { bindHooks() {}, open() {} },
      onboarding: { bindHooks() {}, maybeAutoOpen() {} },
    },
  };
  vm.createContext(scope);
  vm.runInContext(bindingsSrc, scope);

  healthHooks.onSummaryChange({ overall_status: 'warn', issue_count: 2 });
  assert.equal(openHealthBtn.hidden, false);
  assert.equal(dot.classList.contains('is-warn'), true);
  assert.equal(badge.hidden, false);

  activeRemote = true;
  healthHooks.onSummaryChange({ overall_status: 'ok', issue_count: 0, remote: true });
  assert.equal(openHealthBtn.hidden, true, 'local-only health button must hide in remote mode');
  assert.equal(dot.classList.contains('is-ok'), true);
  assert.equal(dot.classList.contains('is-warn'), false);
  assert.equal(badge.hidden, true);

  // Switching back to local restores the button cleanly.
  activeRemote = false;
  healthHooks.onSummaryChange({ overall_status: 'ok', issue_count: 0 });
  assert.equal(openHealthBtn.hidden, false);
});

test('five connected computers maintain isolated lists, counters, and incremental focus caches', async () => {
  const files = ['message-cache.js', 'sync.js', 'computer-switch.js'];
  const src = files.map(file => fs.readFileSync(path.join(ROOT, 'web/src/legacy', file), 'utf8')).join('\n');
  const ids = ['peer-active', 'local', 'peer-b', 'peer-c', 'peer-d'];
  const timers = new Map();
  const requests = [];
  const stored = new Map();
  const listeners = new Set();
  const badgeTotals = [];
  const revisions = new Map(ids.map(id => [id, 1]));
  const computers = ids.map(id => ({id, state: 'connected'}));
  let active = ids[0];
  let onSwitch;
  let primaryRendered;
  let released;
  const visibleMessages = [{text: 'foreground'}];
  const foregroundTasks = [{session_id: 'visible', status: 'completed'}];
  const shell = {classList: {add() { assert.fail('warm switch displayed a skeleton'); }, remove() {}}};
  const transports = new Map(ids.map(id => [id, {async request(url, opts) {
    requests.push({id, url});
    assert.equal(opts.priority, 'low');
    assert.equal(opts.background, true);
    assert.equal(opts.brokerWatch, false);
    const revision = revisions.get(id);
    if (url === '/api/sessions') {
      const focus = [
        {session_id: 'same', title: id + ':' + revision, content_stamp: 'v' + revision, status: 'completed'},
        {session_id: 'unread', unread: true, content_stamp: 'v' + revision, status: 'completed', updated_at: 2},
        {session_id: 'inactive', content_stamp: 'v' + revision, status: 'completed'},
      ];
      return {ok: true, json: async () => ({sessions: [...focus, ...backgroundExecutionSessions()], installed_hosts: {codex: true}})};
    }
    const isDelta = url.includes('since=1');
    assert.equal(isDelta, revision === 2);
    if (isDelta) assert.match(url, /\?since=1&ws=0&max_delta=80&tail_fallback=40&rev=1&stamp=v1&pv=3$/);
    else assert.match(url, /\?tail=40&pv=3$/);
    return {ok: true, json: async () => ({
      start: isDelta ? 1 : undefined, messages: [{text: id + ':' + revision}], revision, stamp: 'v' + revision,
    })};
  }}]));
  const scope = vm.createContext({
    AbortController, document: {visibilityState: 'visible', addEventListener() {}},
    setTimeout(fn, ms) { const key = Symbol(); timers.set(key, {fn, ms}); return key; },
    clearTimeout(key) { timers.delete(key); },
    Tatai: {
      net: {isRelay: true},
      computers: {
        mode: 'local',
        activeId: () => active,
        list: () => computers,
        transportFor: id => transports.get(id),
        isEventsLive: () => true,
        subscribe() {},
        subscribeSwitch(fn) { onSwitch = fn; },
        subscribeEvents(fn) { listeners.add(fn); },
        reportMetrics(id, metrics) { Object.assign(computers.find(item => item.id === id), metrics); },
      },
      tabBadge: {syncFromComputers(items) { badgeTotals.push(items.reduce((sum, item) => sum + (item.attention || 0), 0)); }},
    },
    storage: {getItem: key => stored.get(key), setItem: (key, value) => stored.set(key, value)},
    tasks: foregroundTasks, serverMessages: visibleMessages, selected: 'visible',
    messagesBusy: new Promise(resolve => { released = resolve; }),
    messagesAgain: false, refreshBusy: null, refreshAgain: false, syncFailed: false,
    staleSince: 0, shownStamp: null, lastSelectedSyncSig: '', lastSelectedRunning: null,
    modelCatalog: [], antigravityStatus: null, messageNodes: new Map(),
    confirmationBySession: new Map(), optimisticBySession: new Map(), selectionGeneration: 0,
    eventSource: null, liveEvents: true, messagesAbort: null, pollTimer: null, kickTimer: null,
    tasksHydratedFromCache: false, hostFilter: 'all', statusFilter: 'all', showArchived: false,
    taskSearchQuery: '', listSignature: '', list: {scrollTop: 0}, promptDrafts: {save() {}},
    $: id => id === 'shell' ? shell : null,
    matchMedia: () => ({matches: true}),
    connectEvents() {}, schedulePoll() {}, renderList() {},
    select(id, markRead, options) {
      scope.selected = id;
      primaryRendered = vm.runInContext('messageCache.peek(selected)?.messages.at(-1)?.text', scope);
      assert.equal(options.skipNetworkIfFresh, true);
    },
    refresh() { assert.fail('hot switch issued a foreground list request'); },
    loadModels() {}, loadUsageLimits() {}, loadClaudeUsage() {}, loadAntigravityUsage() {},
  });
  scope.normalizeStatusFilter = normalizeStatusFilter;
  vm.runInContext(src + '\nvar messageCache=createMessageCache(null,120), boardSnapshotCache=createBoardSnapshotCache(storage);', scope);
  scope.reconcileBackgroundSync();
  const settle = () => new Promise(resolve => setImmediate(resolve));
  await settle();
  assert.deepEqual(requests.map(({url}) => url), Array(4).fill('/api/sessions'));
  assert.equal(scope.tasks, foregroundTasks);
  assert.equal(scope.serverMessages, visibleMessages);
  assert.equal(scope.selected, 'visible');
  assert.equal(badgeTotals.at(-1), 16);
  for (const id of ids.slice(1)) {
    assert.deepEqual(Object.fromEntries(['total','running','unread','pending','attention'].map(key =>
      [key, computers.find(item => item.id === id)[key]])), {total: 12, running: 6, unread: 2, pending: 2, attention: 4});
  }

  scope.messagesBusy = null;
  released();
  await settle();
  assert.equal(requests.filter(({url}) => url.includes('/messages')).length, 25);
  assert.equal(timers.size, 0);
  requests.length = 0;
  for (const id of ids.slice(1)) {
    revisions.set(id, 2);
    for (const fn of listeners) {
      fn({id, token: '2', source: id === 'local' ? 'sse' : 'peer-sse', connected: true});
      fn({id, token: '2', source: id === 'local' ? 'sse' : 'peer-sse', connected: true});
    }
  }
  assert.equal(timers.size, 4);
  for (const [key, {fn, ms}] of timers) {
    assert.equal(ms, 20);
    timers.delete(key);
    fn();
  }
  await settle();
  for (const id of ids.slice(1)) {
    const key = id === 'local' ? 'local' : 'pc:' + id + ':';
    assert.equal(JSON.parse(stored.get('tatai.board.tasksCache.v2:' + key)).tasks[0].title, id + ':2');
    assert.equal(scope.messageCache.peekFor(id, 'same').messages.at(-1).text, id + ':2');
    assert.equal(scope.messageCache.peekFor(id, 'same').messages.length, 2);
    assert.equal(scope.messageCache.peekFor(id, 'unread').messages.length, 2);
    assert.equal(scope.messageCache.peekFor(id, 'inactive')?.stamp, id === 'local' ? 'v2' : undefined);
  }
  assert.equal(requests.filter(({url}) => url === '/api/sessions').length, 4);
  assert.equal(requests.filter(({url}) => url.includes('since=1')).length, 25);
  assert.equal(scope.tasks, foregroundTasks);
  assert.equal(scope.serverMessages, visibleMessages);

  const prevId = active;
  active = 'local';
  onSwitch({id: active, prevId});
  assert.equal(scope.tasks[0].title, 'local:2');
  assert.equal(scope.selected, 'same');
  assert.equal(primaryRendered, 'local:2');
  assert.ok(!requests.some(({id, url}) => id === 'local' && url === '/api/summary'));
});

test('in-flight refresh() from Computer A never overwrites Computer B tasks, metrics, or connection after switching', async () => {
  const switchSrc = fs.readFileSync(path.join(ROOT, 'web', 'src', 'legacy', 'computer-switch.js'), 'utf8');
  const refreshSrc = fs.readFileSync(path.join(ROOT, 'web', 'src', 'legacy', 'refresh.js'), 'utf8');
  const cacheSrc = fs.readFileSync(path.join(ROOT, 'web', 'src', 'legacy', 'message-cache.js'), 'utf8');

  let activeCompId = 'comp-a';
  const reported = [];
  const { doc } = makeMiniDom();
  const listEl = makeMiniNode('div', doc);
  const shellEl = makeMiniNode('div', doc);
  const connEl = makeMiniNode('span', doc);
  const relayEl = makeMiniNode('span', doc);
  const totalEl = makeMiniNode('span', doc);
  const runEl = makeMiniNode('span', doc);
  const msgEl = makeMiniNode('div', doc);
  const els = new Map([
    ['list', listEl], ['shell', shellEl], ['connection', connEl], ['relay-state', relayEl],
    ['total', totalEl], ['running', runEl], ['messages', msgEl],
  ]);

  let resolveCompA;
  let resolveCompB;
  const computers = [
    { id: 'comp-a', kind: 'remote', name: 'JinGangs-Mac-Mini', state: 'connected' },
    { id: 'comp-b', kind: 'remote', name: '工作mac', state: 'connected' },
  ];

  const scope = {
    console, Date, Math, Map, Set, Array, Object, String, Number, Boolean, JSON, Promise,
    setTimeout, clearTimeout,
    matchMedia: () => ({ matches: false }),
    document: { visibilityState: 'visible', createElement: (t) => makeMiniNode(t, doc), addEventListener: () => {} },
    addEventListener: () => {},
    $: (id) => els.get(id) || null,
    Tatai: {
      computers: {
        activeId: () => activeCompId,
        list: () => computers,
        transportFor: () => null,
        subscribeSwitch: (fn) => { scope._onSwitch = fn; return () => {}; },
        subscribe: () => () => {},
        reportMetrics: (id, m) => reported.push({ id, ...m }),
        reportActiveMetrics: (m) => reported.push({ id: activeCompId, ...m }),
      },
      tabBadge: { setConnectionStatus: () => {} },
      capabilities: { detectFromSessions: () => {} },
      approvals: { loadPermissions: () => {}, syncSession: async () => {} },
      health: { refreshSummary: () => {} },
      settings: { isOpen: () => false },
    },
    fetchBoardJson: (url) => {
      if (url.startsWith('/api/sessions')) {
        const snapId = activeCompId;
        return new Promise((resolve) => {
          if (snapId === 'comp-a') resolveCompA = resolve;
          else resolveCompB = resolve;
        });
      }
      return Promise.resolve({});
    },
    uiText: (_k, fb) => fb,
    list: listEl,
    messages: msgEl,
    promptDrafts: { save: () => {}, load: () => '' },
    tasks: [],
    selected: null,
    draft: null,
    hostFilter: 'all',
    statusFilter: 'all',
    showArchived: false,
    taskSearchQuery: '',
    antigravityStatus: null,
    modelCatalog: [],
    pollTimer: null,
    kickTimer: null,
    eventSource: null,
    liveEvents: false,
    messagesAbort: null,
    messagesBusy: null,
    messagesAgain: false,
    refreshBusy: null,
    refreshAgain: false,
    syncFailed: false,
    staleSince: 0,
    shownStamp: null,
    lastSelectedSyncSig: '',
    lastSelectedRunning: null,
    lastMessagesAt: 0,
    serverMessages: [],
    selectionGeneration: 1,
    messageNodes: new Map(),
    sessionNodeCaches: new Map(),
    confirmationBySession: new Map(),
    optimisticBySession: new Map(),
    readingIds: new Set(),
    listSignature: '',
    empty: (t) => { const n = makeMiniNode('div', doc); n.textContent = t; return n; },
    renderList: () => {},
    showTask: () => {},
    showSync: () => {},
    select: (sid) => { scope.selected = sid; },
    connectEvents: () => {},
    schedulePoll: () => {},
    refreshMessages: async () => {},
    refreshFollowup: async () => {},
    refreshQuestions: async () => {},
    prefetchConversations: () => {},
    loadModels: () => {},
    loadUsageLimits: () => {},
    loadClaudeUsage: () => {},
    loadAntigravityUsage: () => {},
  };

  vm.createContext(scope);
  vm.runInContext(cacheSrc + '\nvar messageCache = createMessageCache(null, 60);\n' + switchSrc + '\n' + refreshSrc, scope);

  // 1) Start slow /api/sessions fetch while on Computer A (JinGangs-Mac-Mini)
  const pA = scope.refresh();
  assert.equal(typeof resolveCompA, 'function');

  // 2) Before Computer A responds, switch to Computer B (工作mac)
  activeCompId = 'comp-b';
  scope._onSwitch({ id: 'comp-b', prevId: 'comp-a', next: computers[1], prev: computers[0] });
  assert.equal(typeof resolveCompB, 'function');

  // 3) Computer B responds first with its own 2 sessions
  resolveCompB({
    sessions: [
      { session_id: 'work-1', provider: 'antigravity', title: 'tower建设', status: 'running' },
      { session_id: 'work-2', provider: 'codex', title: '工作项目', status: 'completed' },
    ],
  });
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(Array.from(scope.tasks, (t) => t.session_id), ['work-1', 'work-2']);

  // 4) NOW stale Computer A response arrives late with 3 foreign Claude/eat sessions!
  resolveCompA({
    sessions: [
      { session_id: 'mini-1', provider: 'claude', title: '便签交互优化', status: 'running' },
      { session_id: 'mini-2', provider: 'antigravity', title: 'eat问题优化', status: 'running', needs_input: true },
      { session_id: 'mini-3', provider: 'claude', title: 'eat交互优化', status: 'running' },
    ],
  });
  await pA;
  await new Promise((r) => setTimeout(r, 10));

  // Computer B's tasks & metrics MUST remain completely intact!
  assert.deepEqual(Array.from(scope.tasks, (t) => t.session_id), ['work-1', 'work-2'], 'stale Computer A response must NEVER overwrite Computer B tasks');
  assert.ok(!reported.some((m) => m.id === 'comp-b' && m.total === 3), 'stale Computer A metrics must NEVER overwrite Computer B tab badge');
  scope.stopAllBackgroundSync();
});

test('cold boot cache scope & computer epoch: slugMap resolves cacheScopeId synchronously and boot epoch survives pool.init', async () => {
  const { rememberSlugMap, lookupRememberedAgentId } = await import('../web/src/remote/records.js');
  const mem = new Map();
  const storage = {
    getItem: (k) => (mem.has(k) ? mem.get(k) : null),
    setItem: (k, v) => { mem.set(k, String(v)); },
    removeItem: (k) => { mem.delete(k); },
  };
  rememberSlugMap([
    { agentId: 'agent-work-1', slug: 'WorkMac' },
    { agentId: 'agent-mini-2', slug: 'MiniBox' },
  ], storage);
  assert.equal(lookupRememberedAgentId('workmac', storage), 'agent-work-1');
  assert.equal(lookupRememberedAgentId('MINIBOX', storage), 'agent-mini-2');
  assert.equal(lookupRememberedAgentId('unknown', storage), null);

  // Pool created with initialScopeId exposes cacheScopeId synchronously before init(), and resolves whenReady on init().
  const fakeConn = {
    status: { state: 'connected', reason: null, agentName: 'WorkMac' },
    start() {},
    stop() {},
    nudge() {},
    subscribe() { return () => {}; },
  };
  const fakeWin = {
    localStorage: storage,
    location: { pathname: '/tower/workmac/' },
    history: { state: null, replaceState() {} },
  };
  const pool = createComputerPool({
    endpoint: 'wss://relay.example/ws',
    keys: { delete: async () => {} },
    doc: { querySelector: () => null },
    win: fakeWin,
    relayBase: '/tower',
    initialScopeId: 'agent-work-1',
    primaryConnection: fakeConn,
    primaryTransport: { dispose() {} },
    net: { use() {} },
  });
  assert.equal(pool.activeId(), null);
  assert.equal(pool.cacheScopeId(), 'agent-work-1', 'cacheScopeId must return initialScopeId synchronously before init()');
  let readyId = null;
  const readyP = pool.whenReady().then((id) => { readyId = id; });
  const kp = await globalThis.crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, false, ['sign', 'verify']);
  const pub65 = new Uint8Array(65);
  pub65[0] = 4;
  const rec = { agentId: 'agent-work-1', agentName: 'WorkMac', slug: 'workmac', devicePrivateKey: kp.privateKey, devicePublic: pub65, agentPublic: pub65 };
  pool.init(rec, [rec]);
  await readyP;
  assert.equal(readyId, 'agent-work-1');
  assert.equal(pool.cacheScopeId(), 'agent-work-1');
  pool.dispose();

  // Cold-boot epoch ("0:") remains valid once pool.init() sets activeId (gen still 0),
  // but becomes stale immediately after switching to another computer (gen 1).
  const switchSrc = fs.readFileSync(new URL('../web/src/legacy/computer-switch.js', import.meta.url), 'utf8');
  let activeIdNow = '';
  let scopeHint = 'agent-work-1';
  const scope = {
    Map, Set, Array, Object, Number, String, Boolean, JSON, Date, Promise,
    setTimeout, clearTimeout,
    Tatai: {
      net: { isRelay: true },
      computers: {
        activeId: () => activeIdNow,
        cacheScopeId: () => activeIdNow || scopeHint,
        list: () => [],
      },
    },
    $: () => null,
    list: null,
    messages: { replaceChildren() {} },
  };
  vm.createContext(scope);
  vm.runInContext(switchSrc, scope);

  assert.equal(scope.activeComputerScope(), 'pc:agent-work-1:', 'cold-open cache scope uses cacheScopeId before activeId is ready');
  const bootEpoch = scope.currentComputerEpoch();
  assert.equal(bootEpoch, '0:');
  activeIdNow = 'agent-work-1';
  assert.equal(scope.isCurrentComputerEpoch(bootEpoch), true, 'pool.init() setting initial activeId must NOT invalidate in-flight boot requests');
  vm.runInContext('computerSwitchGen = 1', scope);
  activeIdNow = 'agent-mini-2';
  assert.equal(scope.isCurrentComputerEpoch(bootEpoch), false, 'switching computers must immediately invalidate boot requests');
  assert.equal(scope.activeComputerScope(), 'pc:agent-mini-2:');
});

test('multi-computer tab badge sums unread/attention counts across ALL bound computers', async () => {
  const { createTabBadge } = await import('../web/src/tab-badge.js');
  const headChildren = [];
  const doc = {
    title: 'Tower',
    head: {
      children: headChildren,
      append: (...nodes) => headChildren.push(...nodes),
    },
    createElement: (tag) => {
      const attrs = new Map();
      return {
        tagName: tag.toUpperCase(),
        setAttribute(k, v) { attrs.set(k, String(v)); this[k] = String(v); },
        getAttribute(k) { return attrs.get(k) ?? null; },
      };
    },
  };
  const badge = createTabBadge({
    document: doc,
    window: { matchMedia: () => ({ matches: false }) },
  });
  badge.mount();

  const computers = [
    { id: 'pc-work', unreadCount: 2, pendingCount: 1, attentionCount: 3 },
    { id: 'pc-mini', unreadCount: 1, pendingCount: 1, attentionCount: 2 },
    { id: 'pc-lab', unreadCount: 1, pendingCount: 0 }, // fallback unread + pending = 1
  ];
  // Active computer uses live tasks (2 attention tasks), peers contribute 2 + 1 = 3 -> total 5
  const activeTasks = [
    { session_id: 's1', unread: true },
    { session_id: 's2', needs_input: true },
    { session_id: 's3', unread: false },
  ];
  assert.equal(badge.syncFromComputers(computers, 'pc-work', activeTasks), 5);
  assert.equal(doc.title, '(5) Tower');
  const svgHref = headChildren.find((n) => n.type === 'image/svg+xml')?.href || '';
  assert.ok(decodeURIComponent(svgHref).includes('>5<'), 'favicon SVG badge must display total across all computers');

  // Marking active computer read reduces total by 1 (now 1 + 2 + 1 = 4)
  activeTasks[0].unread = false;
  assert.equal(badge.syncFromComputers(computers, 'pc-work', activeTasks), 4);
  assert.equal(doc.title, '(4) Tower');

  // Background peer clears unread -> total drops to 2
  computers[1].attentionCount = 0;
  assert.equal(badge.syncFromComputers(computers, 'pc-work', activeTasks), 2);
});

test('multi-computer drag-and-drop reorder persists locally and syncs across desktop & mobile boards', async () => {
  const { ORDER_STORAGE_KEY } = await import('../web/src/computers/order.js');

  // 1) Local manager: reorder puts remote peer before local, persists to localStorage, pushes to local + peer /api/ui-preferences,
  //    and adopts a newer order pushed back from mobile via syncPreferences().
  const lsLocal = new Map();
  const localStorageStub = {
    getItem: (k) => (lsLocal.has(k) ? lsLocal.get(k) : null),
    setItem: (k, v) => lsLocal.set(k, String(v)),
    removeItem: (k) => lsLocal.delete(k),
  };
  const postedPrefs = [];
  const peerPostedPrefs = [];
  const directFetch = async (url, init = {}) => {
    if (url === '/api/peers') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          local: { id: 'local', kind: 'local', name: '工作mac', agentName: '工作mac', agentId: 'agent-work-1', slug: 'workmac', state: 'connected' },
          peers: [
            { id: 'agent-mini-2', kind: 'remote', name: 'JinGangs-Mac-Mini', agentName: 'JinGangs-Mac-Mini', slug: 'macmini', state: 'connected' },
          ],
          default_relay_url: 'https://jofun.net/tower',
          ui_preferences: { computer_order: [], computer_order_updated_at: 0 },
        }),
      };
    }
    if (url === '/api/ui-preferences' && init.method === 'POST') {
      postedPrefs.push(JSON.parse(init.body));
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    if (url.includes('/api/peers/agent-mini-2/api/ui-preferences') && init.method === 'POST') {
      peerPostedPrefs.push(JSON.parse(init.body));
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const localMgr = createLocalComputerManager({
    directFetch,
    localTransport: { name: 'local', dispose() {} },
    net: { use() {}, isRelay: false },
    storage: localStorageStub,
  });
  await localMgr.refreshPeers();
  assert.deepEqual(localMgr.list().map((c) => c.id), ['local', 'agent-mini-2']);

  // Drag remote peer before local!
  localMgr.reorder(['agent-mini-2', 'local']);
  assert.deepEqual(localMgr.list().map((c) => c.id), ['agent-mini-2', 'local']);
  const savedLocal = JSON.parse(lsLocal.get(ORDER_STORAGE_KEY));
  assert.deepEqual(savedLocal.order, ['agent-mini-2', 'agent-work-1'], 'local computer maps to canonical agentId for cross-device sync');
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(postedPrefs.length, 1);
  assert.deepEqual(postedPrefs[0].computer_order, ['agent-mini-2', 'agent-work-1']);
  assert.equal(peerPostedPrefs.length, 1, 'reorder must also fan out to connected remote peers');

  // Mobile reorders back with a newer timestamp -> local desktop board adopts immediately!
  const newerTs = savedLocal.updatedAt + 5000;
  localMgr.syncPreferences({ computer_order: ['agent-work-1', 'agent-mini-2'], computer_order_updated_at: newerTs }, 'agent-mini-2');
  assert.deepEqual(localMgr.list().map((c) => c.id), ['local', 'agent-mini-2'], 'newer order from mobile must sync onto desktop board');

  // Stale timestamp must NOT revert newer order
  localMgr.syncPreferences({ computer_order: ['agent-mini-2', 'agent-work-1'], computer_order_updated_at: newerTs - 1000 }, 'local');
  assert.deepEqual(localMgr.list().map((c) => c.id), ['local', 'agent-mini-2']);
  localMgr.dispose();

  // 2) Switcher UI: pointer drag on tabs + popover ↑/↓ buttons invoke manager.reorder()
  const { doc, win, slot } = makeMiniDom();
  const winMap = new Map();
  const origWinAdd = win.addEventListener.bind(win);
  const origWinRem = win.removeEventListener.bind(win);
  win.addEventListener = (type, fn, opts) => {
    if (!winMap.has(type)) winMap.set(type, new Set());
    winMap.get(type).add(fn);
    return origWinAdd(type, fn, opts);
  };
  win.removeEventListener = (type, fn) => {
    winMap.get(type)?.delete(fn);
    return origWinRem(type, fn);
  };
  const emitWin = (type, ev) => {
    for (const fn of [...(winMap.get(type) || [])]) fn(ev);
  };

  let orderIds = ['c1', 'c2', 'c3'];
  const subs = new Set();
  const fakeMgr = {
    mode: 'relay',
    list: () => orderIds.map((id) => ({ id, kind: 'remote', name: id.toUpperCase(), state: 'connected' })),
    active: () => ({ id: orderIds[0], kind: 'remote', name: orderIds[0].toUpperCase(), state: 'connected' }),
    activeId: () => orderIds[0],
    switchTo: async () => {},
    reorder: (next) => {
      orderIds = [...next];
      for (const fn of subs) fn(fakeMgr.list(), fakeMgr.activeId());
    },
    subscribe: (fn) => { subs.add(fn); return () => subs.delete(fn); },
  };
  const ui = mountComputerSwitcher({ manager: fakeMgr, doc, win });
  const tabs = queryAll(slot, '.computer-tab');
  assert.equal(tabs.length, 3);
  tabs.forEach((tab, i) => {
    tab.getBoundingClientRect = () => ({ left: i * 100, right: (i + 1) * 100, width: 100, top: 0, bottom: 30 });
  });
  // Drag tab 0 (c1) horizontally past midpoint of tab 2 (c3) -> clientX = 270 -> [c2, c3, c1]
  tabs[0].dispatchEvent({ type: 'pointerdown', pointerType: 'mouse', button: 0, pointerId: 1, clientX: 50, clientY: 15 });
  emitWin('pointermove', { pointerId: 1, clientX: 270, clientY: 15, preventDefault() {} });
  emitWin('pointerup', { pointerId: 1, clientX: 270, clientY: 15 });
  assert.deepEqual(orderIds, ['c2', 'c3', 'c1'], 'dragging tab 0 past tab 2 must reorder to [c2, c3, c1]');

  // Test popover ↑/↓ reorder buttons directly
  ui.openPopover();
  const moveBtns = queryAll(doc.body, '.computer-reorder-act');
  assert.ok(moveBtns.length >= 6, 'each computer row in popover exposes up/down reorder buttons');
  moveBtns[1].click(); // move c2 down -> [c3, c2, c1]
  assert.deepEqual(orderIds, ['c3', 'c2', 'c1']);
  ui.dispose();
});

test('multi-computer drag-reorder shifts sibling tabs live during drag and settles smoothly on drop', () => {
  const { doc, win, slot } = makeMiniDom();
  const winMap = new Map();
  const origWinAdd = win.addEventListener.bind(win);
  const origWinRem = win.removeEventListener.bind(win);
  win.addEventListener = (type, fn, opts) => {
    if (!winMap.has(type)) winMap.set(type, new Set());
    winMap.get(type).add(fn);
    return origWinAdd(type, fn, opts);
  };
  win.removeEventListener = (type, fn) => {
    winMap.get(type)?.delete(fn);
    return origWinRem(type, fn);
  };
  const emitWin = (type, ev) => {
    for (const fn of [...(winMap.get(type) || [])]) fn(ev);
  };
  const rafQueue = [];
  win.requestAnimationFrame = (fn) => {
    rafQueue.push(fn);
    return rafQueue.length;
  };
  win.cancelAnimationFrame = () => {};
  const timerQueue = [];
  win.setTimeout = (fn) => {
    timerQueue.push(fn);
    return timerQueue.length;
  };
  win.clearTimeout = () => {};

  // Scenario 1: 2 equal-width tabs with 3px gap (device 2 dragged onto device 1)
  let orderIds = ['dev1', 'dev2'];
  let reorderCalls = 0;
  const subs = new Set();
  const fakeMgr = {
    mode: 'local',
    list: () => orderIds.map((id) => ({ id, kind: id === 'dev1' ? 'local' : 'remote', name: id, state: 'connected' })),
    active: () => ({ id: 'dev1', kind: 'local', name: 'dev1', state: 'connected' }),
    activeId: () => 'dev1',
    switchTo: async () => {},
    reorder: (next) => {
      reorderCalls += 1;
      orderIds = [...next];
      for (const fn of subs) fn(fakeMgr.list(), fakeMgr.activeId());
      const rendered = queryAll(slot, '.computer-tab');
      rendered.forEach((tab, i) => {
        const left = i * 123;
        tab.getBoundingClientRect = () => ({ left, right: left + 120, width: 120, top: 0, bottom: 29 });
      });
    },
    subscribe: (fn) => { subs.add(fn); return () => subs.delete(fn); },
  };
  const ui = mountComputerSwitcher({ manager: fakeMgr, doc, win });
  let tabs = queryAll(slot, '.computer-tab');
  tabs[0].getBoundingClientRect = () => ({ left: 0, right: 120, width: 120, top: 0, bottom: 29 });
  tabs[1].getBoundingClientRect = () => ({ left: 123, right: 243, width: 120, top: 0, bottom: 29 });

  // Grab dev2 near its right edge (clientX = 220) and drag left past halfway (dx = -80 -> clientX = 140)
  tabs[1].dispatchEvent({ type: 'pointerdown', pointerType: 'mouse', button: 0, pointerId: 1, clientX: 220, clientY: 14 });
  emitWin('pointermove', { pointerId: 1, clientX: 200, clientY: 14, preventDefault() {} }); // dx = -20: started drag, not yet swapped
  assert.equal(tabs[0].style.transform, 'translateX(0px)', 'dev1 stays put before crossing swap threshold');
  assert.equal(tabs[0].classList.contains('is-shifted'), false);

  emitWin('pointermove', { pointerId: 1, clientX: 140, clientY: 14, preventDefault() {} }); // dx = -80: past midpoint!
  assert.equal(reorderCalls, 0, 'manager.reorder must not commit until pointer release');
  assert.equal(tabs[0].style.transform, 'translateX(123px)', 'dev1 automatically slides right into dev2 slot during drag');
  assert.equal(tabs[0].classList.contains('is-shifted'), true);
  assert.equal(tabs[1].style.transform, 'translateX(-80px) scale(1.03)');

  // Drag back right (dx = -20) -> dev1 slides smoothly back to slot 0
  emitWin('pointermove', { pointerId: 1, clientX: 200, clientY: 14, preventDefault() {} });
  assert.equal(tabs[0].style.transform, 'translateX(0px)', 'dragging back restores dev1 to slot 0');
  assert.equal(tabs[0].classList.contains('is-shifted'), false);

  // Drag left again (dx = -100) and release -> commits [dev2, dev1] and smoothly settles dev2 from +23px to 0
  emitWin('pointermove', { pointerId: 1, clientX: 120, clientY: 14, preventDefault() {} });
  assert.equal(tabs[0].style.transform, 'translateX(123px)');
  emitWin('pointerup', { pointerId: 1, clientX: 120, clientY: 14 });
  assert.equal(reorderCalls, 1);
  assert.deepEqual(orderIds, ['dev2', 'dev1']);
  const settledTabs = queryAll(slot, '.computer-tab');
  assert.equal(settledTabs[0].dataset.computerId, 'dev2');
  assert.equal(settledTabs[0].classList.contains('is-settling'), true, 'dropped tab runs settle transition');
  assert.equal(settledTabs[0].style.transform, 'translateX(23px) scale(1.03)', 'FLIP starts dropped tab at release visual offset');
  while (rafQueue.length) rafQueue.shift()();
  assert.equal(settledTabs[0].style.transform, '', 'next frame clears transform so dropped tab glides into final slot');
  settledTabs[0].dispatchEvent({ type: 'transitionend', propertyName: 'transform' });
  assert.equal(settledTabs[0].classList.contains('is-settling'), false);

  // Scenario 2: Variable-width 4 tabs (wider tab 140px dragged left past narrower 70px tab, gap 3px)
  orderIds = ['short', 'wide', 'mid', 'tail'];
  for (const fn of subs) fn(fakeMgr.list(), fakeMgr.activeId());
  tabs = queryAll(slot, '.computer-tab');
  const varRects = [
    { left: 0, right: 70, width: 70, top: 0, bottom: 29 },
    { left: 73, right: 213, width: 140, top: 0, bottom: 29 },
    { left: 216, right: 306, width: 90, top: 0, bottom: 29 },
    { left: 309, right: 389, width: 80, top: 0, bottom: 29 },
  ];
  tabs.forEach((tab, i) => { tab.getBoundingClientRect = () => varRects[i]; });

  // Drag 'wide' (index 1, 140px) left by dx = -50 -> 'short' shifts right by dragged width + gap = +143px
  tabs[1].dispatchEvent({ type: 'pointerdown', pointerType: 'mouse', button: 0, pointerId: 2, clientX: 140, clientY: 14 });
  emitWin('pointermove', { pointerId: 2, clientX: 90, clientY: 14, preventDefault() {} });
  assert.equal(tabs[0].style.transform, 'translateX(143px)', 'variable-width sibling shifts by dragged tab width + gap');
  assert.equal(tabs[2].style.transform, 'translateX(0px)');
  assert.equal(tabs[3].style.transform, 'translateX(0px)');

  // Now drag 'wide' right past 'mid' and 'tail' (dx = +160 -> dragLeft = 233 > mid(166, 249)=207.5+4)
  emitWin('pointermove', { pointerId: 2, clientX: 300, clientY: 14, preventDefault() {} });
  assert.equal(tabs[0].style.transform, 'translateX(0px)', 'slot 0 returns home when dragged tab moves right');
  assert.equal(tabs[2].style.transform, 'translateX(-143px)', 'tab 2 shifts left by -(dragWidth + gap)');
  assert.equal(tabs[3].style.transform, 'translateX(-143px)', 'tab 3 shifts left by -(dragWidth + gap)');

  // Cancel drag -> restores order without committing
  const callsBeforeCancel = reorderCalls;
  emitWin('pointercancel', { pointerId: 2 });
  assert.equal(reorderCalls, callsBeforeCancel, 'pointercancel must not commit reorder');
  assert.deepEqual(orderIds, ['short', 'wide', 'mid', 'tail']);
  assert.equal(tabs[2].style.transform, '');
  assert.equal(tabs[3].style.transform, '');

  ui.dispose();
});

test('sidebar refresh counts active watches in running filters and project headers', () => {
  const {doc} = makeMiniDom();
  const task = {
    session_id: 'watch', project_name: 'Tower', status: 'completed', last_error: '本轮报错',
    unread: true, async_watches: [{status: 'active'}],
  };
  const ctx = vm.createContext({
    document: doc, localStorage: {getItem: (key) => key === 'board-list-mode' ? 'project' : null},
    matchMedia: () => ({matches: false}), list: doc.createElement('div'), tasks: [task],
    selected: null, listNotice: '', listSignature: '', uiText: (_key, fallback) => fallback,
  });
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'web/src/legacy/task-list.js'), 'utf8'), ctx);
  ctx.listRow = () => doc.createElement('div');
  ctx.taskRowError = (row) => row.last_error;
  const render = () => ctx.renderList(true);
  const filterCount = (status, badge = '.filter-count') => queryAll(ctx.list, '.status-filter')
    .find((node) => node.dataset.status === status)?.querySelector(badge)?.textContent;
  const projectCount = () => queryAll(ctx.list, '.project-count')[0]?.textContent;
  render();
  assert.equal(filterCount('running'), '1');
  assert.equal(filterCount('unread'), undefined);
  assert.equal(filterCount('running', '.filter-unread-count'), '1');
  assert.equal(projectCount(), '1 · 1 运行');
  task.async_watches[0].status = 'paused_error';
  render();
  assert.equal(filterCount('running'), undefined);
  assert.equal(filterCount('running', '.filter-unread-count'), '1');
  assert.equal(projectCount(), '1');
});

test('cold-open boardSnapshotCache hydrates instantly and uncached initial load shows loading skeleton instead of empty state', async () => {
  const cacheSrc = fs.readFileSync(new URL('../web/src/legacy/message-cache.js', import.meta.url), 'utf8');
  const taskListSrc = fs.readFileSync(new URL('../web/src/legacy/task-list.js', import.meta.url), 'utf8');
  const convSrc = fs.readFileSync(new URL('../web/src/legacy/conversation.js', import.meta.url), 'utf8');

  const ls = new Map();
  const storage = {
    getItem: (k) => (ls.has(k) ? ls.get(k) : null),
    setItem: (k, v) => ls.set(k, String(v)),
    removeItem: (k) => ls.delete(k),
  };
  const { doc } = makeMiniDom();
  const listEl = doc.createElement('div');
  const scope = {
    Map, Set, Array, Object, Number, String, Boolean, JSON, Date, Promise, Math,
    setTimeout, clearTimeout, requestAnimationFrame: (fn) => { fn(); return 1; }, cancelAnimationFrame: () => {},
    document: doc,
    localStorage: storage,
    matchMedia: () => ({ matches: false }),
    $: () => doc.createElement('div'),
    list: listEl,
    messages: doc.createElement('div'),
    tasks: [],
    selected: null,
    draft: null,
    listMode: 'recent',
    hostFilter: 'all',
    statusFilter: 'all',
    showArchived: false,
    taskSearchQuery: '',
    collapsedProjects: new Set(),
    collapsedProjectsKey: 'collapsed',
    listNotice: '',
    listSignature: '',
    rowTitleEditSessionId: null,
    rowTitleEditRequestId: 0,
    rowTitleEditDraft: '',
    rowTitleEditSaving: false,
    rowTitleEditError: '',
    activeSwipeWrap: null,
    initialTasksLoaded: false,
    isRowTitleEditMounted: () => false,
    cancelRowTitleEdit: () => {},
    uiText: (_k, fb) => fb,
    empty: (t) => { const d = doc.createElement('div'); d.className = 'empty'; d.textContent = t; return d; },
    listRows: () => [],
  };
  vm.createContext(scope);
  vm.runInContext(cacheSrc + '\n' + taskListSrc + '\n' + convSrc, scope);

  // 1) Before first /api/sessions lands (initialTasksLoaded=false, tasks=[]), renderList renders animated loading skeleton, NOT empty state!
  scope.renderList();
  assert.equal(listEl.children[0]?.className, 'board-loading-list', 'initial uncached load must render loading skeleton instead of empty text');
  assert.equal(scope.hasListRows(), false);

  // 2) Once initialTasksLoaded=true with genuinely 0 tasks, renderList transitions cleanly to .sidebar-empty
  scope.initialTasksLoaded = true;
  scope.renderList();
  assert.equal(listEl.children[0]?.className, 'sidebar-empty', 'genuinely empty board after load must render empty state');

  // 3) loadingConversationNode renders spinner + shimmer bubbles
  const convLoader = scope.loadingConversationNode('正在加载对话内容…');
  assert.equal(convLoader.className, 'conv-loading-shell');
  assert.ok(queryAll(convLoader, '.board-loading-spinner').length === 1);
  assert.ok(queryAll(convLoader, '.conv-skeleton-bubble').length === 3);

  // 4) boardSnapshotCache persists slim tasks + selected session per computer scope
  const snapCache = scope.createBoardSnapshotCache(storage);
  const lead = {id: 'lead', mention: 'architect', name: '主控架构师', host: 'antigravity', color: '#2563eb',
    model: 'gemini-4-neon-high', enabled: true, can_delegate: true};
  const gate = {status: 'running', round: 1, max_rejections: 2, model: 'gpt-6.2-sol', effort: 'high', host: 'codex'};
  const item = {item_key: 'smoke', text: '启动后通过体检', status: 'passed', source: 'user', evidence: 'HTTP 200'};
  const team = {
    enabled: true, name: '日常开发', mode: 'dynamic', status: 'running', active_role_id: '__final_gate__',
    active_role_name: '终验门禁', active_role_host: 'codex', phase_label: '正在终验', revision_count: 1,
    hosts: ['antigravity', 'codex'],
    roles: [{...lead, prompt: 'private role prompt'},
      {id: 'qa', name: '测试员', enabled: false, prompt: 'private QA prompt'}],
    final_gate_state: {...gate, hard_issues: ['uncached gate details']},
    acceptance_items: [{...item, updated_at: 42}, ...Array.from({length: 60}, (_, i) => ({
      ...item, item_key: 'extra-' + i, text: '字'.repeat(600), evidence: '证'.repeat(900),
    }))],
  };
  snapCache.save('pc:agent-work:', {
    tasks: [{ session_id: 'sid-1', provider: 'antigravity', title: 'tower建设', status: 'running',
      content_stamp: '99:running', hugeBlob: 'x'.repeat(5000), team }],
    selected: 'sid-1',
    installedHosts: { codex: true, claude: false, antigravity: true },
  });
  const loaded = snapCache.load('pc:agent-work:');
  assert.equal(loaded.tasks.length, 1);
  assert.equal(loaded.tasks[0].title, 'tower建设');
  assert.equal(loaded.tasks[0].hugeBlob, undefined, 'cache strips uncached extra fields');
  const {roles, acceptance_items: items, final_gate_state: cachedGate, ...cachedTeam} = loaded.tasks[0].team;
  assert.deepEqual(cachedTeam, {
    slim: true, role_count: 2,
    enabled: true, name: '日常开发', mode: 'dynamic', status: 'running', active_role_id: '__final_gate__',
    active_role_name: '终验门禁', active_role_host: 'codex', phase_label: '正在终验',
    revision_count: 1, hosts: ['antigravity', 'codex'],
  });
  assert.deepEqual(roles, [lead, {
    id: 'qa', mention: 'qa', name: '测试员', host: '', color: '', model: '', enabled: false, can_delegate: false,
  }]);
  assert.deepEqual(cachedGate, gate);
  assert.equal(items.length, 60);
  assert.deepEqual(items[0], item);
  assert.equal(items[59].text.length, 500);
  assert.equal(items[59].evidence.length, 800);
  assert.equal(loaded.selected, 'sid-1');
  assert.deepEqual(loaded.installedHosts, { codex: true, claude: false, antigravity: true });
  snapCache.touchSelected('pc:agent-work:', 'sid-2');
  assert.equal(snapCache.load('pc:agent-work:').selected, 'sid-2');
});

test('mountStatusBar respects showBanner=false so offline page never stacks duplicate banners', async () => {
  const { mountStatusBar } = await import('../web/src/remote/status-bar.js');
  const { doc } = makeMiniDom();
  const conn = {
    status: { state: 'waiting', reason: 'offline', agentOnline: false, agentName: '工作mac', retryAt: Date.now() + 9000 },
    subscribe: () => () => {},
    nudge: () => {},
  };
  const unmount = mountStatusBar(doc, conn, {
    records: [{ agentId: 'a1', agentName: '工作mac' }],
    active: { agentId: 'a1', agentName: '工作mac' },
    showBanner: false,
  });
  assert.equal(doc.querySelector('.tatai-relay-banner'), null, 'showBanner=false must not mount fixed .tatai-relay-banner');
  assert.ok(doc.querySelector('#tatai-relay-status'), 'sidebar status summary still mounts');
  unmount();
});

test('cross-device URL peer matching, initial load, popstate, URL sync, refresh, and unknown/offline graceful handling', async () => {
  const boardPathSrc = fs.readFileSync(path.join(ROOT, 'web/src/legacy/board-path.js'), 'utf8');
  const navSrc = fs.readFileSync(path.join(ROOT, 'web/src/legacy/navigation.js'), 'utf8');
  const switchSrc = fs.readFileSync(path.join(ROOT, 'web/src/legacy/computer-switch.js'), 'utf8');

  const SID_1 = ['11111111', '1111', '4111', '8111', '111111111111'].join('-');
  const SID_2 = ['22222222', '2222', '4222', '8222', '222222222222'].join('-');
  const SID_LOCAL = ['33333333', '3333', '4333', '8333', '333333333333'].join('-');

  const peersList = [
    { id: 'local', kind: 'local', name: '本机电脑', alias: '', slug: 'home-local', state: 'connected' },
    { id: 'DevBox-ID', kind: 'remote', name: 'Linux Work', alias: 'AlphaAlias', slug: 'beta-slug', state: 'connected' },
    { id: 'peer-2', kind: 'remote', name: 'SharedName', alias: 'DevBox-ID', slug: 'alphaalias', state: 'connected' },
    { id: 'peer-3', kind: 'remote', name: 'OnlyNameBox', alias: '', slug: '', state: 'connected' },
    { id: 'peer-offline', kind: 'remote', name: '休眠电脑', alias: 'sleepy', slug: 'sleepy-slug', state: 'offline', reason: 'offline' },
  ];

  function createHarness(initialHref, { desktop = true, delayReady = false } = {}) {
    const parsed = new URL(initialHref, 'http://127.0.0.1:8765');
    const loc = {
      pathname: parsed.pathname,
      search: parsed.search,
    };
    const historyEntries = [{ state: null, url: loc.pathname + loc.search }];
    const historyObj = {
      state: null,
      get length() { return historyEntries.length; },
      replaceState(state, _title, url) {
        const u = new URL(url, 'http://127.0.0.1:8765');
        loc.pathname = u.pathname;
        loc.search = u.search;
        this.state = state;
        historyEntries[historyEntries.length - 1] = { state, url: loc.pathname + loc.search };
      },
      pushState(state, _title, url) {
        const u = new URL(url, 'http://127.0.0.1:8765');
        loc.pathname = u.pathname;
        loc.search = u.search;
        this.state = state;
        historyEntries.push({ state, url: loc.pathname + loc.search });
      },
      back() {},
    };

    let activeId = 'local';
    let currentList = delayReady ? [peersList[0]] : [...peersList];
    let resolveReady;
    const readyPromise = delayReady
      ? new Promise((resolve) => { resolveReady = resolve; })
      : Promise.resolve(currentList);
    const switchListeners = new Set();
    const selectComputerCalls = [];
    const toasts = [];
    const refreshedOn = [];
    const messagesRefreshedOn = [];

    const manager = {
      mode: 'local',
      list: () => currentList,
      activeId: () => activeId,
      active: () => currentList.find((c) => c.id === activeId) || currentList[0],
      isActiveRemote: () => activeId !== 'local',
      whenReady: () => readyPromise,
      subscribe: () => () => {},
      subscribeSwitch: (fn) => { switchListeners.add(fn); return () => switchListeners.delete(fn); },
      async switchTo(id) {
        const prevId = activeId;
        const prev = currentList.find((c) => c.id === prevId) || currentList[0];
        const next = currentList.find((c) => c.id === id) || currentList[0];
        activeId = next.id;
        if (prevId !== activeId) {
          for (const fn of switchListeners) {
            await fn({ id: activeId, prevId, next, prev });
          }
        }
        return next;
      },
      async selectComputer(id) {
        selectComputerCalls.push(id);
        if (id === activeId) return manager.active();
        return await manager.switchTo(id);
      },
    };

    const els = new Map();
    const makeDummy = (id) => ({
      id,
      hidden: false,
      value: '',
      checked: false,
      textContent: '',
      className: '',
      scrollTop: 0,
      children: [],
      classList: {
        _set: new Set(),
        add(...cs) { cs.forEach((c) => this._set.add(c)); },
        remove(...cs) { cs.forEach((c) => this._set.delete(c)); },
        contains(c) { return this._set.has(c); },
        toggle(c, f) { const on = f === undefined ? !this._set.has(c) : !!f; if (on) this._set.add(c); else this._set.delete(c); return on; },
      },
      setAttribute() {},
      append(...items) { this.children.push(...items); },
      replaceChildren(...items) { this.children = items; },
    });
    const $ = (id) => {
      if (!els.has(id)) els.set(id, makeDummy(id));
      return els.get(id);
    };
    const listEl = $('list');
    const messagesEl = $('messages');

    const scope = {
      URLSearchParams,
      encodeURIComponent,
      setTimeout,
      clearTimeout,
      requestAnimationFrame: () => 0,
      cancelAnimationFrame: () => {},
      matchMedia: () => ({ matches: desktop }),
      isMobileLayout: () => !desktop,
      isListVisible: () => true,
      saveListScroll: () => {},
      schedulePromptResize: () => {},
      boardBase: '',
      idPattern: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i,
      location: loc,
      history: historyObj,
      document: {
        visibilityState: 'visible',
        createElement: (tag) => makeDummy(tag),
        addEventListener: () => {},
      },
      Tatai: {
        computers: manager,
        toast: { show: (msg, tone) => toasts.push({ msg, tone }) },
      },
      $,
      list: listEl,
      messages: messagesEl,
      tasks: [],
      selected: null,
      draft: null,
      selectionGeneration: 0,
      messagesAbort: null,
      messagesBusy: null,
      messagesAgain: false,
      refreshBusy: null,
      refreshAgain: false,
      pollTimer: null,
      kickTimer: null,
      eventSource: null,
      liveEvents: false,
      syncFailed: false,
      staleSince: 0,
      shownStamp: null,
      shownRevision: -1,
      renderedCount: 0,
      lastWasProcess: false,
      serverMessages: [],
      fullReload: false,
      followup: null,
      quote: null,
      questionGroups: [],
      questionSignature: '',
      questionConnected: false,
      chosenModel: '',
      chosenEffort: '',
      settingsSignature: '',
      finalOnly: false,
      finalOnlyKey: 'fo:',
      pendingRead: false,
      interruptNotice: '',
      listSignature: '',
      listScrollFrame: 0,
      savedListScrollTop: 0,
      restoringListScroll: false,
      hostFilter: 'all',
      statusFilter: 'all',
      showArchived: false,
      taskSearchQuery: '',
      antigravityStatus: null,
      modelCatalog: [],
      messageNodes: new Map(),
      sessionNodeCaches: new Map(),
      confirmationBySession: new Map(),
      optimisticBySession: new Map(),
      conversationScroller: { reset() {}, keepBottomIfNear() {} },
      promptDrafts: { save() {}, load() { return ''; } },
      clearPendingPhotos: () => {},
      endDraft: () => { scope.draft = null; },
      closeTransientOverlays: () => {},
      renderQuestions: () => {},
      renderList: () => {},
      showCachedConversation: () => {},
      showTask: () => {},
      empty: (t) => ({ textContent: t }),
      connectEvents: () => {},
      schedulePoll: () => {},
      loadModels: () => {},
      loadUsageLimits: () => {},
      loadClaudeUsage: () => {},
      loadAntigravityUsage: () => {},
      refreshMessages: () => { messagesRefreshedOn.push({ computer: activeId, session: scope.selected }); return Promise.resolve(); },
      refreshQuestions: () => Promise.resolve(),
      refreshFollowup: () => Promise.resolve(),
      refreshConfirmation: () => Promise.resolve(),
      refresh: () => { refreshedOn.push({ computer: activeId, session: scope.selected }); return Promise.resolve(); },
    };
    vm.createContext(scope);
    vm.runInContext(boardPathSrc + '\n' + navSrc + '\n' + switchSrc, scope);

    return {
      scope,
      loc,
      manager,
      selectComputerCalls,
      toasts,
      refreshedOn,
      messagesRefreshedOn,
      finishPeersLoad() {
        currentList = [...peersList];
        resolveReady?.(currentList);
      },
    };
  }

  // 1) Matching precedence: exact id > case-insensitive alias > slug > name; ignore empty / local
  {
    const { scope } = createHarness('/');
    assert.equal(scope.matchPeerComputer(peersList, ''), null);
    assert.equal(scope.matchPeerComputer(peersList, '   '), null);
    assert.equal(scope.matchPeerComputer(peersList, 'local'), null);
    assert.equal(scope.matchPeerComputer(peersList, 'LOCAL'), null);
    assert.equal(scope.matchPeerComputer(peersList, 'home-local'), null, 'local computer must not match as remote peer');
    assert.equal(scope.matchPeerComputer(peersList, 'DevBox-ID')?.id, 'DevBox-ID', 'exact id wins over alias');
    assert.equal(scope.matchPeerComputer(peersList, 'devbox-id')?.id, 'peer-2', 'id match is exact; lowercase falls through to alias');
    assert.equal(scope.matchPeerComputer(peersList, 'alphaalias')?.id, 'DevBox-ID', 'case-insensitive alias wins over slug');
    assert.equal(scope.matchPeerComputer(peersList, 'BETA-SLUG')?.id, 'DevBox-ID', 'case-insensitive slug matches');
    assert.equal(scope.matchPeerComputer(peersList, 'onlynamebox')?.id, 'peer-3', 'case-insensitive name matches');
  }

  // 2) Initial load /tasks/<sid>?peer=<alias> waits for computer list, calls selectComputer, locates session, preserves peer
  {
    const h = createHarness('/tasks/' + SID_1 + '?peer=alphaalias', { desktop: false, delayReady: true });
    const job = h.scope.initNavigation();
    assert.equal(h.selectComputerCalls.length, 0, 'must wait for computer list before calling selectComputer');
    assert.equal(h.scope.selected, null, 'must not select remote session on local before switching');
    h.finishPeersLoad();
    const res = await job;
    assert.equal(res.status, 'matched');
    assert.equal(res.switched, true);
    assert.deepEqual(h.selectComputerCalls, ['DevBox-ID']);
    assert.equal(h.manager.activeId(), 'DevBox-ID');
    assert.equal(h.scope.selected, SID_1, 'session must be located on switched remote peer even on mobile');
    assert.equal(h.loc.pathname, '/tasks/' + SID_1);
    assert.equal(new URLSearchParams(h.loc.search).get('peer'), 'DevBox-ID');
    assert.equal(h.messagesRefreshedOn.at(-1)?.computer, 'DevBox-ID');
    assert.equal(h.messagesRefreshedOn.at(-1)?.session, SID_1);
  }

  // 3) Initial load /?peer=<slug>, browse remote session, switch back to local removes peer, refresh retains selection
  {
    const h = createHarness('/?peer=BETA-SLUG', { desktop: true });
    const res = await h.scope.initNavigation();
    assert.equal(res.status, 'matched');
    assert.equal(h.manager.activeId(), 'DevBox-ID');
    assert.equal(new URLSearchParams(h.loc.search).get('peer'), 'DevBox-ID');

    // Browsing a remote session preserves peer in URL
    h.scope.navigateToTask(SID_2);
    assert.equal(h.loc.pathname + h.loc.search, '/?task=' + SID_2 + '&peer=DevBox-ID');

    // Simulating refresh with the synced URL restores both peer and session
    const refreshed = createHarness(h.loc.pathname + h.loc.search, { desktop: true });
    await refreshed.scope.initNavigation();
    assert.equal(refreshed.manager.activeId(), 'DevBox-ID');
    assert.equal(refreshed.scope.selected, SID_2);

    // Switching back to local removes peer from URL
    await h.manager.selectComputer('local');
    assert.equal(h.manager.activeId(), 'local');
    assert.equal(new URLSearchParams(h.loc.search).has('peer'), false);
    assert.equal(h.loc.pathname + h.loc.search, '/');
  }

  // 4) popstate switches peer + positions session, and popstate back to local switches back and removes peer
  {
    const h = createHarness('/');
    h.scope.initNavigation();
    h.loc.pathname = '/tasks/' + SID_2;
    h.loc.search = '?peer=onlynamebox';
    await h.scope.handlePopState();
    assert.equal(h.manager.activeId(), 'peer-3');
    assert.equal(h.scope.selected, SID_2);
    assert.equal(new URLSearchParams(h.loc.search).get('peer'), 'peer-3');

    // Back to local URL
    h.loc.pathname = '/tasks/' + SID_LOCAL;
    h.loc.search = '';
    await h.scope.handlePopState();
    assert.equal(h.manager.activeId(), 'local');
    assert.equal(h.scope.selected, SID_LOCAL);
    assert.equal(new URLSearchParams(h.loc.search).has('peer'), false);
  }

  // 5) Unknown and offline peers notify gracefully without throwing
  {
    const unknown = createHarness('/tasks/' + SID_1 + '?peer=no-such-device');
    const uRes = await unknown.scope.initNavigation();
    assert.equal(uRes.status, 'unknown');
    assert.equal(unknown.manager.activeId(), 'local');
    assert.equal(unknown.selectComputerCalls.length, 0);
    assert.ok(unknown.toasts.some((t) => t.msg.includes('no-such-device')));

    const offline = createHarness('/tasks/' + SID_1 + '?peer=sleepy');
    const oRes = await offline.scope.initNavigation();
    assert.equal(oRes.status, 'offline');
    assert.equal(offline.manager.activeId(), 'peer-offline');
    assert.equal(offline.scope.selected, SID_1);
    assert.ok(offline.toasts.some((t) => t.msg.includes('离线')));
  }

  // 6) local-manager whenReady() resolves after initial /api/peers and does not let stale sessionStorage override URL ?peer=
  {
    const stored = new Map([['tatai.local.activeComputer', 'peer-2']]);
    const storage = {
      getItem: (k) => (stored.has(k) ? stored.get(k) : null),
      setItem: (k, v) => stored.set(k, String(v)),
      removeItem: (k) => stored.delete(k),
    };
    const prevLoc = globalThis.location;
    globalThis.location = { pathname: '/tasks/' + SID_1, search: '?peer=alphaalias' };
    try {
      const mgr = createLocalComputerManager({
        directFetch: async () => ({
          ok: true,
          status: 200,
          json: async () => ({ local: peersList[0], peers: peersList.slice(1) }),
        }),
        localTransport: { kind: 'local' },
        net: { isRelay: false, use() {} },
        storage,
      });
      mgr.start();
      const readyList = await mgr.whenReady();
      assert.equal(readyList.length, peersList.length);
      assert.equal(mgr.activeId(), 'local', 'URL ?peer= must prevent restoreSaved from switching to a different stored computer');
      assert.equal(typeof mgr.selectComputer, 'function');
      mgr.dispose();
    } finally {
      globalThis.location = prevLoc;
    }
  }
});

test('remote background focus skips running and read ordinary rows, keeps settled primary and final replies', () => {
  const scope=vm.createContext({Tatai:{computers:{mode:'local'}}});
  vm.runInContext(fs.readFileSync(path.join(ROOT,'web/src/legacy/computer-switch.js'),'utf8'),scope);
  const rows=[
    {session_id:'primary',status:'completed'},
    {session_id:'read',status:'completed'},
    ...['running','starting','launching'].map(status=>({session_id:status,status,unread:true})),
    {session_id:'team-running',status:'completed',unread:true,team:{enabled:true,status:'running'}},
    {session_id:'draft',status:'completed',unread:true,is_draft_creating:true},
    {session_id:'done',status:'completed',unread:true},
    {session_id:'input',status:'running',needs_input:true},
    {session_id:'approval',status:'running',pending_approvals:'1'},
    {session_id:'awaiting',status:'running',awaiting:'question'},
    {session_id:'paused',status:'running',team:{enabled:true,status:'paused_checkpoint'}},
    {session_id:'fuse',status:'completed',team:{enabled:true,final_gate_state:{status:'fuse_warning'}}},
    {session_id:'transition',status:'completed'},
  ];
  const snapshot={selected:'primary',tasks:rows};
  const previous={tasks:[{session_id:'transition',status:'running'}]};
  const ids=(compId)=>Array.from(scope.backgroundFocusTasks(snapshot,previous,compId),task=>task.session_id);
  assert.deepEqual(ids('peer'),['primary','done','input','approval','awaiting','paused','fuse','transition']);
  assert.equal(ids('local').length,10,'local direct retains its old focus limit');
  assert.ok(ids('local').includes('running'));
  scope.Tatai.computers.mode='relay';
  assert.deepEqual(ids('local'),ids('peer'),'relay applies remote policy to every source');
  snapshot.selected='running';
  assert.ok(!ids('peer').includes('running'),'a running primary is not an exception');
  snapshot.tasks=[];
  assert.deepEqual(ids('peer'),[]);
});

test('remote background focus is capped at eight settled replies and does not prefetch changed read history', () => {
  const scope=vm.createContext({Tatai:{computers:{mode:'relay'}}});
  vm.runInContext(fs.readFileSync(path.join(ROOT,'web/src/legacy/computer-switch.js'),'utf8'),scope);
  const rows=Array.from({length:12},(_,i)=>({session_id:'done-'+i,status:'completed',unread:true,updated_at:i}));
  rows.push({session_id:'read',status:'completed',content_stamp:'new'});
  const result=scope.backgroundFocusTasks({tasks:rows,selected:'done-0'},
    {tasks:[{session_id:'read',status:'completed',content_stamp:'old'}]},'peer');
  assert.equal(result.length,8);
  assert.equal(result[0].session_id,'done-0');
  assert.ok(result.every(task=>task.unread));
});
