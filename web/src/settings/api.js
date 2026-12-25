// API client for Settings (M4-1), Health Panel (M4-2), and Onboarding (M4-3).
// Every call flows through `Tatai.net.request()` with explicit HTTP methods.

export async function requestJson(net, path, {
  signal,
  timeoutMs = net.transport?.name === 'relay' ? 20000 : 12000,
  ...options
} = {}) {
  const controller = new AbortController();
  // Closing a tab cancels its reads. A submitted write can still report its outcome.
  const tabSignal = !options.method || options.method === 'GET' ? net.settingsSignal : null;
  const signals = new Set([signal, tabSignal].filter(Boolean));
  const abort = () => controller.abort(new DOMException('请求已取消', 'AbortError'));
  for (const source of signals) {
    if (source.aborted) abort();
    else source.addEventListener('abort', abort, {once: true});
  }
  const timer = setTimeout(() => controller.abort(new Error('请求超时，请检查连接后重试')), timeoutMs);
  let rejectAbort;
  const aborted = new Promise((_, reject) => {
    rejectAbort = () => reject(controller.signal.reason);
  });
  controller.signal.addEventListener('abort', rejectAbort, {once: true});
  try {
    if (controller.signal.aborted) throw controller.signal.reason;
    const init = {cache: 'no-store', ...options, signal: controller.signal};
    if (options.body !== undefined && typeof options.body !== 'string') {
      init.headers = {'Content-Type': 'application/json', ...(options.headers || {})};
      init.body = JSON.stringify(options.body);
    }
    const request = async () => {
      const response = await net.request(path, init);
      const body = await response.text();
      let data = {};
      try {
        data = body ? JSON.parse(body) : {};
      } catch {
        // Preserve HTTP status when the response contains a non-JSON error page.
      }
      return {ok: response.ok, status: response.status, data};
    };
    return await Promise.race([aborted, request()]);
  } finally {
    clearTimeout(timer);
    controller.signal.removeEventListener('abort', rejectAbort);
    for (const source of signals) source.removeEventListener('abort', abort);
  }
}

// One active read per controller. Consumers check isCurrent before publishing results.
export function createLatestSettingsLoad() {
  let seq = 0;
  let controller = null;
  function cancel() {
    seq++;
    controller?.abort();
    controller = null;
  }
  return {
    cancel,
    start() {
      cancel();
      controller = new AbortController();
      const current = seq;
      return {signal: controller.signal, isCurrent: () => current === seq};
    },
  };
}

// ----- Local Admin (/api/admin/*) ------------------------------------------------------------------------

export function fetchAdminHealth(net, {probe = false, refresh = false, ...options} = {}) {
  const params = [];
  if (probe) params.push('probe=1');
  if (refresh) params.push('refresh=1');
  const qs = params.length ? `?${params.join('&')}` : '';
  return requestJson(net, `/api/admin/health${qs}`, {...options, method: 'GET'});
}

export function installHostHooks(net, host, payload = {}) {
  return requestJson(net, `/api/admin/hosts/${encodeURIComponent(host)}/install`, {method: 'POST', body: payload});
}

export function uninstallHostHooks(net, host, payload = {}) {
  return requestJson(net, `/api/admin/hosts/${encodeURIComponent(host)}/uninstall`, {method: 'POST', body: payload});
}

export function repairHostHooks(net, host, payload = {}) {
  return requestJson(net, `/api/admin/hosts/${encodeURIComponent(host)}/repair`, {method: 'POST', body: payload});
}

export function fetchAdminStorage(net, options = {}) {
  return requestJson(net, '/api/admin/storage', {...options, method: 'GET'});
}

export function pruneAdminStorage(net, payload = {dry_run: true, max_age_days: 30}) {
  return requestJson(net, '/api/admin/storage/prune', {method: 'POST', body: payload});
}

export function clearAdminStorage(net, payload) {
  return requestJson(net, '/api/admin/storage/clear', {method: 'POST', body: payload});
}

export function fetchAppPrefs(net, options = {}) {
  return requestJson(net, '/api/admin/app-prefs', {...options, method: 'GET'});
}

export function saveAppPrefs(net, payload) {
  return requestJson(net, '/api/admin/app-prefs', {method: 'PUT', body: payload});
}

export function fetchAdminUpdate(net, options = {}) {
  return requestJson(net, '/api/admin/update', {...options, method: 'GET'});
}

export function checkAdminUpdate(net) {
  return requestJson(net, '/api/admin/update/check', {method: 'POST', body: {}, timeoutMs: 35000});
}

export function applyAdminUpdate(net, payload = {}) {
  return requestJson(net, '/api/admin/update/apply', {method: 'POST', body: payload, timeoutMs: 30000});
}

export function saveAdminUpdateSettings(net, payload) {
  return requestJson(net, '/api/admin/update/settings', {method: 'PUT', body: payload});
}

// ----- Permissions & Antigravity Transport ---------------------------------------------------------------

export function fetchPermissionsSettings(net) {
  return requestJson(net, '/api/permissions', {method: 'GET'});
}

export function savePermissionsSettings(net, payload) {
  return requestJson(net, '/api/permissions', {method: 'PUT', body: payload});
}

export function fetchAntigravityTransport(net, options = {}) {
  return requestJson(net, '/api/antigravity-transport', {...options, method: 'GET'});
}

export function updateAntigravityTransport(net, mode) {
  return requestJson(net, '/api/antigravity-transport', {method: 'POST', body: {mode}});
}

export function fetchConcurrencySettings(net, options = {}) {
  return requestJson(net, '/api/concurrency/settings', {...options, method: 'GET'});
}

export function updateConcurrencySettings(net, payload) {
  return requestJson(net, '/api/concurrency/settings', {method: 'POST', body: payload});
}

export function getWorktrees(net, options = {}) {
  return requestJson(net, '/api/worktrees', {...options, method: 'GET'});
}

export function setWorktreeSettings(net, payload) {
  return requestJson(net, '/api/worktrees/settings', {method: 'POST', body: payload});
}

// ----- Remote Relay & Devices (/api/remote/*) ------------------------------------------------------------

export function fetchRemoteStatus(net) {
  return requestJson(net, '/api/remote/status', {method: 'GET'});
}

export function fetchRemoteSettings(net) {
  return requestJson(net, '/api/remote/settings', {method: 'GET'});
}

export function saveRemoteSettings(net, payload) {
  return requestJson(net, '/api/remote/settings', {method: 'PUT', body: payload});
}

export function createRemotePairing(net) {
  return requestJson(net, '/api/remote/pairing', {method: 'POST', body: {}});
}

export function cancelRemotePairing(net) {
  return requestJson(net, '/api/remote/pairing/cancel', {method: 'POST', body: {}});
}

export function fetchPairingRequests(net) {
  return requestJson(net, '/api/remote/pairing/requests', {method: 'GET'});
}

export function confirmPairingRequest(net, attemptId) {
  return requestJson(net, `/api/remote/pairing/requests/${encodeURIComponent(attemptId)}/confirm`, {method: 'POST', body: {}});
}

export function rejectPairingRequest(net, attemptId) {
  return requestJson(net, `/api/remote/pairing/requests/${encodeURIComponent(attemptId)}/reject`, {method: 'POST', body: {}});
}

export function fetchRemoteDevices(net) {
  return requestJson(net, '/api/remote/devices', {method: 'GET'});
}

export function renameRemoteDevice(net, deviceId, name) {
  return requestJson(net, `/api/remote/devices/${encodeURIComponent(deviceId)}/rename`, {method: 'POST', body: {name}});
}

export function revokeRemoteDevice(net, deviceId) {
  return requestJson(net, `/api/remote/devices/${encodeURIComponent(deviceId)}/revoke`, {method: 'POST', body: {}});
}

export function resetRemoteIdentity(net) {
  return requestJson(net, '/api/remote/identity/reset', {method: 'POST', body: {confirm: true}});
}

export function reconnectRemote(net) {
  return requestJson(net, '/api/remote/reconnect', {method: 'POST', body: {}});
}

// ----- Single-Session Sharing (/api/shares/*) ------------------------------------------------------------

export function fetchShares(net, {sessionId = null, includeInactive = false} = {}) {
  const params = [];
  if (sessionId) params.push(`session_id=${encodeURIComponent(sessionId)}`);
  if (includeInactive) params.push('include_inactive=1');
  const qs = params.length ? `?${params.join('&')}` : '';
  return requestJson(net, `/api/shares${qs}`, {method: 'GET'});
}

export function revokeShare(net, shareId) {
  return requestJson(net, `/api/shares/${encodeURIComponent(shareId)}/revoke`, {method: 'POST', body: {}});
}

// ----- Feishu Channel (/api/feishu/*) --------------------------------------------------------------------

export function fetchFeishuStatus(net) {
  return requestJson(net, '/api/feishu/status', {method: 'GET'});
}

export function fetchFeishuSettings(net) {
  return requestJson(net, '/api/feishu/settings', {method: 'GET'});
}

export function saveFeishuSettings(net, payload) {
  return requestJson(net, '/api/feishu/settings', {method: 'PUT', body: payload});
}

export function testFeishuToken(net, payload = {}) {
  return requestJson(net, '/api/feishu/test-token', {method: 'POST', body: payload});
}

export function sendFeishuTestCard(net, payload = {}) {
  return requestJson(net, '/api/feishu/test-card', {method: 'POST', body: payload});
}

export function reconnectFeishu(net) {
  return requestJson(net, '/api/feishu/reconnect', {method: 'POST', body: {}});
}

export function requestFeishuBindCode(net) {
  return requestJson(net, '/api/feishu/bind-code', {method: 'POST', body: {}});
}

export function bindFeishuTarget(net, payload) {
  return requestJson(net, '/api/feishu/bind-target', {method: 'POST', body: payload});
}

export function unbindFeishu(net) {
  return requestJson(net, '/api/feishu/unbind', {method: 'POST', body: {}});
}

// ----- Multi-Agent Team Presets & Role Library (/api/teams/*) --------------------------------------------

export function fetchTeamsCatalog(net) {
  return requestJson(net, '/api/teams/catalog', {method: 'GET'});
}

export function saveTeamsCatalog(net, payload) {
  return requestJson(net, '/api/teams/catalog', {method: 'PUT', body: payload});
}

export function fetchTeamsEffectiveness(net, {windowDays = 7, splitAt = null, preset = ''} = {}, options = {}) {
  const params = [];
  const days = Number(windowDays);
  if (Number.isFinite(days) && days > 0) {
    params.push(`window_days=${Math.round(days)}`);
  }
  if (splitAt !== null && splitAt !== undefined && String(splitAt).trim() !== '') {
    params.push(`split_at=${encodeURIComponent(String(splitAt).trim())}`);
  }
  const cleanPreset = String(preset || '').trim();
  if (cleanPreset) {
    params.push(`preset=${encodeURIComponent(cleanPreset)}`);
  }
  const qs = params.length ? `?${params.join('&')}` : '';
  return requestJson(net, `/api/teams/effectiveness${qs}`, {...options, method: 'GET'});
}

// ----- Schedules (/api/schedules/*) ----------------------------------------------------------------------

export function createScheduleJob(net, payload = {}) {
  return requestJson(net, '/api/schedules', {method: 'POST', body: payload || {}});
}

export function pauseScheduleJob(net, jobId) {
  return requestJson(net, `/api/schedules/${encodeURIComponent(jobId)}/pause`, {method: 'POST', body: {}});
}

export function resumeScheduleJob(net, jobId) {
  return requestJson(net, `/api/schedules/${encodeURIComponent(jobId)}/resume`, {method: 'POST', body: {}});
}

export function runScheduleJobNow(net, jobId) {
  return requestJson(net, `/api/schedules/${encodeURIComponent(jobId)}/run-now`, {method: 'POST', body: {}});
}
