// Shared vocabularies and pure helpers for approval tickets and per-endpoint permission tiers.

export const TIERS = Object.freeze(['ask', 'auto_edit', 'turbo', 'host']);
export const CONFIGURABLE_TIERS = Object.freeze(['ask', 'auto_edit', 'turbo']);

export const ENDPOINTS = Object.freeze([
  'claude_app',
  'claude_cli',
  'codex_app',
  'codex_cli',
  'antigravity_app',
  'antigravity_cli',
  'trae',
]);

export const HOST_ONLY_ENDPOINTS = new Set(['antigravity_app', 'trae']);
export const CONFIGURABLE_ENDPOINTS = new Set([
  'claude_app',
  'claude_cli',
  'codex_app',
  'codex_cli',
  'antigravity_cli',
]);

export const DECISION_ORDER = Object.freeze([
  'allow_once',
  'allow_session',
  'deny',
  'deny_with_message',
  'deny_and_stop',
]);

export const BUSINESS_DECISION_ORDER = Object.freeze(['approve', 'reject']);
export const BUSINESS_ALLOW_DECISIONS = new Set(['approve']);
export const BUSINESS_DENY_DECISIONS = new Set(['reject']);

export function isBusinessTicket(ticket) {
  return ticket?.kind === 'business_action' || ticket?.kind === 'external'
    || ticket?.channel === 'business_api' || ticket?.channel === 'external'
    || (Array.isArray(ticket?.options) && ticket.options.some(option => option && typeof option === 'object'));
}

export function resolveBusinessOptions(ticket) {
  if (!isBusinessTicket(ticket) || !Array.isArray(ticket.options) || !Array.isArray(ticket.actions)) return [];
  const defaults = {approve: '确认执行', reject: '暂不执行'};
  return BUSINESS_DECISION_ORDER.flatMap(id => {
    const option = ticket.options.find(opt => opt && typeof opt === 'object' && opt.id === id);
    if (!option || !ticket.actions.includes(id)) return [];
    return [{id, label: typeof option.label === 'string' && option.label.trim() ? option.label : defaults[id]}];
  });
}

export const ALLOW_DECISIONS = new Set(['allow_once', 'allow_session']);
export const DENY_DECISIONS = new Set(['deny', 'deny_with_message', 'deny_and_stop']);
export const TERMINAL_STATES = new Set(['approved', 'denied', 'decided', 'expired', 'superseded', 'cancelled']);

export const TURBO_CONFIRM_STORAGE_KEY = 'tatai-turbo-risk-confirmed';
export const COMMAND_FOLD_LINES = 8;
export const COMMAND_FOLD_CHARS = 480;

export function isTerminalState(state) {
  return TERMINAL_STATES.has(state);
}

// Preserve only valid decisions actually offered in ticket.actions (never invent hidden buttons).
export function isExternalTicket(ticket) {
  return isBusinessTicket(ticket);
}

export function externalOptionMeta(ticket, actionId) {
  const option = Array.isArray(ticket?.options) ? ticket.options.find(option => option && typeof option === 'object' && option.id === actionId) : null;
  return {id: actionId, label: typeof option?.label === 'string' && option.label.trim() ? option.label : actionId, style: option?.style || ''};
}

export function filterAllowedActions(actions, ticket = null) {
  if (!Array.isArray(actions)) return [];
  const seen = new Set();
  const out = [];
  for (const action of actions) {
    if ((isExternalTicket(ticket) ? typeof action === 'string' && action.trim().length > 0 : DECISION_ORDER.includes(action)) && !seen.has(action)) {
      seen.add(action);
      out.push(action);
    }
  }
  return out;
}

// True when a pending ticket only offers deny-type decisions (typically constrained by remote_cap).
export function isRemoteCappedPending(ticket) {
  if (isBusinessTicket(ticket) || !ticket || ticket.state !== 'pending') return false;
  const actions = filterAllowedActions(ticket.actions);
  if (!actions.length) return false;
  const hasAllow = actions.some((action) => ALLOW_DECISIONS.has(action));
  if (hasAllow) return false;
  const hasDeny = actions.some((action) => DENY_DECISIONS.has(action));
  if (!hasDeny) return false;
  if (Array.isArray(ticket.options) && ticket.options.length > 0) {
    return ticket.options.some((action) => ALLOW_DECISIONS.has(action));
  }
  return true;
}

// True when a cancelled ticket was invalidated by a board restart (decisions.md D7).
export function isRestartCancelled(ticket) {
  if (!ticket || ticket.state !== 'cancelled') return false;
  const reason = String(ticket.state_reason || '');
  return /看板重启|重启.*作废|重启.*重新发起|重启|restart/i.test(reason);
}

// True when a ticket snapshot already carries in-memory detail content.
export function hasTicketDetail(ticket) {
  if (isBusinessTicket(ticket)) return true;
  const detail = ticket?.detail;
  if (!detail || typeof detail !== 'object') return false;
  if (typeof detail.command === 'string' && detail.command.length > 0) return true;
  if (typeof detail.cwd === 'string' && detail.cwd.length > 0) return true;
  if (Array.isArray(detail.files) && detail.files.length > 0) return true;
  if (Array.isArray(detail.actions) && detail.actions.length > 0) return true;
  if (detail.raw !== undefined && detail.raw !== null) return true;
  return false;
}

export function countLines(text) {
  const raw = String(text || '');
  if (!raw) return 0;
  return raw.replace(/\r?\n$/, '').split(/\r?\n/).length;
}

export function formatCountdown(expiresAt, nowSec = Date.now() / 1000) {
  const target = Number(expiresAt);
  if (!Number.isFinite(target) || target <= 0) return null;
  const remaining = Math.max(0, Math.ceil(target - nowSec));
  if (remaining <= 0) {
    return {remainingSeconds: 0, text: '00:00', expired: true, urgent: true};
  }
  let text;
  if (remaining >= 6000) {
    const hours = Math.floor(remaining / 3600);
    const mins = Math.floor((remaining % 3600) / 60);
    const secs = remaining % 60;
    text = `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  } else {
    const mins = Math.floor(remaining / 60);
    const secs = remaining % 60;
    text = `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  }
  return {
    remainingSeconds: remaining,
    text,
    expired: false,
    urgent: remaining <= 60,
  };
}

export function resolveSessionEndpoint(task, {antigravityUsesCli = false} = {}) {
  if (task?.endpoint && ENDPOINTS.includes(task.endpoint)) return task.endpoint;
  const provider = task?.provider || 'codex';
  if (provider === 'trae') return 'trae';
  if (provider === 'antigravity') return antigravityUsesCli ? 'antigravity_cli' : 'antigravity_app';
  if (provider === 'claude') return 'claude_cli';
  return 'codex_cli';
}

export function resolveDraftEndpoint(host, {antigravityUsesCli = false} = {}) {
  if (host === 'claude') return 'claude_cli';
  if (host === 'antigravity') return antigravityUsesCli ? 'antigravity_cli' : 'antigravity_app';
  if (host === 'trae') return 'trae';
  return 'codex_cli';
}

export function allowedTiersForEndpoint(endpoint, permissionsSnapshot = null) {
  const ep = permissionsSnapshot?.endpoints?.[endpoint];
  if (Array.isArray(ep?.allowed_tiers) && ep.allowed_tiers.length > 0) {
    return ep.allowed_tiers.slice();
  }
  if (HOST_ONLY_ENDPOINTS.has(endpoint)) return ['host'];
  return CONFIGURABLE_TIERS.slice();
}

export function isReadonlyEndpoint(endpoint, permissionsSnapshot = null) {
  const ep = permissionsSnapshot?.endpoints?.[endpoint];
  if (ep && typeof ep.readonly === 'boolean') return ep.readonly;
  const allowed = allowedTiersForEndpoint(endpoint, permissionsSnapshot);
  return allowed.length === 1 && allowed[0] === 'host';
}

export function endpointDisplayName(endpoint, permissionsSnapshot, t) {
  const ep = permissionsSnapshot?.endpoints?.[endpoint];
  if (ep?.display_name) return ep.display_name;
  return t(`permissions.endpoints.${endpoint}`, undefined, endpoint || '');
}

export function tierLabel(tier, t) {
  const key = TIERS.includes(tier) ? tier : 'ask';
  return t(`permissions.tiers.${key}`, undefined, key);
}

export function tierDescription(tier, permissionsSnapshot, t) {
  const opt = Array.isArray(permissionsSnapshot?.tier_options)
    ? permissionsSnapshot.tier_options.find((item) => item?.id === tier)
    : null;
  if (opt?.description) return opt.description;
  const key = TIERS.includes(tier) ? tier : 'ask';
  return t(`permissions.descriptions.${key}`, undefined, '');
}

export function viaLabel(decidedBy, t, ticket = null) {
  const via = decidedBy?.via;
  if (via === 'system') {
    if (ticket && ticket.state !== 'expired') {
      return t('approvals.via.system_sync', undefined, '系统同步');
    }
    return t('approvals.via.system', undefined, '系统超时');
  }
  if (via === 'local' || via === 'remote' || via === 'feishu') {
    return t(`approvals.via.${via}`, undefined, via);
  }
  return t('approvals.via.unknown', undefined, '其他端');
}

export function viaBadgeLabel(decidedBy, t, ticket = null) {
  const via = decidedBy?.via;
  if (via === 'feishu') {
    if (ticket?.state === 'denied') return t('approvals.viaBadge.feishu_denied', undefined, '经飞书拒绝');
    if (ticket?.state === 'cancelled') return t('approvals.viaBadge.feishu_cancelled', undefined, '经飞书取消');
    return t('approvals.viaBadge.feishu', undefined, '经飞书确认');
  }
  if (via === 'system') {
    if (ticket?.state === 'expired') return t('approvals.viaBadge.system_expired', undefined, '系统超时');
    return t('approvals.viaBadge.system', undefined, '经系统同步');
  }
  if (via === 'local') return t('approvals.viaBadge.local', undefined, '本机');
  if (via === 'remote') return t('approvals.viaBadge.remote', undefined, '远程设备');
  return t('approvals.viaBadge.unknown', undefined, '其他端');
}

export function safeHttpUrl(raw) {
  if (typeof raw !== 'string') return '';
  const trimmed = raw.trim();
  if (!trimmed) return '';
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : '';
  } catch {
    return '';
  }
}

export function outcomeKeyForTicket(ticket) {
  if (!ticket) return 'cancelled';
  if (isBusinessTicket(ticket)) {
    if (ticket.state === 'approved') return 'business_approved';
    if (ticket.state === 'denied') return 'business_rejected';
  }
  if (ticket.state === 'decided') return 'decided';
  if (ticket.state === 'approved') {
    return ticket.decision === 'allow_session' ? 'approved_session' : 'approved_once';
  }
  if (ticket.state === 'denied') {
    if (ticket.decision === 'deny_and_stop') return 'denied_and_stop';
    if (ticket.decision === 'deny_with_message') return 'denied_with_message';
    return 'denied';
  }
  if (ticket.state === 'expired') return 'expired';
  if (ticket.state === 'superseded') return 'superseded';
  if (isRestartCancelled(ticket)) return 'restart_cancelled';
  return 'cancelled';
}

export function classifyDiffLines(diffText) {
  const lines = String(diffText || '').replace(/\r\n/g, '\n').split('\n');
  return lines.map((line) => {
    if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff ') || line.startsWith('index ')) {
      return {type: 'meta', text: line};
    }
    if (line.startsWith('@@')) return {type: 'hunk', text: line};
    if (line.startsWith('+')) return {type: 'add', text: line};
    if (line.startsWith('-')) return {type: 'del', text: line};
    return {type: 'ctx', text: line};
  });
}

export function formatRawDetail(raw) {
  if (raw === undefined || raw === null) return '';
  if (typeof raw === 'string') return raw;
  try {
    return JSON.stringify(raw, null, 2);
  } catch {
    return String(raw);
  }
}
