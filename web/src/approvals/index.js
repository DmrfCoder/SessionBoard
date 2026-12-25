// Unified approval ticket stream and composer permission tier controller (Tatai.approvals).
// Exposed in both web/src/bridge.js (local direct) and web/src/shell.js (encrypted relay shell).

import {
  decideApproval,
  fetchApprovalDetail,
  fetchPermissions,
  fetchSessionApprovals,
  updateSessionPermission,
} from './api.js';
import {createApprovalCardsRenderer} from './cards.js';
import {
  hasTicketDetail,
  isBusinessTicket,
  isExternalTicket,
  isRestartCancelled,
  isTerminalState,
  viaLabel,
} from './constants.js';
import {createPermissionUI} from './permissions-ui.js';

export * from './constants.js';
export * from './api.js';
export {createApprovalCardsRenderer} from './cards.js';
export {createPermissionUI} from './permissions-ui.js';

function mergeDetail(ticket, detailCache) {
  if (!ticket || typeof ticket !== 'object') return ticket;
  if (hasTicketDetail(ticket)) {
    detailCache.set(ticket.id, ticket.detail);
    return ticket;
  }
  const cached = detailCache.get(ticket.id);
  if (cached) return {...ticket, detail: cached};
  return ticket;
}

export function createApprovals({
  net,
  i18n,
  capabilities = null,
  document: doc = globalThis.document,
  storage = null,
  now = () => Date.now() / 1000,
  setIntervalFn = globalThis.setInterval,
  clearIntervalFn = globalThis.clearInterval,
  setTimeoutFn = globalThis.setTimeout,
  clearTimeoutFn = globalThis.clearTimeout,
  copyText = null,
} = {}) {
  const t = (key, vars, fallback) => (i18n && typeof i18n.t === 'function' ? i18n.t(key, vars, fallback) : (fallback ?? key));

  let permissionsSnapshot = null;
  let permissionsPromise = null;
  let lastPermissionsAttemptAt = 0;
  let selectedSessionId = null;
  let eventDirty = false;
  let countdownTimer = null;
  let lastDraft = null;
  let lastDraftOpts = null;
  let lastTask = null;
  let lastTaskOpts = null;

  const ticketsBySession = new Map();
  const detailCache = new Map();
  const detailRequested = new Set();
  const sessionMeta = new Map();
  const fetchedSessions = new Set();
  const inFlightBySession = new Map();
  const refreshAgainSessions = new Set();
  const deviceScope = () => globalThis.Tatai?.computers?.cacheScopeId?.() || globalThis.Tatai?.computers?.activeId?.() || '';
  const decisionKey = (scope, ticketId) => JSON.stringify([scope, ticketId]);
  const submittingDecisions = new Map();
  const settledTicketDecisions = new Map();
  const settledMs = 12000;
  let activeScope = deviceScope();
  let scopeGeneration = 0;
  const expiredRefreshedIds = new Set();
  const latestUserTimeBySession = new Map();

  let hooks = {
    onSessionsChanged: null,
    onTaskPermissionChanged: null,
    onDraftPermissionsLoaded: null,
    onBeforePermissionOpen: null,
    onFocusPrompt: null,
    copyText: typeof copyText === 'function' ? copyText : null,
  };

  const getStreamEl = () => (doc && typeof doc.getElementById === 'function' ? doc.getElementById('approval-stream') : null);

  const cards = createApprovalCardsRenderer({
    doc,
    i18n,
    now,
    copyText: async (text) => {
      if (typeof hooks.copyText === 'function') return hooks.copyText(text);
      if (globalThis.navigator?.clipboard?.writeText) {
        await globalThis.navigator.clipboard.writeText(text);
        return true;
      }
      return false;
    },
    setTimeoutFn,
    clearTimeoutFn,
    onDecide: (ticket, decision, message) => {
      decideTicket(ticket.id, decision, message, ticket.session_id);
    },
    onFocusPrompt: (ticket) => {
      if (typeof hooks.onFocusPrompt === 'function') hooks.onFocusPrompt(ticket);
    },
  });

  const permissionUI = createPermissionUI({
    doc,
    i18n,
    storage,
    deviceScope,
    onBeforeOpen: () => {
      if (typeof hooks.onBeforePermissionOpen === 'function') hooks.onBeforePermissionOpen();
    },
    onSelectTier: async (sessionId, tier) => {
      const scope = deviceScope();
      const controller = new AbortController();
      const timeout = net?.isRelay || globalThis.Tatai?.computers?.isActiveRemote?.() ? 20000 : 8000;
      const timer = setTimeoutFn(() => controller.abort(), timeout);
      let res;
      try {
        res = await updateSessionPermission({
          request: (path, options) => net.request(path, {...options, signal: controller.signal}),
        }, sessionId, tier);
      } catch (error) {
        if (controller.signal.aborted) throw Error('等待保存响应超时，请核对权限档位后重试');
        throw error;
      } finally {
        clearTimeoutFn(timer);
      }
      if (res.ok) {
        const updated = {
          permission_tier: res.data.permission_tier,
          permission_override: res.data.permission_override ?? null,
          endpoint: res.data.endpoint,
        };
        if (scope === deviceScope() && lastTask?.session_id === sessionId) {
          lastTask = {...lastTask, ...updated};
        }
        if (scope === deviceScope() && typeof hooks.onTaskPermissionChanged === 'function') {
          hooks.onTaskPermissionChanged(sessionId, updated);
        }
        return {ok: true, status: res.status, ...updated};
      }
      return {
        ok: false,
        status: res.status,
        error: res.data?.error || `HTTP ${res.status}`,
        message: res.data?.message || '',
      };
    },
  });

  function syncDeviceScope() {
    const scope = deviceScope();
    if (activeScope === scope) return;
    activeScope = scope;
    scopeGeneration++;
    selectedSessionId = null;
    lastTask = lastDraft = null;
    permissionsSnapshot = null;
    permissionsPromise = null;
    lastPermissionsAttemptAt = 0;
    for (const collection of [ticketsBySession, detailCache, detailRequested, sessionMeta, fetchedSessions, inFlightBySession, refreshAgainSessions, expiredRefreshedIds, latestUserTimeBySession]) {
      collection.clear();
    }
  }

  function decisionDisplay(sessionId, list) {
    const tickets = new Map(list.map(ticket => [ticket.id, ticket]));
    for (const [key, decision] of settledTicketDecisions) {
      if (decision.until <= Date.now()) {
        settledTicketDecisions.delete(key);
      } else if (decision.scope === activeScope && decision.sid === sessionId) {
        const serverTicket = tickets.get(decision.ticket.id);
        if (!serverTicket || serverTicket.state === 'pending') tickets.set(decision.ticket.id, decision.ticket);
      }
    }
    return [...tickets.values()];
  }

  function renderCurrentStream() {
    const stream = getStreamEl();
    if (!stream) return;
    if (!selectedSessionId) {
      cards.render(stream, [], {permissionsSnapshot});
      syncTimer();
      return;
    }
    const list = decisionDisplay(selectedSessionId, ticketsBySession.get(selectedSessionId) || []);
    const latestUserMessageTime = latestUserTimeBySession.get(selectedSessionId) || 0;
    const submitting = [...submittingDecisions.values()].filter(entry => entry.scope === activeScope && entry.sid === selectedSessionId);
    const hiddenIds = new Set(submitting.map(entry => entry.ticketId));
    cards.render(stream, list.filter(ticket => !hiddenIds.has(ticket.id)), {permissionsSnapshot, sessionId: selectedSessionId, latestUserMessageTime});
    for (const entry of submitting) {
      const status = doc.createElement('div');
      status.className = 'approval-card is-optimistic-pending';
      status.dataset.ticketId = entry.ticketId;
      status.setAttribute('role', 'status');
      status.textContent = t('approvals.submitting', undefined, '提交中…');
      stream.append(status);
      stream.hidden = false;
    }
    syncTimer();
  }

  function stopTimer() {
    if (countdownTimer !== null) {
      clearIntervalFn(countdownTimer);
      countdownTimer = null;
    }
  }

  function hasActiveTimedPending() {
    if (!selectedSessionId) return false;
    const list = ticketsBySession.get(selectedSessionId) || [];
    return list.some((ticket) => ticket?.state === 'pending' && Number.isFinite(Number(ticket.expires_at)) && Number(ticket.expires_at) > 0);
  }

  function tickCountdowns() {
    const stream = getStreamEl();
    if (!stream || !selectedSessionId) {
      stopTimer();
      return [];
    }
    const expiredIds = cards.updateCountdowns(stream, now());
    const newlyExpired = expiredIds.filter((id) => !expiredRefreshedIds.has(id));
    if (newlyExpired.length) {
      for (const id of newlyExpired) expiredRefreshedIds.add(id);
      refreshSessionApprovals(selectedSessionId, {force: true});
      if (typeof hooks.onSessionsChanged === 'function') hooks.onSessionsChanged();
    }
    if (!hasActiveTimedPending()) stopTimer();
    return newlyExpired;
  }

  function syncTimer() {
    if (hasActiveTimedPending()) {
      if (countdownTimer === null && typeof setIntervalFn === 'function') {
        countdownTimer = setIntervalFn(() => tickCountdowns(), 1000);
      }
    } else {
      stopTimer();
    }
  }

  function replaceTicketInSession(sessionId, updatedTicket) {
    if (!sessionId || !updatedTicket || !updatedTicket.id) return;
    const merged = mergeDetail(updatedTicket, detailCache);
    const list = (ticketsBySession.get(sessionId) || []).slice();
    const idx = list.findIndex((item) => item.id === merged.id);
    if (idx >= 0) list[idx] = merged;
    else list.unshift(merged);
    ticketsBySession.set(sessionId, list);
  }

  function findTicketSession(ticketId) {
    for (const [sid, list] of ticketsBySession.entries()) {
      if (list.some((item) => item.id === ticketId)) return sid;
    }
    return selectedSessionId;
  }

  async function ensureTicketDetails(sessionId, tickets) {
    const generation = scopeGeneration;
    const pendingMissing = tickets.filter(
      (ticket) => ticket?.state === 'pending' && !isExternalTicket(ticket) && !hasTicketDetail(ticket) && !detailRequested.has(ticket.id),
    );
    if (!pendingMissing.length) return;
    for (const ticket of pendingMissing) {
      detailRequested.add(ticket.id);
      try {
        const res = await fetchApprovalDetail(net, ticket.id);
        if (generation !== scopeGeneration || activeScope !== deviceScope()) return;
        if (res.ok && res.data && res.data.id) {
          replaceTicketInSession(sessionId, res.data);
          if (selectedSessionId === sessionId) renderCurrentStream();
        } else if (!res.ok) {
          detailRequested.delete(ticket.id);
        }
      } catch {
        // Allow retry on next refresh if detail enrichment hit a transient transport error.
        detailRequested.delete(ticket.id);
      }
    }
  }

  async function loadPermissions({force = false} = {}) {
    syncDeviceScope();
    const generation = scopeGeneration;
    if (capabilities && capabilities.get().approvals === false && !force) {
      permissionUI.hide();
      return null;
    }
    if (permissionsSnapshot && !force) return permissionsSnapshot;
    if (permissionsPromise) return permissionsPromise;
    const nowSec = now();
    if (!force && lastPermissionsAttemptAt > 0 && nowSec - lastPermissionsAttemptAt < 15) {
      return permissionsSnapshot;
    }
    lastPermissionsAttemptAt = nowSec;
    permissionsPromise = (async () => {
      try {
        const res = await fetchPermissions(net);
        if (generation !== scopeGeneration || activeScope !== deviceScope()) return null;
        if (res.ok && res.data && typeof res.data === 'object') {
          capabilities?.set({approvals: true});
          permissionsSnapshot = res.data;
          if (lastDraft && !selectedSessionId) {
            permissionUI.renderDraft(lastDraft, {permissionsSnapshot, ...(lastDraftOpts || {})});
            if (typeof hooks.onDraftPermissionsLoaded === 'function') {
              hooks.onDraftPermissionsLoaded(permissionsSnapshot);
            }
          } else if (lastTask && selectedSessionId === lastTask.session_id) {
            permissionUI.renderSession(lastTask, {permissionsSnapshot, ...(lastTaskOpts || {})});
          }
          if (selectedSessionId) renderCurrentStream();
        } else if (res.status === 404 || res.status === 405 || res.status === 501) {
          capabilities?.set({approvals: false});
          permissionUI.hide();
        }
      } catch {
        // Permissions load failure degrades gracefully without breaking the board.
      } finally {
        if (generation === scopeGeneration) permissionsPromise = null;
      }
      return permissionsSnapshot;
    })();
    return permissionsPromise;
  }

  async function fetchApprovalsOnce(sessionId) {
    const generation = scopeGeneration;
    if (capabilities && capabilities.get().approvals === false) {
      return ticketsBySession.get(sessionId) || [];
    }
    try {
      const res = await fetchSessionApprovals(net, sessionId);
      if (generation !== scopeGeneration || activeScope !== deviceScope()) return [];
      if (res.status === 404 || res.status === 405 || res.status === 501) {
        capabilities?.set({approvals: false});
        permissionUI.hide();
        return ticketsBySession.get(sessionId) || [];
      }
      if (!res.ok) return ticketsBySession.get(sessionId) || [];
      capabilities?.set({approvals: true});
      const raw = Array.isArray(res.data?.approvals) ? res.data.approvals : [];
      const merged = raw.map((ticket) => mergeDetail(ticket, detailCache));
      ticketsBySession.set(sessionId, merged);
      fetchedSessions.add(sessionId);
      for (const ticket of merged) {
        if (isTerminalState(ticket.state)) expiredRefreshedIds.delete(ticket.id);
      }
      if (selectedSessionId === sessionId) renderCurrentStream();
      await ensureTicketDetails(sessionId, merged);
      return ticketsBySession.get(sessionId) || merged;
    } catch {
      return ticketsBySession.get(sessionId) || [];
    }
  }

  function refreshSessionApprovals(sessionId, {force = false} = {}) {
    syncDeviceScope();
    const generation = scopeGeneration;
    if (!sessionId) return Promise.resolve([]);
    if (inFlightBySession.has(sessionId)) {
      if (force) refreshAgainSessions.add(sessionId);
      return inFlightBySession.get(sessionId);
    }
    const job = (async () => {
      let result = [];
      try {
        do {
          refreshAgainSessions.delete(sessionId);
          result = await fetchApprovalsOnce(sessionId);
        } while (generation === scopeGeneration && refreshAgainSessions.has(sessionId));
      } finally {
        if (generation === scopeGeneration) inFlightBySession.delete(sessionId);
      }
      return result;
    })();
    inFlightBySession.set(sessionId, job);
    return job;
  }

  function selectSession(sessionId, task = null) {
    syncDeviceScope();
    selectedSessionId = sessionId || null;
    lastDraft = null;
    lastDraftOpts = null;
    permissionUI.closePanel();
    if (!selectedSessionId) {
      lastTask = null;
      lastTaskOpts = null;
      renderCurrentStream();
      return Promise.resolve([]);
    }
    if (task && task.session_id === selectedSessionId) {
      sessionMeta.set(selectedSessionId, {
        pending_approvals: Number(task.pending_approvals || 0),
        needs_approval: Boolean(task.needs_approval),
        status: task.status || '',
      });
    }
    renderCurrentStream();
    return refreshSessionApprovals(selectedSessionId, {force: true});
  }

  function markEventDirty() {
    eventDirty = true;
  }

  function syncSession(task, {hadEvent = false} = {}) {
    syncDeviceScope();
    if (!task || !task.session_id) return Promise.resolve([]);
    const hasApprovalSignals = Number(task.pending_approvals || 0) > 0 || Boolean(task.needs_approval || task.permission_tier);
    if (hasApprovalSignals) capabilities?.set({approvals: true});
    if (capabilities && capabilities.get().approvals === false && !hasApprovalSignals) {
      return Promise.resolve([]);
    }
    const sid = task.session_id;
    const prev = sessionMeta.get(sid);
    const pendingCount = Number(task.pending_approvals || 0);
    const needsApproval = Boolean(task.needs_approval);
    const status = task.status || '';

    const localList = ticketsBySession.get(sid) || [];
    const hadLocalPending = localList.some((ticket) => ticket?.state === 'pending');
    const countChanged = !prev || prev.pending_approvals !== pendingCount;
    const needsChanged = !prev || prev.needs_approval !== needsApproval;
    const justEnded = prev?.status === 'running' && status !== 'running';
    const neverFetched = !fetchedSessions.has(sid);
    const dirty = Boolean(hadEvent || eventDirty);

    sessionMeta.set(sid, {
      pending_approvals: pendingCount,
      needs_approval: needsApproval,
      status,
    });
    if (sid === selectedSessionId) eventDirty = false;

    const shouldFetch = neverFetched
      || pendingCount > 0
      || countChanged
      || needsChanged
      || hadLocalPending
      || justEnded
      || (dirty && status === 'running');

    if (!shouldFetch) return Promise.resolve(localList);
    return refreshSessionApprovals(sid, {force: countChanged || needsChanged || justEnded});
  }

  function conflictMessageFor(code, ticket) {
    if (code === 'expired' || ticket?.state === 'expired') {
      return t('approvals.conflictExpired', undefined, '该审批已超时过期，已自动同步最新状态');
    }
    if (code === 'closed' || ticket?.state === 'superseded' || ticket?.state === 'cancelled') {
      if (isRestartCancelled(ticket)) {
        return t('approvals.restartCancelledAlert', undefined, '看板重启导致该次待决审批已作废，请重新发送追问发起');
      }
      return t('approvals.conflictClosed', undefined, '该审批已被宿主撤回或取消，已自动同步最新状态');
    }
    const via = viaLabel(ticket?.decided_by, t, ticket);
    return t('approvals.conflictAlreadyDecided', {via}, `该审批已被${via}处理，已自动同步最新结果`);
  }

  async function decideTicket(ticketId, decision, message = null, sessionHint = null) {
    syncDeviceScope();
    const scope = activeScope;
    const key = decisionKey(scope, ticketId);
    if (!ticketId || !decision || submittingDecisions.has(key) || settledTicketDecisions.get(key)?.until > Date.now()) return null;
    const sid = sessionHint || findTicketSession(ticketId);
    const original = (ticketsBySession.get(sid) || []).find(ticket => ticket.id === ticketId);
    if (original && original.state !== 'pending') return null;
    const isVisible = () => scope === deviceScope() && activeScope === scope && selectedSessionId === sid;
    submittingDecisions.set(key, {scope, sid, ticketId, business: isBusinessTicket(original)});
    cards.setNotice(ticketId, null);
    if (selectedSessionId === sid) renderCurrentStream();

    let result = null;
    let failure = '';
    const settle = ticket => {
      if (!ticket || !sid || ticket.state === 'pending') return;
      const entry = {scope, sid, ticket, until: Date.now() + settledMs};
      settledTicketDecisions.set(key, entry);
      setTimeoutFn?.(() => { if (settledTicketDecisions.get(key) === entry) settledTicketDecisions.delete(key); }, settledMs)?.unref?.();
      if (scope === deviceScope() && activeScope === scope) replaceTicketInSession(sid, ticket);
    };
    const warn = text => {
      failure = text;
      if (scope === deviceScope() && activeScope === scope) cards.setNotice(ticketId, {type: 'error', text});
    };
    try {
      const res = await decideApproval(net, ticketId, {
        decision,
        ...(typeof message === 'string' ? {message} : {}),
        ...(isBusinessTicket(original) && ['draft_id', 'action_code', 'revision', 'payload_sha256'].some(key => original.metadata?.[key] !== undefined) ? {
          sessionId: original.session_id,
          metadata: Object.fromEntries(['draft_id', 'action_code', 'revision', 'payload_sha256'].map(key => [key, original.metadata?.[key]])),
        } : {}),
      });
      result = res;

      if (res.ok) {
        const ticket = res.data?.ticket || (original && {...original, state: isBusinessTicket(original) && !['draft_id', 'action_code', 'revision', 'payload_sha256'].some(key => original.metadata?.[key] !== undefined) ? 'decided' : (decision === 'reject' || decision.startsWith('deny')) ? 'denied' : 'approved', decision, message, actions: []});
        settle(ticket);
        if (scope !== deviceScope() || activeScope !== scope) return result;
        cards.clearDraft(ticketId);
        if (res.data?.delivered === false && !isBusinessTicket(ticket || original)) {
          const reason = ticket?.delivery || res.data?.message || t('approvals.hostDisconnected', undefined, '宿主连接已断开');
          cards.setNotice(ticketId, {
            type: 'warn',
            text: t('approvals.undeliveredNotice', {reason}, `决定已记录，但未能送达宿主（${reason}）`),
          });
          cards.markExpanded(ticketId, true);
        } else {
          cards.setNotice(ticketId, null);
        }
        if (typeof hooks.onSessionsChanged === 'function') hooks.onSessionsChanged();
      } else if (res.status === 409) {
        let latest = res.data?.ticket || null;
        settle(latest);
        try {
          const fresh = await fetchApprovalDetail(net, ticketId);
          if (fresh.ok && fresh.data && fresh.data.id) {
            latest = fresh.data;
            settle(latest);
          }
        } catch {
          // Keep 409 ticket snapshot when follow-up GET fails.
        }
        if (scope !== deviceScope() || activeScope !== scope) return result;
        if (latest && isTerminalState(latest.state)) cards.clearDraft(ticketId);
        cards.setNotice(ticketId, {
          type: 'info',
          text: conflictMessageFor(res.data?.code || res.data?.error, latest),
        });
        cards.markExpanded(ticketId, true);
        if (typeof hooks.onSessionsChanged === 'function') hooks.onSessionsChanged();
      } else if (res.status === 403) {
        warn(res.data?.message || t('approvals.forbiddenNotice', undefined, '当前来源受远程权限上限限制，无法执行该操作'));
        if (isVisible()) refreshSessionApprovals(sid, {force: true});
      } else if (res.status === 400) {
        warn(res.data?.message || t('approvals.badRequestNotice', undefined, '审批决定无效，请检查后重试'));
      } else if (res.status === 404) {
        warn(res.data?.message || t('approvals.notFoundNotice', undefined, '未找到该审批票据，已刷新状态'));
        if (isVisible()) refreshSessionApprovals(sid, {force: true});
      } else {
        warn(res.data?.message || t('approvals.networkErrorNotice', undefined, '提交审批决定失败，请检查连接后重试'));
      }
    } catch {
      warn(t('approvals.networkErrorNotice', undefined, '提交审批决定失败，请检查连接后重试'));
    } finally {
      submittingDecisions.delete(key);
      if (failure && original && scope === deviceScope() && activeScope === scope &&
          !(ticketsBySession.get(sid) || []).some(ticket => ticket.id === ticketId)) replaceTicketInSession(sid, original);
      if (isVisible()) renderCurrentStream();
      if (failure) {
        if (globalThis.Tatai?.toast?.show) globalThis.Tatai?.toast?.show?.(failure, 'error');
        else if (!isVisible() && typeof globalThis.showListNotice === 'function') globalThis.showListNotice(failure);
      }
    }
    return result;
  }

  function bindLegacy(nextHooks = {}) {
    hooks = {...hooks, ...nextHooks};
    permissionUI.bindEvents();
  }

  function renderPermissionForTask(task, opts = {}) {
    syncDeviceScope();
    lastTask = task || null;
    lastTaskOpts = opts || {};
    lastDraft = null;
    lastDraftOpts = null;
    if (capabilities && capabilities.get().approvals === false) {
      permissionUI.hide();
      return;
    }
    if (!permissionsSnapshot && !permissionsPromise) {
      loadPermissions();
    }
    permissionUI.renderSession(task, {permissionsSnapshot, ...opts});
  }

  function renderPermissionForDraft(draft, opts = {}) {
    syncDeviceScope();
    lastDraft = draft || null;
    lastDraftOpts = opts || {};
    lastTask = null;
    lastTaskOpts = null;
    if (capabilities && capabilities.get().approvals === false) {
      permissionUI.hide();
      return;
    }
    if (!permissionsSnapshot && !permissionsPromise) {
      loadPermissions();
    }
    return permissionUI.renderDraft(draft, {permissionsSnapshot, ...opts});
  }

  function getDraftPermissionHint(draft, opts = {}) {
    if (capabilities && capabilities.get().approvals === false) return '';
    return permissionUI.getDraftHint(draft, {permissionsSnapshot, ...opts});
  }

  function hasPendingTickets(sessionId) {
    if (!sessionId) return false;
    if (activeScope !== deviceScope()) return false;
    if ([...submittingDecisions.values()].some(entry => entry.scope === activeScope && entry.sid === sessionId && !entry.business)) return true;
    return decisionDisplay(sessionId, ticketsBySession.get(sessionId) || []).some(ticket => ticket?.state === 'pending' && !isBusinessTicket(ticket));
  }

  function getSessionTickets(sessionId) {
    return activeScope === deviceScope()?decisionDisplay(sessionId, ticketsBySession.get(sessionId) || []):[];
  }

  function setLatestUserMessageTime(sessionId, tsSec) {
    if (!sessionId) return;
    const num = Number(tsSec || 0);
    const next = Number.isFinite(num) && num > 0 ? (num > 1e11 ? num / 1000 : num) : 0;
    const prev = latestUserTimeBySession.get(sessionId) || 0;
    if (Math.abs(next - prev) < 0.001) return;
    if (next > 0) latestUserTimeBySession.set(sessionId, next);
    else latestUserTimeBySession.delete(sessionId);
    if (sessionId === selectedSessionId) {
      renderCurrentStream();
    }
  }

  function dispose() {
    stopTimer();
    permissionUI.closePanel();
  }

  return {
    bindLegacy,
    loadPermissions,
    getPermissions: () => permissionsSnapshot,
    selectSession,
    markEventDirty,
    syncSession,
    refreshSessionApprovals,
    decideTicket,
    getSessionTickets,
    hasPendingTickets,
    setLatestUserMessageTime,
    renderPermissionForTask,
    renderPermissionForDraft,
    getDraftPermissionHint,
    hidePermissionControl: () => permissionUI.hide(),
    closePermissionPanel: () => permissionUI.closePanel(),
    isPermissionPanelOpen: () => permissionUI.isPanelOpen(),
    hasTurboConfirmed: () => permissionUI.hasTurboConfirmed(),
    tickCountdowns,
    dispose,
  };
}
