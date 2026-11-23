// Runtime backend capability detection (`Tatai.capabilities`).
// Allows the unified web frontend (web/src/) to work seamlessly against both:
// - Tatai backend (supports /api/admin/*, /api/remote/*, /api/permissions, /api/approvals/*, /pin)
// - Legacy SessionBoard backend (lacks those routes; probes cleanly degrade without 404 loops or broken UI)

export function createCapabilities({isRelay = false} = {}) {
  const state = {
    console: isRelay ? true : null,
    approvals: isRelay ? true : null,
    pin: isRelay ? true : null,
  };
  const listeners = new Set();

  function get() {
    return {...state};
  }

  function set(patch = {}) {
    if (!patch || typeof patch !== 'object') return get();
    let changed = false;
    for (const key of ['console', 'approvals', 'pin']) {
      if (patch[key] === undefined) continue;
      const next = patch[key] === null ? null : Boolean(patch[key]);
      if (state[key] !== next) {
        state[key] = next;
        changed = true;
      }
    }
    if (changed) {
      const snap = get();
      for (const fn of listeners) {
        try {
          fn(snap);
        } catch {
          // ignore listener errors
        }
      }
    }
    return get();
  }

  function subscribe(fn) {
    if (typeof fn !== 'function') return () => {};
    listeners.add(fn);
    return () => listeners.delete(fn);
  }

  function detectFromSessions(sessions) {
    if (!Array.isArray(sessions) || !sessions.length) return get();
    const hasPinField = sessions.some((item) => item && Object.prototype.hasOwnProperty.call(item, 'pinned'));
    const hasPermField = sessions.some(
      (item) =>
        item &&
        (Object.prototype.hasOwnProperty.call(item, 'permission_tier') ||
          Object.prototype.hasOwnProperty.call(item, 'pending_approvals')),
    );
    const patch = {};
    if (hasPinField) patch.pin = true;
    else if (state.console === false && state.pin === null) patch.pin = false;
    if (hasPermField) patch.approvals = true;
    else if (state.console === false && state.approvals === null) patch.approvals = false;
    if (Object.keys(patch).length) set(patch);
    return get();
  }

  return {
    get,
    set,
    subscribe,
    detectFromSessions,
    supportsConsole: () => state.console === true,
    supportsApprovals: () => state.approvals !== false,
    supportsPin: () => state.pin !== false,
  };
}
