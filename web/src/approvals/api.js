// HTTP client for approval ticket and permission tier APIs.
// All requests flow strictly through Tatai.net (never calling global fetch directly),
// ensuring identical behavior across the local board and the encrypted relay web shell.

async function parseBody(response) {
  if (!response) return {data: null, parseError: true};
  if (typeof response.text === 'function') {
    const raw = await response.text();
    if (!raw) return {data: {}, parseError: false};
    try {
      return {data: JSON.parse(raw), parseError: false};
    } catch {
      return {data: null, parseError: true};
    }
  }
  if (typeof response.json === 'function') {
    try {
      return {data: await response.json(), parseError: false};
    } catch {
      return {data: null, parseError: true};
    }
  }
  return {data: null, parseError: true};
}

export async function requestJson(net, path, options = {}) {
  if (!net || typeof net.request !== 'function') {
    throw new Error('Tatai.net.request is unavailable');
  }
  const init = {cache: 'no-store', ...options};
  const response = await net.request(path, init);
  const {data, parseError} = await parseBody(response);
  return {
    ok: Boolean(response?.ok),
    status: Number(response?.status || 0),
    data: data && typeof data === 'object' ? data : {},
    parseError,
  };
}

export function fetchSessionApprovals(net, sessionId) {
  const qs = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : '';
  return requestJson(net, `/api/approvals${qs}`, {method: 'GET'});
}

export function fetchApprovalDetail(net, ticketId) {
  return requestJson(net, `/api/approvals/${encodeURIComponent(ticketId)}`, {method: 'GET'});
}

export function decideApproval(net, ticketId, {decision, message, sessionId, metadata} = {}) {
  const payload = {decision};
  if (typeof message === 'string') payload.message = message;
  if (sessionId !== undefined) payload.session_id = sessionId;
  if (metadata && typeof metadata === 'object' && !Array.isArray(metadata)) payload.metadata = metadata;
  return requestJson(net, `/api/approvals/${encodeURIComponent(ticketId)}/decide`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
}

export function fetchPermissions(net) {
  return requestJson(net, '/api/permissions', {method: 'GET'});
}

export function updateSessionPermission(net, sessionId, tier) {
  return requestJson(net, `/api/sessions/${encodeURIComponent(sessionId)}/permission`, {
    method: 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({tier}),
  });
}
