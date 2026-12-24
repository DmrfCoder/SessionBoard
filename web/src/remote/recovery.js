export const WAKE_AFTER_MS = 3000;
export const CLOCK_JUMP_WAKE_MS = 15000;
export const RECOVERY_GRACE_MS = 3500;
const STALLED_HANDSHAKE_MS = 10000;
const WAKE_RETRY_MS = [600, 1200];

export function isTransientDisconnect(reason) {
  return reason === 'unreachable' || reason === 'interrupted';
}

export function recoveryDeadline(status, reason) {
  if (!isTransientDisconnect(reason)) return null;
  return status.recoveryUntil ?? (status.state === 'connected' ? Date.now() + RECOVERY_GRACE_MS : null);
}

export class ConnectionDiagnostics {
  #records = [];

  get records() { return Object.freeze(this.#records.slice()); }

  record(event, {state, session}, {reason = null, code = null, authenticated = false, opened = false} = {}) {
    this.#records.push(Object.freeze({
      at: Date.now(), event, state, session, reason,
      code: Number.isInteger(code) ? code : null,
      authenticated: authenticated === true,
      opened: opened === true,
    }));
    if (this.#records.length > 20) this.#records.shift();
  }
}

// Shared foreground recovery policy for both paired and share-guest connections.
export class WakeRecovery {
  #pending = null;
  #retry = WAKE_RETRY_MS.length;

  startRetries() { this.#retry = 0; }

  retryDelay(reason) {
    if (isTransientDisconnect(reason) && this.#retry < WAKE_RETRY_MS.length) {
      return WAKE_RETRY_MS[this.#retry++];
    }
    this.reset();
    return null;
  }

  reset() { this.#retry = WAKE_RETRY_MS.length; }

  resume(connection, {hiddenMs = 0, forceProbe = false, staleLink = false} = {}, {
    startedAt, beginProbe, finishProbe, onProbeFailure, restart, timers,
  }) {
    const {state} = connection.status;
    if (this.#pending && !(hiddenMs >= WAKE_AFTER_MS && (state === 'connecting' || state === 'waiting'))) {
      return this.#pending;
    }
    const client = connection.client;
    if (state === 'idle' || state === 'stopped') return Promise.resolve(false);
    if (state === 'connected' && !client) return Promise.resolve(false);
    if (state === 'connected' && !(hiddenMs >= WAKE_AFTER_MS || forceProbe || staleLink || client.needsProbe)) return Promise.resolve(true);
    const replace = state === 'waiting' || (state === 'connecting'
      && (hiddenMs >= WAKE_AFTER_MS || Date.now() - startedAt >= STALLED_HANDSHAKE_MS));

    if (!replace && state === 'connecting') return connection.whenConnected().then(() => true, () => false);

    const pending = Promise.resolve().then(async () => {
      if (connection.status.terminal) return false;
      const probed = state === 'connected' && connection.client === client;
      if (probed) {
        beginProbe();
        const alive = await client.probe().catch(() => false);
        if (connection.client === client && alive) {
          finishProbe();
          return true;
        }
      }
      const status = connection.status;
      if (status.terminal) return false;
      if (state === 'connected' && connection.client !== client
          && (status.state !== 'waiting' || !isTransientDisconnect(status.reason))) return status.state === 'connected';
      if (probed) onProbeFailure();
      this.startRetries();
      restart((state === 'connected' ? status.recoveryUntil : null) ?? Date.now() + RECOVERY_GRACE_MS);
      return this.#waitForRetry(connection, timers);
    });
    const result = pending.finally(() => { if (this.#pending === result) this.#pending = null; });
    this.#pending = result;
    return result;
  }

  #waitForRetry(connection, timers) {
    if (!connection.status.recovering) return connection.status.state === 'connected';
    return new Promise((resolve) => {
      const finish = () => {
        unsubscribe();
        timers.clearTimeout(timer);
        resolve(connection.status.state === 'connected' && !connection.status.recovering);
      };
      const unsubscribe = connection.subscribe((status) => { if (!status.recovering) finish(); });
      const timer = timers.setTimeout(finish, 15000);
    });
  }
}

// Mobile browsers may report the same wake through several lifecycle events.
export function listenForWake(doc, win, onWake, onHide) {
  let hiddenAt = doc.visibilityState === 'hidden' ? Date.now() : null;
  let lastWakeAt = -Infinity;
  const rememberHidden = () => {
    if (hiddenAt !== null) return;
    hiddenAt = Date.now();
    onHide?.();
  };
  const wake = (event) => {
    if (doc.visibilityState !== 'visible') return;
    const now = Date.now();
    if (hiddenAt === null && now - lastWakeAt < 250) return;
    const hiddenMs = hiddenAt === null ? 0 : Math.max(0, now - hiddenAt);
    hiddenAt = null;
    lastWakeAt = now;
    onWake({hiddenMs, forceProbe: event?.type === 'online'});
  };
  doc.addEventListener('visibilitychange', (event) => {
    if (doc.visibilityState === 'hidden') rememberHidden();
    else wake(event);
  });
  win.addEventListener('pagehide', rememberHidden);
  for (const event of ['pageshow', 'focus', 'online']) win.addEventListener(event, wake);
}
