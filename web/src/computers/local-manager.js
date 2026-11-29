// Local-board Multi-Computer Manager (`Tatai.computers` in bridge.js).
// Talks strictly to local HTTP `/api/peers*` endpoints via DirectTransport (zero sockets in browser).

import {createDirectTransport, boardPath, ImageCache, createIdbImageStore} from '../net/index.js';
import {applyComputerOrder, normalizeOrderList, ordersEqual, readSavedOrder, writeSavedOrder} from './order.js';

const ACTIVE_KEY = 'tatai.local.activeComputer';
const DEFAULT_RELAY = 'https://jofun.net/tower';

export function createLocalComputerManager({
  base = '',
  directFetch,
  localTransport,
  net,
  capabilities = null,
  canCacheImages = false,
  storage = null,
  setIntervalFn = globalThis.setInterval,
  clearIntervalFn = globalThis.clearInterval,
} = {}) {
  const peerTransports = new Map();
  const listeners = new Set();
  const switchListeners = new Set();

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
  let disposed = false;
  let savedOrder = readSavedOrder(storage);
  const peerPrefsTs = new Map();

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
    return applyComputerOrder([localComputer, ...remotePeers], savedOrder.order, canonicalKey);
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
      entry = createDirectTransport({base: peerBase, fetch: directFetch, images: peerImages});
      peerTransports.set(id, entry);
    }
    return entry;
  }

  async function refreshPeers({restoreSaved = false} = {}) {
    if (disposed) return allComputers();
    try {
      const res = await directFetch(boardPath(base, '/api/peers'), {cache: 'no-store'});
      if (!res?.ok || typeof res.json !== 'function') return allComputers();
      const data = await res.json();
      if (data?.local && typeof data.local === 'object') {
        localComputer = {...localComputer, ...data.local, id: 'local', kind: 'local', state: 'connected'};
      }
      if (Array.isArray(data?.peers)) {
        remotePeers = data.peers.map((p) => ({...p, kind: 'remote'}));
      }
      if (typeof data?.default_relay_url === 'string' && data.default_relay_url) {
        defaultRelay = data.default_relay_url;
      }
      if (data?.ui_preferences && typeof data.ui_preferences === 'object') {
        syncPreferences(data.ui_preferences, 'local');
      }
      if (restoreSaved) {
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
      for (const fn of switchListeners) {
        try { await fn(detail); } catch {}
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

  async function rename(id, alias) {
    if (id === 'local') return localComputer;
    const res = await directFetch(boardPath(base, `/api/peers/${encodeURIComponent(id)}/rename`), {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({alias: String(alias || '')}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data?.error || '重命名失败');
    if (Array.isArray(data.peers)) remotePeers = data.peers.map((p) => ({...p, kind: 'remote'}));
    notify();
    return findById(id);
  }

  async function remove(id) {
    if (id === 'local') return false;
    const res = await directFetch(boardPath(base, `/api/peers/${encodeURIComponent(id)}/remove`), {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data?.error || '解绑失败');
    const oldTransport = peerTransports.get(id);
    peerTransports.delete(id);
    try { oldTransport?.dispose?.(); } catch {}
    if (Array.isArray(data.peers)) remotePeers = data.peers.map((p) => ({...p, kind: 'remote'}));
    else remotePeers = remotePeers.filter((p) => p.id !== id);
    if (activeId === id) {
      await switchTo('local');
    } else {
      notify();
    }
    return true;
  }

  async function reconnect(id) {
    if (id === 'local') return localComputer;
    const res = await directFetch(boardPath(base, `/api/peers/${encodeURIComponent(id)}/reconnect`), {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    if (res.ok) {
      const data = await res.json().catch(() => ({}));
      if (data?.peer) {
        remotePeers = remotePeers.map((p) => (p.id === id ? {...p, ...data.peer, kind: 'remote'} : p));
        notify();
      }
    }
    return findById(id);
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

  function start() {
    refreshPeers({restoreSaved: true});
    if (!pollTimer && typeof setIntervalFn === 'function') {
      pollTimer = setIntervalFn(() => { refreshPeers(); }, 15000);
    }
  }

  function dispose() {
    disposed = true;
    if (pollTimer && typeof clearIntervalFn === 'function') {
      clearIntervalFn(pollTimer);
      pollTimer = 0;
    }
    for (const tr of peerTransports.values()) {
      try { tr.dispose?.(); } catch {}
    }
    peerTransports.clear();
  }

  return {
    mode: 'local',
    canCustomizeRelay: true,
    defaultRelayUrl: () => defaultRelay,
    list: allComputers,
    active: () => findById(activeId) || localComputer,
    activeId: () => activeId,
    isActiveRemote: () => activeId !== 'local',
    switchTo,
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
    start,
    dispose,
  };
}
