// The browser's connection to one paired computer through the relay: a WebSocket to wss://<relay>/v1/client
// driving the protocol core (web/src/relay/client.js), with reconnects, backoff and a status the page shows.
//
// One attempt = one WebSocket + one RelayClient (a client is single-use). The status is
//   { state, reason, code, agentOnline, agentName, attempt, retryAt, session, terminal }
// - state:  'idle' (not started) | 'connecting' | 'connected' | 'waiting' (backoff before the next attempt)
//           | 'stopped' (terminal: see reason)
// - reason: why the last attempt ended, kept until the next session is up:
//     'unreachable'  the relay could not be reached (the WebSocket never opened)
//     'offline'      the relay says the computer is not online (agent_offline)
//     'rekey'        the session reached its limits or the computer's link was replaced: reconnect at once
//     'busy'         too many connections (rate_limited / too_many_clients)
//     'quota'        today's relay quota is used up
//     'tampered'     decryption, sequence or handshake failure: possibly tampered, retried
//     'outdated'     no common protocol version: this page must be reloaded
//     'interrupted'  anything else (network drop, timeout, shutdown)
//   terminal reasons (state 'stopped'): 'revoked' (authenticated revoked / device_not_recognized; the local
//   record is deleted), 'keyLost' (the stored key is unusable; the record is deleted), 'unpaired' (no
//   record), 'storage' (the key store failed), 'crypto' (no WebCrypto), 'stopped' (stop() without reason)
// - agentOnline: true while connected, false after agent_offline, otherwise null (unknown)
// - session: increases with every established session (event streams reopen on a new one)
// - protocolVersion: the negotiated version while connected, 1 otherwise
//
// Everything that touches the outside world is injected (WebSocket, timers, clock, randomness, the key
// store and the client factory), so tests drive it with fakes or a loopback relay.

import { BrokerSubscriber } from './broker.js';
import { b64urlDecode } from '../relay/bytes.js';
import { ErrorCode } from '../relay/constants.js';
import { RelayClient } from '../relay/client.js';
import { cryptoAvailable } from '../relay/crypto.js';
import { LinkUnreachable, openLink } from './link.js';
import {
  CLOCK_JUMP_WAKE_MS, ConnectionDiagnostics, isTransientDisconnect, RECOVERY_GRACE_MS, recoveryDeadline, WakeRecovery,
} from './recovery.js';
import { recordProblem } from './records.js';

const TERMINAL = new Set(['revoked', 'keyLost', 'unpaired', 'storage', 'crypto', 'stopped', 'pairing']);
// While the last attempt failed for one of these reasons, requests fail at once instead of waiting.
const FAST_FAIL = new Set(['unreachable', 'offline', 'busy', 'quota', 'outdated']);

// Backoff per reason: [first delay, cap] in seconds; each further attempt doubles, with ±20 % jitter.
export const BACKOFF = Object.freeze({
  rekey: [0, 2], interrupted: [1, 30], unreachable: [2, 30], tampered: [2, 30], offline: [5, 60],
  busy: [10, 120], quota: [900, 900], outdated: [60, 300],
});

export function classifyClose(code, {authenticated = false, opened = true} = {}) {
  if (authenticated && (code === ErrorCode.REVOKED || code === ErrorCode.DEVICE_NOT_RECOGNIZED)) return 'revoked';
  switch (code) {
    case ErrorCode.REKEY: case ErrorCode.REPLACED: return 'rekey';
    case ErrorCode.AGENT_OFFLINE: return 'offline';
    case ErrorCode.QUOTA_EXCEEDED: return 'quota';
    case ErrorCode.RATE_LIMITED: case ErrorCode.TOO_MANY_CLIENTS: return 'busy';
    case ErrorCode.DECRYPT_FAILED: case ErrorCode.REPLAY_OR_REORDER: case ErrorCode.HANDSHAKE_FAILED: case ErrorCode.BAD_KEY:
      return 'tampered';
    case ErrorCode.UNSUPPORTED_VERSION: return 'outdated';
    default: return opened ? 'interrupted' : 'unreachable';
  }
}

export function backoffDelay(reason, attempt, random = Math.random) {
  const [first, cap] = BACKOFF[reason] ?? BACKOFF.interrupted;
  if (first === 0 && attempt <= 1) return 0;
  const base = Math.min(cap, Math.max(first, 1) * 2 ** Math.max(0, attempt - 1));
  return base * (0.8 + 0.4 * random());
}

const defaultTimers = {
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: (id) => globalThis.clearTimeout(id),
  setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
  clearInterval: (id) => globalThis.clearInterval(id),
};

export class RelayConnection {
  #url; #store; #WebSocket; #timers; #random; #makeClient; #available; #isHidden;
  #agentId = null; #status; #listeners = new Set(); #generation = 0; #client = null; #socket = null;
  #retryTimer = null; #tickTimer = null; #attempt = 0;

  #wake = new WakeRecovery(); #connectingSince = 0;
  #diagnostics = new ConnectionDiagnostics();

  constructor({
    url, store, WebSocket = globalThis.WebSocket, timers = defaultTimers, random = Math.random,
    makeClient = (options) => new RelayClient(options), cryptoAvailable: available = cryptoAvailable,
    isHidden = () => globalThis.document?.visibilityState === 'hidden',
  }) {
    this.#url = url;
    this.#store = store;
    this.#WebSocket = WebSocket;
    this.#timers = timers;
    this.#random = random;
    this.#makeClient = makeClient;
    this.#available = available;
    this.#isHidden = isHidden;
    this.#status = Object.freeze({state: 'idle', reason: null, code: null, agentOnline: null, agentName: null,
      attempt: 0, retryAt: null, session: 0, terminal: false, recovering: false, recoveryUntil: null, maxStreams: 0, protocolVersion: 1});
  }

  get status() { return this.#status; }
  get diagnostics() { return this.#diagnostics.records; }
  get agentId() { return this.#agentId; }
  get client() { return this.#status.state === 'connected' ? this.#client : null; }

  // listener(status) on every change; returns the unsubscribe function.
  subscribe(listener) {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  #set(changes) {
    const next = {...this.#status, ...changes};
    next.terminal = next.state === 'stopped';
    next.protocolVersion = next.state === 'connected' ? this.#client?.version ?? 1 : 1;
    this.#status = Object.freeze(next);
    if (changes.state === 'connected') {
      this.#diagnostics.record('connected', next, {authenticated: true, opened: true});
    }
    for (const listener of [...this.#listeners]) {
      try { listener(this.#status); } catch { /* a listener's problem is its own */ }
    }
  }

  start(agentId) {
    if (this.#status.terminal) return;
    this.#agentId = agentId;
    this.broker?.close();
    try { this.broker = new BrokerSubscriber({agentId: typeof agentId === 'string' ? b64urlDecode(agentId, 32) : agentId}); }
    catch { this.broker = null; }
    if (!this.#available()) {
      this.stop('crypto');
      return;
    }
    this.#connect();
  }

  stop(reason = 'stopped') {
    this.#wake.reset();
    this.broker?.close();
    this.#discardLink('localStop');
    this.#set({state: 'stopped', reason, retryAt: null, recovering: false, recoveryUntil: null});
  }

  nudge() {
    const {state, recoveryUntil} = this.#status;
    if (state === 'waiting') {
      this.#timers.clearTimeout(this.#retryTimer);
      this.#retryTimer = null;
      this.#connect();
    } else if (state === 'connecting') {
      const now = Date.now();
      const stalled = recoveryUntil ? now >= recoveryUntil : this.#connectingSince > 0 && now - this.#connectingSince >= 2000;
      if (!stalled) return;
      this.#wake.startRetries();
      this.#restart(now + RECOVERY_GRACE_MS);
    }
  }

  resume(options) {
    return this.#wake.resume(this, options, {
      startedAt: this.#connectingSince,
      timers: this.#timers,
      beginProbe: () => this.#set({recovering: true, recoveryUntil: Date.now() + RECOVERY_GRACE_MS}),
      finishProbe: () => this.#set({recovering: false, recoveryUntil: null}),
      onProbeFailure: () => this.#diagnostics.record('probe-failed', this.#status, {opened: true}),
      restart: (deadline) => this.#restart(deadline),
    });
  }

  #restart(recoveryUntil) {
    this.#discardLink('localRestart');
    this.#attempt = 0;
    this.#connect({recovering: recoveryUntil !== null, recoveryUntil});
  }

  #discardLink(reason) {
    this.#generation++;
    this.#timers.clearTimeout(this.#retryTimer);
    this.#retryTimer = null;
    if (this.#socket) {
      this.#diagnostics.record('closed', this.#status, {
        reason, code: ErrorCode.SHUTDOWN, opened: this.#tickTimer !== null,
      });
    }
    this.#stopTicks();
    const client = this.#client;
    const socket = this.#socket;
    this.#client = this.#socket = null;
    this.broker?.reattachClient(null);
    if (client) client.close(ErrorCode.SHUTDOWN).catch(() => {});
    try { socket?.close(); } catch { /* already closed */ }
  }

  // Resolves with the connected RelayClient. Rejects at once when stopped, or (unless `wait`) when the last
  // attempt failed in a way that makes waiting pointless (computer offline, relay unreachable ...); rejects
  // after `timeoutMs` (unless `wait`); rejects with the signal's reason when aborted.
  whenConnected({signal = null, timeoutMs = 15000, wait = false} = {}) {
    const ready = () => this.#status.state === 'connected' && !this.#status.recovering && this.#client;
    if (ready()) return Promise.resolve(this.#client);
    const refusal = () => {
      if (this.#status.terminal) return new Error(`relay connection stopped: ${this.#status.reason}`);
      if (!wait && FAST_FAIL.has(this.#status.reason)
          && !(this.#status.recovering && isTransientDisconnect(this.#status.reason))) return new Error(`relay connection unavailable: ${this.#status.reason}`);
      return null;
    };
    const refused = refusal();
    if (refused) return Promise.reject(refused);
    return new Promise((resolve, reject) => {
      let timer = null;
      const done = (fn, value) => {
        unsubscribe();
        this.#timers.clearTimeout(timer);
        signal?.removeEventListener('abort', onAbort);
        fn(value);
      };
      const onAbort = () => done(reject, signal.reason ?? new DOMException('The operation was aborted.', 'AbortError'));
      const unsubscribe = this.subscribe(() => {
        if (ready()) return done(resolve, this.#client);
        const error = refusal();
        if (error) done(reject, error);
      });
      if (!wait) timer = this.#timers.setTimeout(() => done(reject, new Error('relay connection timed out')), timeoutMs);
      if (signal) {
        if (signal.aborted) return onAbort();
        signal.addEventListener('abort', onAbort, {once: true});
      }
    });
  }

  // ----- attempts -------------------------------------------------------------------------------------------

  async #connect(recovery = {}) {
    const generation = ++this.#generation;
    this.#attempt++;
    this.#connectingSince = Date.now();
    this.#set({state: 'connecting', attempt: this.#attempt, retryAt: null, ...recovery});
    let record;
    try {
      record = await this.#store.get(this.#agentId);
    } catch {
      if (generation === this.#generation) this.stop('storage');
      return;
    }
    if (generation !== this.#generation) return;
    const problem = recordProblem(record);
    if (problem) {
      if (problem === 'keyLost') await this.#store.delete(this.#agentId).catch(() => {});
      if (generation === this.#generation) this.stop(problem);
      return;
    }
    let client = null;
    try {
      ({client} = await openLink({
        url: this.#url, store: this.#store, WebSocket: this.#WebSocket, makeClient: this.#makeClient,
        timers: this.#timers,
        onClient: (made, socket) => {
          this.#client = made;
          this.broker?.reattachClient(made);
          for (const topic of ['board:summary', 'board:sessions', 'board:approvals']) this.broker?.subscribe(topic).catch(() => {});
          this.#socket = socket;
          made.onclose = (code, info) => this.#ended(generation, made, code, info?.authenticated ?? false, true);
        },
      }));
    } catch (err) {
      const code = err instanceof LinkUnreachable ? ErrorCode.SHUTDOWN : ErrorCode.INTERNAL_ERROR;
      this.#ended(generation, this.#client, code, false, false, err?.wsCode ?? code);
      return;
    }
    if (generation !== this.#generation) {
      client.close(ErrorCode.SHUTDOWN).catch(() => {});
      return;
    }
    this.#startTicks(client);
    try {
      const accepted = await client.connect(this.#agentId);
      if (generation !== this.#generation) return;
      this.#attempt = 0;
      this.#wake.reset();
      this.#set({state: 'connected', reason: null, code: null, agentOnline: true, recovering: false, recoveryUntil: null, agentName: accepted.agentName,
        attempt: 0, session: this.#status.session + 1, maxStreams: accepted.maxStreams});
    } catch {
      // The client reports protocol failures through onclose; anything else (the record vanished meanwhile).
      if (generation === this.#generation && client.phase !== 'closed') client.close(ErrorCode.INTERNAL_ERROR).catch(() => {});
    }
  }

  #startTicks(client) {
    this.#stopTicks();
    let lastTickAt = Date.now();
    this.#tickTimer = this.#timers.setInterval(() => {
      if (client !== this.#client) return;
      const now = Date.now();
      const elapsed = now - lastTickAt;
      lastTickAt = now;
      if (this.#status.state === 'connected' && !this.#isHidden()) {
        if (this.#status.recovering) return;
        // A queued heartbeat can run before the browser dispatches its foreground events.
        if (elapsed >= CLOCK_JUMP_WAKE_MS) {
          this.resume({hiddenMs: elapsed});
          return;
        }
      }
      client.tick().catch(() => {});
    }, 1000);
  }

  #stopTicks() {
    if (this.#tickTimer !== null) this.#timers.clearInterval(this.#tickTimer);
    this.#tickTimer = null;
  }

  async #ended(generation, client, code, authenticated, opened, diagnosticCode = code) {
    if (generation !== this.#generation) return;
    this.#generation++;
    this.#stopTicks();
    if (this.#client === client) { this.#client = null; this.broker?.reattachClient(null); }
    try { this.#socket?.close(); } catch { /* closed */ }
    this.#socket = null;
    const reason = classifyClose(code, {authenticated, opened});
    this.#diagnostics.record('closed', this.#status, {reason, code: diagnosticCode, authenticated, opened});
    if (reason === 'revoked') {
      await this.#store.delete(this.#agentId).catch(() => {});
      this.stop('revoked');
      this.#set({code});
      return;
    }
    const wakeDelay = this.#wake.retryDelay(reason);
    const delayMs = wakeDelay ?? backoffDelay(reason, this.#attempt, this.#random) * 1000;
    const recoveryUntil = recoveryDeadline(this.#status, reason);
    const recovering = wakeDelay !== null
      || (this.#status.state === 'connected' && this.#status.recovering && isTransientDisconnect(reason));
    const agentOnline = reason === 'offline' ? false : reason === 'rekey' ? true : null;
    const waitGeneration = this.#generation;
    this.#retryTimer = this.#timers.setTimeout(() => {
      this.#retryTimer = null;
      if (waitGeneration === this.#generation && this.#status.state === 'waiting') this.#connect();
    }, delayMs);
    this.#set({state: 'waiting', reason, code, agentOnline, recovering, recoveryUntil, retryAt: Date.now() + delayMs});
  }
}

export { TERMINAL, FAST_FAIL };
