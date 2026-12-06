// Multi-Computer E2EE Pool for the Remote Web Shell (`shell.js`).
// Manages warm RelayConnection + RelayTransport instances across multiple paired computers,
// providing zero-reload hot-swap switching, background online/activity presence, custom aliases,
// in-board 6-digit PIN binding, and graceful removal.

import {createRelayTransport} from '../net/relay.js';
import {applyComputerOrder, normalizeOrderList, ordersEqual, readSavedOrder, writeSavedOrder} from '../computers/order.js';
import {normalizeSlug} from '../relay/envelope.js';
import {RelayConnection} from './connection.js';
import {findBoardBaseMeta, openLink} from './link.js';
import {defaultDeviceName} from './pairing.js';
import {pinErrorMessage, unlockDeviceWithPin} from './pin-unlock.js';
import {forgetActive, listRecords, recordProblem, rememberActive, rememberSlugMap} from './records.js';

const ALIAS_STORAGE_KEY = 'tatai.computer.aliases';
const MAX_WARM_CONNECTIONS = 4;
const BG_PROBE_INTERVAL_MS = 30000;
const MAX_KNOWN_COMPUTERS = 24;

function relayOrigin(url) {
  try {
    const parsed = new URL(url);
    if (parsed.username || parsed.password || parsed.search || parsed.hash) return '';
    if (parsed.protocol === 'ws:') parsed.protocol = 'http:';
    if (parsed.protocol === 'wss:') parsed.protocol = 'https:';
    if (!['http:', 'https:'].includes(parsed.protocol)) return '';
    return parsed.origin + parsed.pathname.replace(/\/v1\/client$/, '').replace(/\/+$/, '');
  } catch {
    return '';
  }
}

function readAliases(storage) {
  try {
    const raw = storage?.getItem?.(ALIAS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

function writeAliases(storage, map) {
  try {
    storage?.setItem?.(ALIAS_STORAGE_KEY, JSON.stringify(map));
  } catch {}
}

function extractSlugInput(raw) {
  const text = String(raw || '').trim();
  if (!text) return '';
  if (text.includes('://')) {
    try {
      const u = new URL(text);
      const segs = u.pathname.split('/').filter(Boolean);
      return segs.length ? segs[segs.length - 1].toLowerCase() : '';
    } catch {
      return '';
    }
  }
  const clean = text.replace(/^\/+|\/+$/g, '');
  if (clean.includes('/')) return clean.split('/').pop().toLowerCase();
  return clean.toLowerCase();
}

export function createComputerPool({
  endpoint,
  keys,
  doc = globalThis.document,
  win = globalThis,
  relayBase = '',
  initialScopeId = '',
  primaryConnection,
  primaryTransport,
  net,
  unlock = unlockDeviceWithPin,
  onActiveConnectionChange = null,
  onEmpty = null,
} = {}) {
  const storage = (() => {
    try { return win.localStorage; } catch { return null; }
  })();
  const aliases = readAliases(storage);
  let savedOrder = readSavedOrder(storage);
  const entryPrefsTs = new Map();
  const entries = new Map();
  const discoveriesBySource = new Map();
  const currentRelay = relayOrigin(endpoint);
  const order = [];
  const listeners = new Set();
  const switchListeners = new Set();

  let activeId = null;
  let scopeHint = typeof initialScopeId === 'string' ? initialScopeId : '';
  let primaryUsed = false;
  let probeTimer = 0;
  let switchSeq = 0;
  let resolveReady = null;
  const readyPromise = new Promise((resolve) => { resolveReady = resolve; });
  function markReady(id = '') {
    if (resolveReady) {
      const fn = resolveReady;
      resolveReady = null;
      fn(id);
    }
  }

  function displayNameOf(entry) {
    const custom = (aliases[entry.id] || entry.record?.alias || '').trim();
    const agent = entry.connection?.status?.agentName || entry.record?.agentName || entry.record?.slug || '我的电脑';
    return custom || agent;
  }

  function toPublicItem(entry) {
    const st = entry.connection?.status || {state: 'idle', reason: null};
    let state = st.state || 'idle';
    if (state === 'waiting' && st.reason === 'offline') state = 'offline';
    if (state === 'stopped' && (st.reason === 'revoked' || st.reason === 'keyLost')) state = st.reason;
    const agentName = st.agentName || entry.record?.agentName || entry.record?.slug || '我的电脑';
    return {
      id: entry.id,
      kind: 'remote',
      name: displayNameOf(entry),
      agentName,
      alias: (aliases[entry.id] || entry.record?.alias || '').trim(),
      slug: entry.record?.slug || '',
      relayUrl: '',
      state,
      reason: st.reason || null,
      retryAt: Number(st.retryAt) || 0,
      pairedAt: entry.record?.pairedAt || 0,
      totalCount: entry.metrics.total,
      runningCount: entry.metrics.running,
      unreadCount: entry.metrics.unread,
      pendingCount: entry.metrics.pending,
      attentionCount: entry.metrics.attention,
    };
  }

  function list() {
    const raw = order.map((id) => entries.get(id)).filter(Boolean).map(toPublicItem);
    const seen = new Set(entries.keys());
    let count = 0;
    for (const computers of discoveriesBySource.values()) {
      for (const item of computers) {
        if (seen.has(item.id) || count >= MAX_KNOWN_COMPUTERS) continue;
        raw.push(item);
        seen.add(item.id);
        count++;
      }
    }
    return applyComputerOrder(raw, savedOrder.order, (item) => item.id);
  }

  function readDiscoveries(raw, sourceId) {
    const computers = [];
    const seen = new Set([sourceId]);
    for (const record of raw.slice(0, MAX_KNOWN_COMPUTERS)) {
      const id = normalizeOrderList([record?.agent_id])[0];
      if (!id || seen.has(id)) continue;
      let slug;
      try { slug = normalizeSlug(record.slug); } catch { continue; }
      // This browser's pairing connection is scoped to the shell's own relay.
      if (record.relay_url && relayOrigin(record.relay_url) !== currentRelay) continue;
      const alias = typeof record.alias === 'string' ? record.alias.trim().slice(0, 48) : '';
      const agentName = typeof record.agent_name === 'string' ? record.agent_name.trim().slice(0, 96) : '';
      computers.push({id, slug, alias, agentName, name: alias || agentName || slug,
        kind: 'discovered', state: 'unpaired', needsUnlock: true, relayUrl: currentRelay});
      seen.add(id);
    }
    return computers;
  }

  async function pushKnownComputers(entry) {
    if (entry.connection?.status?.state !== 'connected' || typeof entry.transport?.request !== 'function') return;
    const known = [];
    for (const peer of entries.values()) {
      if (peer.id === entry.id || !peer.record.slug) continue;
      const item = toPublicItem(peer);
      known.push({
        agent_id: item.id,
        slug: item.slug,
        alias: item.alias.slice(0, 48),
        agent_name: item.agentName.slice(0, 96),
        relay_url: currentRelay,
        paired_at: item.pairedAt / 1000,
      });
      if (known.length === MAX_KNOWN_COMPUTERS) break;
    }
    if (!known.length) return;
    const body = JSON.stringify({known_computers: known});
    if (entry.knownComputersBody === body) return;
    entry.knownComputersBody = body;
    try {
      const res = await entry.transport.request('/api/ui-preferences', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body,
      });
      if (res?.ok) return;
    } catch {}
    // Retry a failed update on reconnect without undoing a newer in-flight update.
    if (entry.knownComputersBody === body) entry.knownComputersBody = '';
  }

  function pushOrderToEntry(entry, orderList, updatedAt) {
    if (!entry || entry.connection?.status?.state !== 'connected' || typeof entry.transport?.request !== 'function') return;
    try {
      Promise.resolve(entry.transport.request('/api/ui-preferences', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({computer_order: orderList, computer_order_updated_at: updatedAt}),
      })).then((res) => {
        if (res?.ok) entryPrefsTs.set(entry.id, updatedAt);
      }).catch(() => {});
    } catch {}
  }

  function syncPreferences(prefs, sourceEntryId = '') {
    if (!prefs || typeof prefs !== 'object') return false;
    let changed = false;
    if (entries.has(sourceEntryId) && Array.isArray(prefs.known_computers)) {
      const incoming = readDiscoveries(prefs.known_computers, sourceEntryId);
      const previous = discoveriesBySource.get(sourceEntryId) || [];
      if (JSON.stringify(incoming) !== JSON.stringify(previous)) {
        if (incoming.length) discoveriesBySource.set(sourceEntryId, incoming);
        else discoveriesBySource.delete(sourceEntryId);
        changed = true;
      }
    }
    const remoteOrder = normalizeOrderList(prefs.computer_order);
    const remoteTs = Number(prefs.computer_order_updated_at);
    const cleanTs = Number.isFinite(remoteTs) && remoteTs > 0 ? Math.floor(remoteTs) : 0;
    if (sourceEntryId) entryPrefsTs.set(sourceEntryId, cleanTs);

    if (cleanTs > savedOrder.updatedAt && remoteOrder.length) {
      changed = !ordersEqual(savedOrder.order, remoteOrder) || changed;
      savedOrder = {order: remoteOrder, updatedAt: cleanTs};
      writeSavedOrder(storage, remoteOrder, cleanTs);
      for (const entry of entries.values()) {
        if (entry.id !== sourceEntryId && entry.connection?.status?.state === 'connected' && (entryPrefsTs.get(entry.id) || 0) < cleanTs) {
          pushOrderToEntry(entry, remoteOrder, cleanTs);
        }
      }
    } else if (savedOrder.updatedAt > cleanTs && savedOrder.order.length && sourceEntryId) {
      const target = entries.get(sourceEntryId);
      if (target) pushOrderToEntry(target, savedOrder.order, savedOrder.updatedAt);
    }
    if (changed) notify();
    return changed;
  }

  function reorder(orderedIds) {
    const known = list().map((item) => item.id);
    const nextOrder = normalizeOrderList([
      ...(Array.isArray(orderedIds) ? orderedIds : []),
      ...known,
    ]);
    if (!nextOrder.length) return list();
    const now = Math.max(Date.now(), (savedOrder.updatedAt || 0) + 1);
    savedOrder = {order: nextOrder, updatedAt: now};
    writeSavedOrder(storage, nextOrder, now);
    notify();
    for (const entry of entries.values()) {
      if (entry.connection?.status?.state === 'connected') {
        pushOrderToEntry(entry, nextOrder, now);
      }
    }
    return list();
  }

  function notify() {
    const snap = list();
    for (const fn of listeners) {
      try { fn(snap, activeId); } catch {}
    }
  }

  function ensureEntry(record, {usePrimary = false} = {}) {
    if (!record?.agentId) return null;
    const id = record.agentId;
    let entry = entries.get(id);
    if (entry) {
      entry.record = {...entry.record, ...record};
      return entry;
    }
    let conn;
    let tr;
    if (usePrimary && !primaryUsed && primaryConnection && primaryTransport) {
      primaryUsed = true;
      conn = primaryConnection;
      tr = primaryTransport;
    } else {
      conn = new RelayConnection({url: endpoint, store: keys});
      tr = createRelayTransport({connection: conn, document: doc});
    }
    entry = {
      id,
      record: {...record},
      connection: conn,
      transport: tr,
      started: false,
      lastUsedAt: Date.now(),
      metrics: {total: 0, running: 0, unread: 0, pending: 0, attention: 0},
    };
    conn.subscribe((status) => {
      if (status.agentName && entry.record.agentName !== status.agentName) {
        entry.record.agentName = status.agentName;
      }
      notify();
      if (status.state === 'connected' && !status.recovering) {
        pushKnownComputers(entry);
        if (entry.id !== activeId) probeBackgroundEntry(entry);
      }
    });
    entries.set(id, entry);
    if (!order.includes(id)) order.push(id);
    return entry;
  }

  async function probeBackgroundEntry(entry) {
    if (!entry || entry.id === activeId || entry.connection?.status?.state !== 'connected') return;
    try {
      const res = await entry.transport.request('/api/sessions', {method: 'GET'});
      if (!res?.ok || entry.id === activeId || entry.connection?.status?.state !== 'connected') return;
      const data = await res.json();
      if (entry.id === activeId || entry.connection?.status?.state !== 'connected') return;
      const sessions = Array.isArray(data?.sessions) ? data.sessions : [];
      const active = sessions.filter((s) => s && !s.board_archived);
      const isPending = (s) => Boolean(
        s.needs_approval
        || Number(s.pending_approvals || 0) > 0
        || s.awaiting === 'question'
        || (s.status === 'running' && s.needs_input)
      );
      entry.metrics = {
        total: active.length,
        running: active.filter((s) => s.status === 'running' && !isPending(s)).length,
        unread: active.filter((s) => s.unread).length,
        pending: active.filter(isPending).length,
        attention: active.filter((s) => Boolean(
          s.unread || s.needs_approval || Number(s.pending_approvals || 0) > 0 || s.awaiting || s.needs_input
        )).length,
      };
      if (data?.ui_preferences && typeof data.ui_preferences === 'object') {
        syncPreferences(data.ui_preferences, entry.id);
      }
      notify();
    } catch {
      // background probe is strictly best-effort
    }
  }

  function startWarmConnections() {
    // Keep active + up to (MAX_WARM_CONNECTIONS - 1) most-recently-used peers warm.
    const sorted = [...entries.values()].sort((a, b) => {
      if (a.id === activeId) return -1;
      if (b.id === activeId) return 1;
      return (b.lastUsedAt || 0) - (a.lastUsedAt || 0);
    });
    sorted.forEach((entry, idx) => {
      if (idx < MAX_WARM_CONNECTIONS) {
        if (!entry.started) {
          entry.started = true;
          entry.connection.start(entry.id);
        }
      }
    });
  }

  function updateBrowserUrl(record) {
    const slug = record?.slug || '';
    const target = slug ? `${relayBase}/${slug}/` : `${relayBase}/`;
    try {
      const meta = findBoardBaseMeta(doc);
      if (meta?.setAttribute) meta.setAttribute('content', slug ? `${relayBase}/${slug}` : relayBase);
      if (win.history?.replaceState && win.location?.pathname !== target) {
        win.history.replaceState(win.history.state, '', target);
      }
    } catch {}
  }

  function init(activeRecord, allRecords = []) {
    const valid = (allRecords || []).filter((r) => r && !recordProblem(r));
    if (activeRecord && !valid.some((r) => r.agentId === activeRecord.agentId)) {
      valid.unshift(activeRecord);
    }
    const activeEntry = ensureEntry(activeRecord, {usePrimary: true});
    for (const rec of valid) {
      if (rec.agentId !== activeRecord.agentId) ensureEntry(rec);
    }
    activeId = activeEntry.id;
    scopeHint = activeId;
    activeEntry.lastUsedAt = Date.now();
    rememberActive(activeId, storage);
    rememberSlugMap([...entries.values()].map((e) => e.record), storage);
    markReady(activeId);
    onActiveConnectionChange?.(activeEntry.connection, activeEntry.record);
    startWarmConnections();
    for (const entry of entries.values()) pushKnownComputers(entry);
    if (!probeTimer && typeof win.setInterval === 'function') {
      probeTimer = win.setInterval(() => {
        for (const entry of entries.values()) {
          if (entry.id !== activeId && entry.connection?.status?.state === 'connected') {
            probeBackgroundEntry(entry);
          }
        }
      }, BG_PROBE_INTERVAL_MS);
    }
    notify();
    return toPublicItem(activeEntry);
  }

  async function switchTo(targetId) {
    const nextEntry = entries.get(targetId);
    if (!nextEntry) return null;
    if (targetId === activeId) {
      nextEntry.connection.nudge?.();
      return toPublicItem(nextEntry);
    }
    const prevId = activeId;
    const prevEntry = entries.get(prevId);
    const prevPub = prevEntry ? toPublicItem(prevEntry) : null;

    activeId = targetId;
    nextEntry.lastUsedAt = Date.now();
    rememberActive(activeId);

    // Restart connection cleanly if it was previously stopped/revoked after re-bind.
    if (!nextEntry.started) {
      nextEntry.started = true;
      nextEntry.connection.start(nextEntry.id);
    } else if (nextEntry.connection.status.state === 'waiting') {
      nextEntry.connection.nudge();
    }

    net.use(nextEntry.transport);
    onActiveConnectionChange?.(nextEntry.connection, nextEntry.record);
    updateBrowserUrl(nextEntry.record);
    const nextPub = toPublicItem(nextEntry);
    notify();

    const mySeq = ++switchSeq;
    const detail = {id: activeId, prevId, next: nextPub, prev: prevPub};
    for (const fn of switchListeners) {
      if (mySeq !== switchSeq) break;
      try { await fn(detail); } catch {}
    }
    return nextPub;
  }

  async function bind({slug, pin, alias = '', expectedAgentId = ''}) {
    const cleanSlug = extractSlugInput(slug);
    if (!cleanSlug) {
      const err = new Error('请填写有效的专属链接或后缀');
      err.userMessage = err.message;
      throw err;
    }
    const deviceName = defaultDeviceName(win.navigator?.userAgent ?? '', {
      touch: (win.navigator?.maxTouchPoints ?? 0) > 1,
    });
    let record;
    try {
      record = await unlock({
        slug: cleanSlug,
        pin,
        expectedAgentId,
        deviceName,
        shellBase: relayBase,
        store: keys,
        openLink: ({store}) => openLink({url: endpoint, store}),
      });
    } catch (err) {
      if (!err?.userMessage) {
        const wrapped = new Error(pinErrorMessage(err));
        wrapped.userMessage = wrapped.message;
        throw wrapped;
      }
      throw err;
    }
    const cleanAlias = String(alias || '').trim().slice(0, 48);
    if (cleanAlias) {
      aliases[record.agentId] = cleanAlias;
      writeAliases(storage, aliases);
    }
    // If re-authenticating an existing agent whose old connection stopped, rebuild its connection.
    const existing = entries.get(record.agentId);
    if (existing) {
      try { existing.connection.stop('replaced'); } catch {}
      try { existing.transport.dispose(); } catch {}
      entries.delete(record.agentId);
    }
    const entry = ensureEntry(record);
    rememberSlugMap([...entries.values()].map((e) => e.record), storage);
    await switchTo(entry.id);
    for (const peer of entries.values()) pushKnownComputers(peer);
    return toPublicItem(entry);
  }

  async function rename(id, alias) {
    const entry = entries.get(id);
    if (!entry) return null;
    const clean = String(alias || '').trim().slice(0, 48);
    if (clean) aliases[id] = clean;
    else delete aliases[id];
    writeAliases(storage, aliases);
    notify();
    for (const peer of entries.values()) pushKnownComputers(peer);
    return toPublicItem(entry);
  }

  async function remove(id) {
    const entry = entries.get(id);
    if (!entry) return false;
    try { entry.connection.stop('removed'); } catch {}
    try { entry.transport.dispose(); } catch {}
    entries.delete(id);
    discoveriesBySource.delete(id);
    const idx = order.indexOf(id);
    if (idx >= 0) order.splice(idx, 1);
    delete aliases[id];
    writeAliases(storage, aliases);
    rememberSlugMap([...entries.values()].map((e) => e.record), storage);
    await keys.delete(id).catch(() => {});

    if (activeId === id) {
      forgetActive();
      const nextId = order[0] || null;
      if (nextId) {
        await switchTo(nextId);
      } else {
        activeId = null;
        notify();
        onEmpty?.();
      }
    } else {
      notify();
    }
    return true;
  }

  function reconnect(id) {
    const entry = entries.get(id || activeId);
    entry?.connection?.nudge?.();
    return entry ? toPublicItem(entry) : null;
  }

  function nudgeAll() {
    for (const entry of entries.values()) {
      if (entry.started) entry.connection.nudge?.();
    }
  }

  function resumeAll(options) {
    const active = entries.get(activeId);
    for (const entry of entries.values()) {
      if (entry.started && entry !== active) entry.connection.resume(options);
    }
    // Background connections must not hold up the active board's refresh.
    return (active?.connection || primaryConnection).resume(options);
  }

  function reportMetrics(id, {total = 0, running = 0, unread = 0, pending = 0, attention = undefined} = {}) {
    const entry = entries.get(id);
    if (!entry) return;
    const nextAttention = attention !== undefined && Number.isFinite(Number(attention))
      ? Math.max(0, Math.floor(Number(attention)))
      : (unread + pending);
    if (
      entry.metrics.total === total
      && entry.metrics.running === running
      && entry.metrics.unread === unread
      && entry.metrics.pending === pending
      && entry.metrics.attention === nextAttention
    ) return;
    entry.metrics = {total, running, unread, pending, attention: nextAttention};
    notify();
  }

  function reportActiveMetrics(metrics = {}) {
    reportMetrics(activeId, metrics);
  }

  async function syncRecordsFromStore() {
    const fresh = await listRecords(keys).catch(() => []);
    for (const rec of fresh) {
      if (!recordProblem(rec) && !entries.has(rec.agentId)) {
        ensureEntry(rec);
      }
    }
    for (const entry of entries.values()) pushKnownComputers(entry);
    notify();
  }

  function dispose() {
    if (probeTimer) {
      win.clearInterval?.(probeTimer);
      probeTimer = 0;
    }
    for (const entry of entries.values()) {
      try { entry.connection.stop('disposed'); } catch {}
      try { entry.transport.dispose(); } catch {}
    }
    entries.clear();
    discoveriesBySource.clear();
  }

  return {
    mode: 'relay',
    canCustomizeRelay: false,
    defaultRelayUrl: () => '',
    init,
    list,
    active: () => {
      const e = entries.get(activeId);
      return e ? toPublicItem(e) : null;
    },
    activeId: () => activeId,
    cacheScopeId: () => activeId || scopeHint || '',
    whenReady: () => readyPromise,
    markReady,
    activeConnection: () => entries.get(activeId)?.connection || primaryConnection,
    isActiveRemote: () => true,
    switchTo,
    reorder,
    syncPreferences,
    bind,
    rename,
    remove,
    reconnect,
    nudgeAll,
    resumeAll,
    refreshPeers: syncRecordsFromStore,
    transportFor(id) {
      const entry = entries.get(id);
      if (!entry || entry.connection?.status?.state !== 'connected') return null;
      return entry.transport;
    },
    reportMetrics,
    reportActiveMetrics,
    subscribe(fn) {
      if (typeof fn !== 'function') return () => {};
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
    subscribeSwitch(fn) {
      if (typeof fn !== 'function') return () => {};
      switchListeners.add(fn);
      return () => switchListeners.delete(fn);
    },
    dispose,
  };
}
