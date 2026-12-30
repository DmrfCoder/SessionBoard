// Local-board Multi-Computer Manager (`Tatai.computers` in bridge.js).
// Talks strictly to local HTTP `/api/peers*` endpoints via DirectTransport (zero sockets in browser).

import {createDirectTransport, boardPath, ImageCache, createIdbImageStore} from '../net/index.js';
import {applyComputerOrder, normalizeOrderList, ordersEqual, readSavedOrder, writeSavedOrder} from './order.js';

const ACTIVE_KEY = 'tatai.local.activeComputer';
const DEFAULT_RELAY = 'https://jofun.net/tower';
const PEER_EVENT_FIELDS = [
  'state', 'reason', 'mirrorRev', 'mirrorLive', 'eventToken',
  'totalCount', 'runningCount', 'unreadCount', 'pendingCount', 'attentionCount',
];

export function createLocalComputerManager({
  base = '',
  doc = globalThis.document,
  win = globalThis,
  directFetch,
  localTransport,
  net,
  capabilities = null,
  canCacheImages = false,
  storage = null,
  setIntervalFn = globalThis.setInterval,
  clearIntervalFn = globalThis.clearInterval,
} = {}) {
  const viewerId = `v_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 14)}`;
  const isVisible = () => doc?.visibilityState !== 'hidden';
  function reportViewer(visible, closing = false) {
    try {
      return Promise.resolve(directFetch(boardPath(base, '/api/peers/viewer'), {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({viewer_id: viewerId, visible, ...(closing ? {closing: true} : {})}),
        keepalive: !visible || closing,
      })).catch(() => {});
    } catch { return Promise.resolve(); }
  }
  function visibilityChanged() {
    if (disposed) return;
    const visible = isVisible();
    const reported = reportViewer(visible);
    if (visible && (!eventsLive || remotePeers.some(peer => peer.state !== 'connected' || peer.mirrorLive !== true))) {
      reported.then(() => { if (!disposed && !peersInFlight) refreshPeers(); });
    }
  }
  function pageHidden(event) {
    reportViewer(false, !event?.persisted);
  }
  const peerTransports = new Map();
  const listeners = new Set();
  const switchListeners = new Set();
  const eventListeners = new Set();

  let localComputer = {
    id: 'local',
    kind: 'local',
    name: '本机电脑',
    agentName: '本机电脑',
    alias: '',
    slug: '',
    relayUrl: DEFAULT_RELAY,
    state: 'connected',
    reason: null,
    totalCount: 0,
    runningCount: 0,
    unreadCount: 0,
    pendingCount: 0,
    attentionCount: 0,
  };
  let remotePeers = [];
  let defaultRelay = DEFAULT_RELAY;
  let activeId = 'local';
  let pollTimer = 0;
  let eventSource = null;
  let eventsLive = false;
  let peerUpdatesDuringRefresh = null;
  let disposed = false;
  let started = false;
  let peersInFlight = false;
  let savedOrder = readSavedOrder(storage);
  const peerPrefsTs = new Map();
  const pendingPeerActions = new Map();
  let peersRevision = 0;
  let readyResolved = false;
  let resolveReady;
  const readyPromise = new Promise((resolve) => {
    resolveReady = resolve;
  });
  const markReady = () => {
    if (readyResolved) return;
    readyResolved = true;
    resolveReady(allComputers());
  };

  const canonicalKey = (comp) => {
    if (!comp) return '';
    if (comp.kind === 'local' || comp.id === 'local') return comp.agentId || 'local';
    return comp.id;
  };

  function toCanonicalIds(uiIds) {
    const out = [];
    const seen = new Set();
    for (const rawId of Array.isArray(uiIds) ? uiIds : []) {
      const comp = findById(rawId);
      const key = comp ? canonicalKey(comp) : (rawId === 'local' ? (localComputer.agentId || 'local') : String(rawId || '').trim());
      if (!key || seen.has(key)) continue;
      seen.add(key);
      out.push(key);
    }
    return normalizeOrderList(out);
  }

  function pushOrderToLocal(orderList, updatedAt) {
    if (typeof directFetch !== 'function') return;
    try {
      Promise.resolve(directFetch(boardPath(base, '/api/ui-preferences'), {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({computer_order: orderList, computer_order_updated_at: updatedAt}),
      })).catch(() => {});
    } catch {}
  }

  function pushOrderToPeer(peerId, orderList, updatedAt) {
    if (!peerId || peerId === 'local') return;
    const peer = findById(peerId);
    if (!peer || peer.state !== 'connected') return;
    try {
      const tr = transportFor(peerId);
      if (tr && typeof tr.request === 'function') {
        Promise.resolve(tr.request('/api/ui-preferences', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({computer_order: orderList, computer_order_updated_at: updatedAt}),
        })).then((res) => {
          if (res?.ok) peerPrefsTs.set(peerId, updatedAt);
        }).catch(() => {});
      }
    } catch {}
  }

  function syncPreferences(prefs, sourceCompId = 'local') {
    if (!prefs || typeof prefs !== 'object') return false;
    const remoteOrder = normalizeOrderList(prefs.computer_order);
    const remoteTs = Number(prefs.computer_order_updated_at);
    const cleanTs = Number.isFinite(remoteTs) && remoteTs > 0 ? Math.floor(remoteTs) : 0;
    if (sourceCompId) peerPrefsTs.set(sourceCompId, cleanTs);

    if (cleanTs > savedOrder.updatedAt && remoteOrder.length) {
      const changed = !ordersEqual(savedOrder.order, remoteOrder);
      savedOrder = {order: remoteOrder, updatedAt: cleanTs};
      writeSavedOrder(storage, remoteOrder, cleanTs);
      if (sourceCompId && sourceCompId !== 'local') {
        pushOrderToLocal(remoteOrder, cleanTs);
      }
      for (const peer of remotePeers) {
        if (peer.id !== sourceCompId && peer.state === 'connected' && (peerPrefsTs.get(peer.id) || 0) < cleanTs) {
          pushOrderToPeer(peer.id, remoteOrder, cleanTs);
        }
      }
      if (changed) notify();
      return changed;
    }

    if (savedOrder.updatedAt > cleanTs && savedOrder.order.length) {
      if (sourceCompId === 'local') {
        pushOrderToLocal(savedOrder.order, savedOrder.updatedAt);
      } else if (sourceCompId) {
        pushOrderToPeer(sourceCompId, savedOrder.order, savedOrder.updatedAt);
      }
    }
    return false;
  }

  function reorder(orderedUiIds) {
    const currentList = allComputers();
    const nextCanonical = toCanonicalIds([
      ...(Array.isArray(orderedUiIds) ? orderedUiIds : []),
      ...currentList.map((c) => c.id),
    ]);
    if (!nextCanonical.length) return currentList;
    const now = Math.max(Date.now(), (savedOrder.updatedAt || 0) + 1);
    savedOrder = {order: nextCanonical, updatedAt: now};
    writeSavedOrder(storage, nextCanonical, now);
    notify();
    pushOrderToLocal(nextCanonical, now);
    for (const peer of remotePeers) {
      if (peer.state === 'connected') pushOrderToPeer(peer.id, nextCanonical, now);
    }
    return allComputers();
  }

  const readSavedActive = () => {
    try {
      return storage?.getItem?.(ACTIVE_KEY) || 'local';
    } catch {
      return 'local';
    }
  };
  const writeSavedActive = (id) => {
    try {
      if (!id || id === 'local') storage?.removeItem?.(ACTIVE_KEY);
      else storage?.setItem?.(ACTIVE_KEY, id);
    } catch {}
  };

  function allComputers() {
    return applyComputerOrder([localComputer, ...remotePeers.map(displayPeer)], savedOrder.order, canonicalKey);
  }

  function displayPeer(peer) {
    if (!peer) return peer;
    const patch = pendingPeerActions.get(peer.id);
    return patch ? {...peer, ...patch} : peer;
  }

  function findById(id) {
    if (!id || id === 'local') return localComputer;
    return remotePeers.find((p) => p.id === id) || null;
  }

  function notify() {
    const snapshot = allComputers();
    for (const fn of listeners) {
      try { fn(snapshot, activeId); } catch {}
    }
  }

  function transportFor(id) {
    if (!id || id === 'local') return localTransport;
    let entry = peerTransports.get(id);
    if (!entry) {
      const peerBase = boardPath(base, `/api/peers/${encodeURIComponent(id)}`);
      const peerImages = canCacheImages
        ? new ImageCache({
            fetchImage: (path) => directFetch(boardPath(peerBase, path), {headers: {Accept: 'image/*'}}),
            store: createIdbImageStore(),
          })
        : null;
      const peerFetch = (path, init) => {
        if (init?.brokerWatch === false || init?.background === true || init?.priority === 'low') {
          const headers = new Headers(init.headers);
          headers.set('X-Tower-Broker-Watch', '0');
          return directFetch(path, {...init, headers});
        }
        return directFetch(path, init);
      };
      entry = createDirectTransport({base: peerBase, fetch: peerFetch, images: peerImages});
      peerTransports.set(id, entry);
    }
    return entry;
  }

  function shouldSkipRestoreSaved() {
    try {
      const loc = globalThis.location;
      if (!loc) return false;
      const params = new URLSearchParams(loc.search || '');
      const peer = params.get('peer');
      if (typeof peer === 'string' && peer.trim()) return true;
      const task = params.get('task');
      if (typeof task === 'string' && task.trim()) return true;
      if (/\/tasks\/[^/]+$/.test(String(loc.pathname || ''))) return true;
    } catch {}
    return false;
  }

  async function refreshPeers({restoreSaved = false} = {}) {
    if (disposed) return allComputers();
    const revision = ++peersRevision;
    const updates = peerUpdatesDuringRefresh = new Map();
    peersInFlight = true;
    try {
      const res = await directFetch(boardPath(base, '/api/peers'), {cache: 'no-store'});
      if (!res?.ok || typeof res.json !== 'function') return allComputers();
      const data = await res.json();
      if (disposed || revision !== peersRevision) return allComputers();
      if (data?.local && typeof data.local === 'object') {
        localComputer = {...localComputer, ...data.local, id: 'local', kind: 'local', state: 'connected'};
      }
      if (Array.isArray(data?.peers)) {
        remotePeers = data.peers.map((p) => ({...p, ...updates.get(p.id), kind: 'remote'}));
      }
      if (typeof data?.default_relay_url === 'string' && data.default_relay_url) {
        defaultRelay = data.default_relay_url;
      }
      if (data?.ui_preferences && typeof data.ui_preferences === 'object') {
        syncPreferences(data.ui_preferences, 'local');
      }
      if (restoreSaved && !shouldSkipRestoreSaved()) {
        const saved = readSavedActive();
        if (saved && saved !== 'local' && remotePeers.some((p) => p.id === saved)) {
          await switchTo(saved, {silentIfSame: true});
          return allComputers();
        }
      }
      if (activeId !== 'local' && !remotePeers.some((p) => p.id === activeId)) {
        await switchTo('local');
        return allComputers();
      }
      notify();
    } catch {
      // keep existing state when local service is briefly unavailable
    } finally {
      if (peerUpdatesDuringRefresh === updates) {
        peerUpdatesDuringRefresh = null;
        peersInFlight = false;
        markReady();
      }
    }
    return allComputers();
  }

  async function switchTo(targetId, {silentIfSame = false} = {}) {
    const resolvedId = targetId && targetId !== 'local' && findById(targetId) ? targetId : 'local';
    if (resolvedId === activeId && silentIfSame) return findById(activeId);
    const prevId = activeId;
    const prev = findById(prevId);
    const next = findById(resolvedId) || localComputer;
    activeId = next.id;
    writeSavedActive(activeId);

    const nextTransport = transportFor(activeId);
    net.use(nextTransport);
    net.isRelay = activeId !== 'local';
    if (capabilities) {
      if (activeId !== 'local') capabilities.set({console: true, approvals: true, pin: true});
    }
    notify();

    if (prevId !== activeId) {
      const detail = {id: activeId, prevId, next, prev};
      for (const fn of [...switchListeners]) {
        try { fn(detail)?.catch?.(() => {}); } catch {}
      }
    }
    return next;
  }

  async function bind({slug, pin, alias = '', relayUrl = ''}) {
    const res = await directFetch(boardPath(base, '/api/peers/bind'), {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        slug,
        pin,
        alias,
        relay_url: relayUrl || defaultRelay,
      }),
    });
    const text = await res.text();
    let data = {};
    try { data = JSON.parse(text); } catch {}
    if (!res.ok) {
      const err = new Error(data?.error || `绑定失败（HTTP ${res.status}）`);
      err.userMessage = err.message;
      throw err;
    }
    peersRevision++;
    if (Array.isArray(data.peers)) {
      remotePeers = data.peers.map((p) => ({...p, kind: 'remote'}));
    } else if (data.peer) {
      remotePeers = [...remotePeers.filter((p) => p.id !== data.peer.id), {...data.peer, kind: 'remote'}];
    }
    const added = data.peer ? findById(data.peer.id) || data.peer : remotePeers[remotePeers.length - 1];
    notify();
    if (added?.id) {
      await switchTo(added.id);
    }
    return added;
  }

  async function changePeer(id, action, fallback, patch, body, apply) {
    if (!findById(id) || pendingPeerActions.has(id)) return false;
    pendingPeerActions.set(id, patch);
    notify();
    try {
      const res = await directFetch(boardPath(base, `/api/peers/${encodeURIComponent(id)}/${action}`), {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body),
        signal: globalThis.AbortSignal?.timeout?.(10000),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data?.error || fallback);
      peersRevision++;
      return await apply(data);
    } catch (error) {
      if (error?.name === 'TimeoutError') throw new Error(`${fallback}，请求超时，请重试`);
      throw error;
    } finally {
      pendingPeerActions.delete(id);
      notify();
    }
  }

  function rename(id, alias) {
    if (id === 'local') return Promise.resolve(localComputer);
    const peer = findById(id);
    if (!peer) return Promise.resolve(null);
    const clean = String(alias || '').trim().slice(0, 48);
    const patch = {alias: clean, name: clean || peer.agentName || peer.slug || '远程电脑'};
    return changePeer(id, 'rename', '更新备注失败', patch, {alias: clean}, (data) => {
      const saved = data.peer || data.peers?.find(item => item.id === id) || patch;
      const current = findById(id);
      if (current) Object.assign(current, {alias: saved.alias ?? patch.alias, name: saved.name || patch.name});
      return current;
    });
  }

  function remove(id) {
    if (id === 'local') return Promise.resolve(false);
    return changePeer(id, 'remove', '解绑失败', {}, {}, async () => {
      const oldTransport = peerTransports.get(id);
      peerTransports.delete(id);
      try { oldTransport?.dispose?.(); } catch {}
      remotePeers = remotePeers.filter((peer) => peer.id !== id);
      if (activeId === id) await switchTo('local');
      return true;
    });
  }

  function reconnect(id) {
    if (id === 'local') return Promise.resolve(localComputer);
    return changePeer(id, 'reconnect', '重试连接失败', {state: 'connecting', reason: null, retryAt: 0}, {}, (data) => {
      const peer = findById(id);
      if (peer && data.peer) {
        // The worker can report connected while the request is in flight.
        if (peer.state !== 'connected' || data.peer.state === 'connected') Object.assign(peer, data.peer);
      }
      return peer;
    });
  }

  function reportMetrics(id, {total = 0, running = 0, unread = 0, pending = 0, attention = undefined} = {}) {
    const cur = findById(id);
    if (!cur) return;
    const nextAttention = attention !== undefined && Number.isFinite(Number(attention))
      ? Math.max(0, Math.floor(Number(attention)))
      : (unread + pending);
    if (
      cur.totalCount === total
      && cur.runningCount === running
      && cur.unreadCount === unread
      && cur.pendingCount === pending
      && cur.attentionCount === nextAttention
    ) return;
    cur.totalCount = total;
    cur.runningCount = running;
    cur.unreadCount = unread;
    cur.pendingCount = pending;
    cur.attentionCount = nextAttention;
    notify();
  }

  function reportActiveMetrics(metrics = {}) {
    reportMetrics(activeId, metrics);
  }

  function dispatchEvent(detail) {
    for (const fn of [...eventListeners]) {
      try { fn(detail)?.catch?.(() => {}); } catch {}
    }
  }

  function schedulePeerPoll() {
    if (pollTimer) clearIntervalFn?.(pollTimer);
    pollTimer = setIntervalFn?.(() => {
      if (!eventsLive && isVisible()) reportViewer(true);
      if (!peersInFlight) refreshPeers();
    }, eventsLive ? 60000 : 15000);
  }

  function startEvents() {
    if (typeof localTransport?.events !== 'function' || (localTransport.canStream && !localTransport.canStream())) return;
    const source = eventSource = localTransport.events(`/api/events?viewer=1&vid=${encodeURIComponent(viewerId)}&visible=${isVisible() ? '1' : '0'}`);
    if (!source) return;
    let lastToken;
    let opened = false;
    const seenPeers = new Set();
    const setLive = (live) => {
      if (source !== eventSource || eventsLive === live) return;
      eventsLive = live;
      schedulePeerPoll();
      dispatchEvent({id: 'local', source: 'status', live, connected: true});
      for (const peer of remotePeers) {
        if (peer.state === 'connected') {
          dispatchEvent({id: peer.id, source: 'status', live: live && peer.mirrorLive === true, connected: true});
        }
      }
    };
    source.onopen = () => {
      if (source !== eventSource) return;
      if (opened && !eventsLive && !peersInFlight) refreshPeers();
      opened = true;
      setLive(true);
    };
    source.onerror = () => setLive(false);
    source.addEventListener?.('ping', () => setLive(true));
    source.onmessage = (event) => {
      if (source !== eventSource) return;
      setLive(true);
      if (event.data === lastToken) return;
      const initial = lastToken === undefined;
      lastToken = event.data;
      dispatchEvent({id: 'local', token: lastToken, source: 'sse', connected: true, initial});
    };
    source.addEventListener?.('peer', (event) => {
      if (source !== eventSource) return;
      let payload;
      try { payload = JSON.parse(event.data); } catch { return; }
      if (typeof payload?.id !== 'string' || !payload.id || payload.id === 'local') return;
      setLive(true);
      const patch = {};
      for (const field of PEER_EVENT_FIELDS) {
        if (Object.hasOwn(payload, field)) patch[field] = payload[field];
      }
      if (peerUpdatesDuringRefresh) {
        peerUpdatesDuringRefresh.set(payload.id, {...peerUpdatesDuringRefresh.get(payload.id), ...patch});
      }
      const peer = findById(payload.id);
      const wasConnected = peer?.state === 'connected';
      const prevRev = peer?.mirrorRev;
      const prevEventToken = peer?.eventToken;
      const wasLive = peer?.state === 'connected' && peer.mirrorLive === true;
      if (peer) {
        Object.assign(peer, patch);
        notify();
      }
      const connected = payload.state === 'connected';
      const revChanged = prevRev != null && payload.mirrorRev != null && payload.mirrorRev !== prevRev;
      const tokenChanged = prevEventToken != null && payload.eventToken != null && payload.eventToken !== prevEventToken;
      const becameConnected = Boolean(peer) && !wasConnected && connected;
      const live = connected && payload.mirrorLive === true;
      if ((!peer && connected || peer && payload.state === 'removed') && !peersInFlight) refreshPeers();
      if (live !== wasLive) dispatchEvent({id: payload.id, source: 'status', live, connected});
      const initial = !seenPeers.has(payload.id) && !revChanged && !tokenChanged && !becameConnected;
      if (payload.state === 'removed') seenPeers.delete(payload.id);
      else seenPeers.add(payload.id);
      dispatchEvent({
        id: payload.id,
        token: String(payload.mirrorRev ?? payload.rev ?? ''),
        eventToken: payload.eventToken ?? null,
        mirrorRev: payload.mirrorRev,
        mirrorLive: Boolean(payload.mirrorLive),
        state: payload.state,
        source: 'peer-sse',
        connected,
        initial,
      });
    });
    if (source.readyState === 1) source.onopen();
  }

  function start() {
    if (started || disposed) return;
    started = true;
    doc?.addEventListener?.('visibilitychange', visibilityChanged);
    win?.addEventListener?.('pagehide', pageHidden);
    reportViewer(isVisible());
    refreshPeers({restoreSaved: true});
    schedulePeerPoll();
    try { startEvents(); } catch {
      // Peer polling remains available without an event stream.
    }
  }

  function dispose() {
    reportViewer(false, true);
    doc?.removeEventListener?.('visibilitychange', visibilityChanged);
    win?.removeEventListener?.('pagehide', pageHidden);
    disposed = true;
    const source = eventSource;
    eventSource = null;
    eventsLive = false;
    source?.close?.();
    eventListeners.clear();
    if (pollTimer && typeof clearIntervalFn === 'function') {
      clearIntervalFn(pollTimer);
      pollTimer = 0;
    }
    for (const tr of peerTransports.values()) {
      try { tr.dispose?.(); } catch {}
    }
    peerTransports.clear();
    markReady();
  }

  function whenReady() {
    if (readyResolved || disposed) return Promise.resolve(allComputers());
    if (!started && !peersInFlight) {
      return refreshPeers({restoreSaved: false}).then(() => allComputers());
    }
    return readyPromise;
  }

  return {
    mode: 'local',
    canCustomizeRelay: true,
    defaultRelayUrl: () => defaultRelay,
    list: allComputers,
    active: () => displayPeer(findById(activeId)) || localComputer,
    activeId: () => activeId,
    isActiveRemote: () => activeId !== 'local',
    whenReady,
    switchTo,
    selectComputer: switchTo,
    reorder,
    syncPreferences,
    bind,
    rename,
    remove,
    reconnect,
    refreshPeers,
    transportFor(id) {
      if (!id || id === 'local') return localTransport;
      const peer = findById(id);
      if (!peer) return null;
      return transportFor(id);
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
    subscribeEvents(fn) {
      if (typeof fn !== 'function') return () => {};
      eventListeners.add(fn);
      return () => eventListeners.delete(fn);
    },
    isEventsLive(id) {
      if (id === 'local') return eventsLive;
      const peer = findById(id);
      return eventsLive && peer?.state === 'connected' && peer.mirrorLive === true;
    },
    start,
    dispose,
  };
}
