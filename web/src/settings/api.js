// API client for Settings (M4-1), Health Panel (M4-2), and Onboarding (M4-3).
// Every call flows through `Tatai.net.request()` with explicit HTTP methods.

async function requestJson(net, path, options = {}) {
  const init = {
    cache: 'no-store',
    ...options,
  };
  if (options.body !== undefined && typeof options.body !== 'string') {
    init.headers = {'Content-Type': 'application/json', ...(options.headers || {})};
    init.body = JSON.stringify(options.body);
  }
  const response = await net.request(path, init);
  let data = {};
  try {
    const text = await response.text();
    data = text ? JSON.parse(text) : {};
  } catch {
    data = {};
  }
  return {ok: response.ok, status: response.status, data};
}

// ----- Local Admin (/api/admin/*) ------------------------------------------------------------------------

export function fetchAdminHealth(net, {probe = false, refresh = false} = {}) {
  const params = [];
  if (probe) params.push('probe=1');
  if (refresh) params.push('refresh=1');
  const qs = params.length ? `?${params.join('&')}` : '';
  return requestJson(net, `/api/admin/health${qs}`, {method: 'GET'});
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

export function fetchAdminStorage(net) {
  return requestJson(net, '/api/admin/storage', {method: 'GET'});
}

export function pruneAdminStorage(net, payload = {dry_run: true, max_age_days: 30}) {
  return requestJson(net, '/api/admin/storage/prune', {method: 'POST', body: payload});
}

export function clearAdminStorage(net, payload) {
  return requestJson(net, '/api/admin/storage/clear', {method: 'POST', body: payload});
}

export function fetchAppPrefs(net) {
  return requestJson(net, '/api/admin/app-prefs', {method: 'GET'});
}

export function saveAppPrefs(net, payload) {
  return requestJson(net, '/api/admin/app-prefs', {method: 'PUT', body: payload});
}

// ----- Permissions & Antigravity Transport ---------------------------------------------------------------

export function fetchPermissionsSettings(net) {
  return requestJson(net, '/api/permissions', {method: 'GET'});
}

export function savePermissionsSettings(net, payload) {
  return requestJson(net, '/api/permissions', {method: 'PUT', body: payload});
}

export function fetchAntigravityTransport(net) {
  return requestJson(net, '/api/antigravity-transport', {method: 'GET'});
}

export function updateAntigravityTransport(net, mode) {
  return requestJson(net, '/api/antigravity-transport', {method: 'POST', body: {mode}});
}

export function getWorktrees(net) {
  return requestJson(net, '/api/worktrees', {method: 'GET'});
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
