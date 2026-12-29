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
const MAX_WARM_CONNECTIONS = 8;
const BG_PROBE_INTERVAL_MS = 60000;
const BG_METRICS_FRESH_MS = 55000;
const EVENT_ERROR_GRACE_MS = 5000;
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
  hiddenSseGraceMs = 15000,
  primaryConnection,
  primaryTransport,
  tabRelay = null,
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
  const eventListeners = new Set();
  const mirrorListeners = new Set();
  const setEventTimer = (fn) => (win.setTimeout || globalThis.setTimeout).call(win, fn, EVENT_ERROR_GRACE_MS);
  const clearEventTimer = (timer) => (win.clearTimeout || globalThis.clearTimeout).call(win, timer);

  let activeId = null;
  let scopeHint = typeof initialScopeId === 'string' ? initialScopeId : '';
  let primaryUsed = false;
  let probeTimer = 0;
  let backgroundProbesPaused = false;
  let disposed = false;
  let hiddenSseTimer = null;
  let hiddenSsePaused = false;
  const cancelHiddenSse = () => {
    if (hiddenSseTimer !== null) (win.clearTimeout || globalThis.clearTimeout).call(win, hiddenSseTimer);
    hiddenSseTimer = null;
    if (doc?.visibilityState !== 'hidden') hiddenSsePaused = false;
  };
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
      recovering: Boolean(st.recovering),
      recoveryUntil: Number(st.recoveryUntil) || 0,
      code: st.code ?? null,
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

  function dispatchEvent(detail) {
    for (const fn of [...eventListeners]) {
      try { fn(detail)?.catch?.(() => {}); } catch {}
    }
  }

  function clearEventError(entry) {
    if (entry.eventErrorTimer == null) return;
    clearEventTimer(entry.eventErrorTimer);
    entry.eventErrorTimer = null;
  }

  function setEventsLive(entry, live) {
    if (Boolean(entry.eventsLive) === live) return;
    entry.eventsLive = live;
    dispatchEvent({id: entry.id, source: 'status', live,
      connected: entry.connection?.status?.state === 'connected'});
  }

  function closeEvents(entry) {
    clearEventError(entry);
    const source = entry.eventSource;
    entry.eventSource = null;
    entry.lastEventAt = 0;
    setEventsLive(entry, false);
    source?.close?.();
  }

  function ensureEvents(entry) {
    if (hiddenSsePaused && doc?.visibilityState === 'hidden' && entry.id !== activeId) return;
    if (!entry.started || entry.connection?.status?.state !== 'connected' || entry.eventSource) return;
    const transport = entry.transport;
    if (typeof transport?.events !== 'function' || (transport.canStream && !transport.canStream())) return;
    let source;
    try { source = transport.events('/api/events'); } catch { return; }
    if (!source) return;
    entry.eventSource = source;
    let pendingDelta = null;
    let recovering = entry.eventToken !== undefined;
    const markLive = () => {
      if (entry.eventSource !== source) return;
      entry.lastEventAt = Date.now();
      clearEventError(entry);
      setEventsLive(entry, true);
      abortBackgroundProbe(entry);
    };
    source.onopen = markLive;
    source.addEventListener?.('ping', markLive);
    source.addEventListener?.('delta', (event) => {
      if (entry.eventSource !== source) return;
      pendingDelta = null;
      try { pendingDelta = JSON.parse(event.data); } catch {}
    });
    source.onmessage = (event) => {
      if (entry.eventSource !== source) return;
      markLive();
      updateBrokerMetrics(entry);
      const dot = event.data.lastIndexOf('.');
      const suffix = event.data.slice(dot + 1);
      const seq = dot >= 0 && /^\d+$/.test(suffix) ? Number(suffix) : NaN;
      const changedSids = !recovering && Number.isSafeInteger(seq) && pendingDelta?.seq === seq
        && Array.isArray(pendingDelta.sids) && pendingDelta.sids.every(sid => typeof sid === 'string' && sid)
        ? pendingDelta.sids : null;
      pendingDelta = null;
      const unchanged = event.data === entry.eventToken;
      const resumed = recovering;
      recovering = false;
      if (unchanged && !resumed) return;
      const initial = entry.eventToken === undefined;
      entry.eventToken = event.data;
      dispatchEvent({id: entry.id, token: event.data, source: unchanged ? 'resume' : 'sse',
        connected: true, initial, changedSids});
    };
    source.onerror = () => {
      if (entry.eventSource !== source) return;
      pendingDelta = null;
      recovering = entry.eventToken !== undefined;
      if (entry.eventErrorTimer != null) return;
      entry.eventErrorTimer = setEventTimer(() => {
        entry.eventErrorTimer = null;
        setEventsLive(entry, false);
        if (source.readyState === 2) closeEvents(entry);
      });
    };
    if (source.readyState === 1) markLive();
  }

  function ensureActiveEvents({reconnect = false} = {}) {
    const entry = entries.get(activeId);
    if (!entry) return;
    if (reconnect) closeEvents(entry);
    ensureEvents(entry);
  }

  function activeEventsStale(maxIdleMs = 20000) {
    const entry = entries.get(activeId);
    return Boolean(entry?.connection?.status?.state === 'connected'
      && (!entry.eventsLive || !entry.eventSource
        || (entry.lastEventAt > 0 && Date.now() - entry.lastEventAt > maxIdleMs)));
  }

  function ensureEntry(record, {usePrimary = false} = {}) {
    if (!record?.agentId) return null;
    const id = record.agentId;
    let entry = entries.get(id);
    if (entry) {
      entry.record = {...entry.record, ...record};
      return entry;
    }
    entry = {
      id,
      record: {...record},
      started: false,
      lastEventAt: 0,
      lastUsedAt: Date.now(),
      metricsAt: -Infinity,
      metricsProbe: null,
      metrics: {total: 0, running: 0, unread: 0, pending: 0, attention: 0},
    };
    entries.set(id, entry);
    if (!order.includes(id)) order.push(id);
    if (usePrimary) attachConnection(entry, true);
    return entry;
  }

  function attachConnection(entry, usePrimary = false) {
    if (entry.connection) return;
    if (usePrimary && !primaryUsed && primaryConnection && primaryTransport) {
      primaryUsed = true;
      entry.connection = primaryConnection;
      entry.transport = primaryTransport;
    } else if (tabRelay) {
      const {connection, transport} = tabRelay.createManagedRelay();
      entry.connection = connection;
      entry.transport = transport;
    } else {
      entry.connection = new RelayConnection({url: endpoint, store: keys});
      entry.transport = createRelayTransport({connection: entry.connection, document: doc});
    }
    entry.unsubscribe = entry.connection.subscribe((status) => {
      if (status.state === 'connected') {
        ensureEvents(entry);
      } else {
        closeEvents(entry);
        abortBackgroundProbe(entry);
      }
      if (status.agentName && entry.record.agentName !== status.agentName) {
        entry.record.agentName = status.agentName;
      }
      notify();
      if (status.state === 'connected' && !status.recovering) {
        pushKnownComputers(entry);
        if (!entry.eventSource) probeBackgroundEntry(entry);
      }
    });
  }

  function releaseConnection(entry, reason) {
    closeEvents(entry);
    abortBackgroundProbe(entry);
    entry.unsubscribe?.();
    try { entry.connection?.stop(reason, entry.id); } catch {}
    try { entry.transport?.dispose(); } catch {}
    entry.connection = null;
    entry.transport = null;
    entry.unsubscribe = null;
    entry.started = false;
    entry.eventToken = undefined;
    entry.knownComputersBody = '';
  }

  function updateBrokerMetrics(entry) {
    const broker = entry.connection?.broker;
    if (!broker?.hasGrant() || !broker.isTopicLive('board:summary')) return false;
    const data = broker.getCachedJson('board:summary');
    if (!data) return false;
    const unread = data.unread_count ?? 0, pending = data.pending_count ?? data.needs_action_count ?? 0;
    reportMetrics(entry.id, {total: data.total_count ?? 0,
      running: data.active_running_count ?? data.running_count ?? 0, unread, pending,
      attention: data.attention_count ?? unread + pending});
    return true;
  }

  function probeBackgroundEntry(entry, {force = false} = {}) {
    if (!backgroundProbesPaused && doc?.visibilityState !== 'hidden' && updateBrokerMetrics(entry)) return;
    const eligible = () => entry && entries.get(entry.id) === entry && entry.id !== activeId
      && entry.connection?.status?.state === 'connected'
      && entry.eventsLive !== true
      && mirrorListeners.size === 0 && !backgroundProbesPaused && doc?.visibilityState !== 'hidden';
    if (!eligible()) return;
    if (entry.metricsProbe) return entry.metricsProbe.promise;
    if (!force && Date.now() - entry.metricsAt < BG_METRICS_FRESH_MS) return;

    const AbortCtrl = win?.AbortController || globalThis.AbortController;
    const controller = typeof AbortCtrl === 'function' ? new AbortCtrl() : null;
    const probe = {controller, aborted: false, promise: null};
    const current = () => eligible() && entry.metricsProbe === probe && !probe.aborted && !controller?.signal.aborted;
    entry.metricsProbe = probe;
    probe.promise = (async () => {
      const options = {method: 'GET', cache: 'no-store'};
      if (controller) options.signal = controller.signal;
      let res = await entry.transport.request('/api/summary', options);
      if (!current()) return;
      const legacy = res?.status === 404 || res?.status === 403;
      if (legacy) res = await entry.transport.request('/api/sessions', options);
      if (!res?.ok || !current()) return;
      const data = await res.json();
      if (!current()) return;
      if (!legacy) {
        const unread = data.unread_count ?? 0;
        const pending = data.pending_count ?? data.needs_action_count ?? 0;
        reportMetrics(entry.id, {
          total: data.total_count ?? 0, running: data.active_running_count ?? data.running_count ?? 0,
          unread, pending, attention: data.attention_count ?? unread + pending,
        });
        return;
      }
      if (!Array.isArray(data?.sessions)) return;
      const active = data.sessions.filter((s) => s && !s.board_archived);
      const isPending = (s) => Boolean(
        (s.team?.enabled && s.team.status !== 'running' && s.team.final_gate_state?.status === 'fuse_warning')
        || s.needs_approval || Number(s.pending_approvals || 0) > 0
        || s.awaiting === 'question' || (s.status === 'running' && s.needs_input)
      );
      const isRunning = (s) => {
        if (isPending(s)) return false;
        if (s.status === 'running' || s.status === 'launching' || s.is_draft_creating) return true;
        if (Array.isArray(s.async_watches) && s.async_watches.some((watch) => watch?.status === 'active')) return true;
        const gateErrorCleared = s.team?.final_gate_state?.status === 'accepted'
          && String(s.last_error || '').startsWith('终验门禁熔断，待人工裁决。');
        if (s.last_error && !gateErrorCleared) return false;
        const callback = s.deploy_callback || s.worktree?.deploy_callback;
        return s.handoff_report_pending === true || s.worktree_deploy_running === true || s.worktree_conflict_running === true
          || (s.team?.status !== 'running' && (callback?.state === 'pending' || (
            callback?.state === 'armed' && ['merging', 'queued', 'started', 'deferred_waiting'].includes(callback.batch_state)
          )));
      };
      reportMetrics(entry.id, {
        total: active.length,
        running: active.filter(isRunning).length,
        unread: active.filter((s) => s.unread).length,
        pending: active.filter(isPending).length,
        attention: active.filter((s) => Boolean(s.unread || s.awaiting || s.needs_input || isPending(s))).length,
      });
    })().catch(() => {
      // Background metrics are best effort.
    }).finally(() => {
      if (entry.metricsProbe === probe) entry.metricsProbe = null;
    });
    return probe.promise;
  }

  function stopProbeTimer() {
    if (probeTimer) win.clearInterval?.(probeTimer);
    probeTimer = 0;
  }

  function pauseBackgroundProbes() {
    backgroundProbesPaused = true;
    if (!disposed && doc?.visibilityState === 'hidden' && hiddenSseTimer === null) {
      hiddenSseTimer = (win.setTimeout || globalThis.setTimeout).call(win, () => {
        hiddenSseTimer = null;
        if (disposed || doc?.visibilityState !== 'hidden') return;
        hiddenSsePaused = true;
        for (const entry of entries.values()) if (entry.id !== activeId) closeEvents(entry);
      }, hiddenSseGraceMs);
    }
    stopProbeTimer();
    for (const entry of entries.values()) abortBackgroundProbe(entry);
  }

  function abortBackgroundProbe(entry) {
    const probe = entry.metricsProbe;
    if (!probe) return;
    entry.metricsProbe = null;
    probe.aborted = true;
    probe.controller?.abort();
  }

  function syncBackgroundMetrics(id, {force = true, afterCurrent = false} = {}) {
    const entry = entries.get(id);
    if (afterCurrent && entry?.metricsProbe) {
      return entry.metricsProbe.promise.then(() => probeBackgroundEntry(entry, {force}));
    }
    return probeBackgroundEntry(entry, {force});
  }

  function emitResumeEvents() {
    for (const entry of entries.values()) {
      if (entry.started && entry.connection?.status?.state === 'connected') {
        ensureEvents(entry);
        dispatchEvent({id: entry.id, source: 'resume', connected: true});
      }
    }
  }

  function resumeBackgroundProbes() {
    cancelHiddenSse();
    backgroundProbesPaused = false;
    if (doc?.visibilityState !== 'hidden') emitResumeEvents();
    scheduleBackgroundProbes();
  }

  function scheduleBackgroundProbes() {
    if (!entries.size || !activeId || probeTimer || doc?.visibilityState === 'hidden' || typeof win.setInterval !== 'function') return;
    probeTimer = win.setInterval(() => {
      for (const entry of entries.values()) {
        ensureEvents(entry);
        probeBackgroundEntry(entry);
      }
    }, BG_PROBE_INTERVAL_MS);
  }

  function startWarmConnections() {
    // Keep active + up to (MAX_WARM_CONNECTIONS - 1) most-recently-used peers warm.
    const sorted = [...entries.values()].sort((a, b) => {
      if (a.id === activeId) return -1;
      if (b.id === activeId) return 1;
      return (b.lastUsedAt || 0) - (a.lastUsedAt || 0);
    });
    for (const entry of sorted.slice(MAX_WARM_CONNECTIONS)) {
      if (entry.started) releaseConnection(entry, 'cold');
    }
    for (const entry of sorted.slice(0, MAX_WARM_CONNECTIONS)) {
      if (!entry.started) {
        attachConnection(entry);
        entry.started = true;
        entry.connection.start(entry.id);
      }
      ensureEvents(entry);
    }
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
    scheduleBackgroundProbes();
    notify();
    return toPublicItem(activeEntry);
  }

  async function switchTo(targetId) {
    const nextEntry = entries.get(targetId);
    if (!nextEntry) return null;
    if (targetId === activeId && nextEntry.started) {
      nextEntry.connection.nudge?.();
      return toPublicItem(nextEntry);
    }
    const prevId = activeId;
    const prevEntry = entries.get(prevId);
    const prevPub = prevEntry ? toPublicItem(prevEntry) : null;

    activeId = targetId;
    abortBackgroundProbe(nextEntry);
    nextEntry.lastUsedAt = Date.now();
    rememberActive(activeId);

    startWarmConnections();
    if (nextEntry.connection.status.state === 'waiting') nextEntry.connection.nudge?.();

    net.use(nextEntry.transport);
    onActiveConnectionChange?.(nextEntry.connection, nextEntry.record);
    updateBrowserUrl(nextEntry.record);
    const nextPub = toPublicItem(nextEntry);
    notify();

    const detail = {id: activeId, prevId, next: nextPub, prev: prevPub};
    for (const fn of [...switchListeners]) {
      try { fn(detail)?.catch?.(() => {}); } catch {}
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
      releaseConnection(existing, 'replaced');
      entries.delete(record.agentId);
    }
    const entry = ensureEntry(record);
    rememberSlugMap([...entries.values()].map((e) => e.record), storage);
    await switchTo(entry.id);
    if (!backgroundProbesPaused) scheduleBackgroundProbes();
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
    releaseConnection(entry, 'removed');
    entries.delete(id);
    if (!entries.size) stopProbeTimer();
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
      startWarmConnections();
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
    cancelHiddenSse();
    if (doc?.visibilityState !== 'hidden') emitResumeEvents();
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
    entry.metricsAt = Date.now();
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
    if (disposed) return;
    for (const rec of fresh) {
      if (!recordProblem(rec) && !entries.has(rec.agentId)) {
        ensureEntry(rec);
      }
    }
    if (activeId) startWarmConnections();
    for (const entry of entries.values()) pushKnownComputers(entry);
    notify();
  }

  function dispose() {
    disposed = true;
    cancelHiddenSse();
    pauseBackgroundProbes();
    for (const entry of entries.values()) {
      releaseConnection(entry, 'disposed');
    }
    entries.clear();
    discoveriesBySource.clear();
    eventListeners.clear();
    mirrorListeners.clear();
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
    selectComputer: switchTo,
    reorder,
    syncPreferences,
    bind,
    rename,
    remove,
    reconnect,
    nudgeAll,
    resumeAll,
    ensureActiveEvents,
    activeEventsStale,
    pauseBackgroundProbes,
    resumeBackgroundProbes,
    syncBackgroundMetrics,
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
    subscribeEvents(fn, {mirrorsSessions = false} = {}) {
      if (typeof fn !== 'function') return () => {};
      eventListeners.add(fn);
      if (mirrorsSessions) {
        mirrorListeners.add(fn);
        for (const entry of entries.values()) abortBackgroundProbe(entry);
      }
      return () => {
        eventListeners.delete(fn);
        mirrorListeners.delete(fn);
      };
    },
    isEventsLive: (id) => entries.get(id)?.eventsLive === true,
    dispose,
  };
}
