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
  const submittingIds = new Set();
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
    onBeforeOpen: () => {
      if (typeof hooks.onBeforePermissionOpen === 'function') hooks.onBeforePermissionOpen();
    },
    onSelectTier: async (sessionId, tier) => {
      const res = await updateSessionPermission(net, sessionId, tier);
      if (res.ok) {
        const updated = {
          permission_tier: res.data.permission_tier,
          permission_override: res.data.permission_override ?? null,
          endpoint: res.data.endpoint,
        };
        if (lastTask && lastTask.session_id === sessionId) {
          lastTask = {...lastTask, ...updated};
        }
        if (typeof hooks.onTaskPermissionChanged === 'function') {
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

  function renderCurrentStream() {
    const stream = getStreamEl();
    if (!stream) return;
    if (!selectedSessionId) {
      cards.render(stream, [], {permissionsSnapshot});
      syncTimer();
      return;
    }
    const list = ticketsBySession.get(selectedSessionId) || [];
    const latestUserMessageTime = latestUserTimeBySession.get(selectedSessionId) || 0;
    cards.render(stream, list, {permissionsSnapshot, sessionId: selectedSessionId, latestUserMessageTime});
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
    const pendingMissing = tickets.filter(
      (ticket) => ticket?.state === 'pending' && !hasTicketDetail(ticket) && !detailRequested.has(ticket.id),
    );
    if (!pendingMissing.length) return;
    for (const ticket of pendingMissing) {
      detailRequested.add(ticket.id);
      try {
        const res = await fetchApprovalDetail(net, ticket.id);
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
        permissionsPromise = null;
      }
      return permissionsSnapshot;
    })();
    return permissionsPromise;
  }

  async function fetchApprovalsOnce(sessionId) {
    if (capabilities && capabilities.get().approvals === false) {
      return ticketsBySession.get(sessionId) || [];
    }
    try {
      const res = await fetchSessionApprovals(net, sessionId);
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
        } while (refreshAgainSessions.has(sessionId));
      } finally {
        inFlightBySession.delete(sessionId);
      }
      return result;
    })();
    inFlightBySession.set(sessionId, job);
    return job;
  }

  function selectSession(sessionId, task = null) {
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
    if (!task || !task.session_id) return Promise.resolve([]);
    const hasApprovalSignals = Number(task.pending_approvals || 0) > 0 || Boolean(task.permission_tier);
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
    const via = viaLabel(ticket?.decided_by, t);
    return t('approvals.conflictAlreadyDecided', {via}, `该审批已被${via}处理，已自动同步最新结果`);
  }

  async function decideTicket(ticketId, decision, message = null, sessionHint = null) {
    if (!ticketId || !decision || submittingIds.has(ticketId)) return null;
    const sid = sessionHint || findTicketSession(ticketId);
    submittingIds.add(ticketId);
    cards.setSubmitting(ticketId, decision);
    cards.setNotice(ticketId, null);
    if (selectedSessionId === sid) renderCurrentStream();

    let result = null;
    try {
      const res = await decideApproval(net, ticketId, {
        decision,
        ...(typeof message === 'string' ? {message} : {}),
      });
      result = res;

      if (res.ok) {
        cards.clearDraft(ticketId);
        const ticket = res.data?.ticket;
        if (ticket && sid) replaceTicketInSession(sid, ticket);
        if (res.data?.delivered === false) {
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
        cards.clearDraft(ticketId);
        let latest = res.data?.ticket || null;
        if (latest && sid) replaceTicketInSession(sid, latest);
        try {
          const fresh = await fetchApprovalDetail(net, ticketId);
          if (fresh.ok && fresh.data && fresh.data.id) {
            latest = fresh.data;
            if (sid) replaceTicketInSession(sid, latest);
          }
        } catch {
          // Keep 409 ticket snapshot when follow-up GET fails.
        }
        cards.setNotice(ticketId, {
          type: 'info',
          text: conflictMessageFor(res.data?.code || res.data?.error, latest),
        });
        cards.markExpanded(ticketId, true);
        if (typeof hooks.onSessionsChanged === 'function') hooks.onSessionsChanged();
      } else if (res.status === 403) {
        cards.setNotice(ticketId, {
          type: 'error',
          text: res.data?.message || t('approvals.forbiddenNotice', undefined, '当前来源受远程权限上限限制，无法执行该操作'),
        });
        if (sid) refreshSessionApprovals(sid, {force: true});
      } else if (res.status === 400) {
        cards.setNotice(ticketId, {
          type: 'error',
          text: res.data?.message || t('approvals.badRequestNotice', undefined, '审批决定无效，请检查后重试'),
        });
      } else if (res.status === 404) {
        cards.setNotice(ticketId, {
          type: 'error',
          text: res.data?.message || t('approvals.notFoundNotice', undefined, '未找到该审批票据，已刷新状态'),
        });
        if (sid) refreshSessionApprovals(sid, {force: true});
      } else {
        cards.setNotice(ticketId, {
          type: 'error',
          text: res.data?.message || t('approvals.networkErrorNotice', undefined, '提交审批决定失败，请检查连接后重试'),
        });
      }
    } catch {
      cards.setNotice(ticketId, {
        type: 'error',
        text: t('approvals.networkErrorNotice', undefined, '提交审批决定失败，请检查连接后重试'),
      });
    } finally {
      submittingIds.delete(ticketId);
      cards.setSubmitting(ticketId, null);
      if (selectedSessionId === sid) renderCurrentStream();
    }
    return result;
  }

  function bindLegacy(nextHooks = {}) {
    hooks = {...hooks, ...nextHooks};
    permissionUI.bindEvents();
  }

  function renderPermissionForTask(task, opts = {}) {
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
    const list = ticketsBySession.get(sessionId) || [];
    return list.some((ticket) => ticket?.state === 'pending');
  }

  function getSessionTickets(sessionId) {
    return (ticketsBySession.get(sessionId) || []).slice();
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
