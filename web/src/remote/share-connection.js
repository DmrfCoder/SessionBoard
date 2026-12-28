// Isolated guest connection to a single shared session through the E2EE relay.
// Implements the same status/subscribe/whenConnected/nudge/stop contract as RelayConnection
// so createRelayTransport({connection, document}) works transparently without storing any
// persistent device key.

import { BrokerSubscriber } from './broker.js';
import { ErrorCode } from '../relay/constants.js';
import { RelayClient } from '../relay/client.js';
import { cryptoAvailable } from '../relay/crypto.js';
import { parseShareLink, SharePasscodeRequired } from '../relay/share_auth.js';
import { backoffDelay, classifyClose, FAST_FAIL } from './connection.js';
import { LinkUnreachable, openLink } from './link.js';
import {
  CLOCK_JUMP_WAKE_MS, ConnectionDiagnostics, isTransientDisconnect, RECOVERY_GRACE_MS, recoveryDeadline, WakeRecovery,
} from './recovery.js';

const SHARE_TERMINAL = new Set([
  'revoked', 'shareInvalid', 'shareExpired', 'passcodeRequired', 'passcodeInvalid',
  'passcodeLocked', 'crypto', 'stopped',
]);

const defaultTimers = {
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: (id) => globalThis.clearTimeout(id),
  setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
  clearInterval: (id) => globalThis.clearInterval(id),
};

function classifyShareClose(code, { authenticated = false, opened = true } = {}) {
  switch (code) {
    case ErrorCode.SHARE_INVALID: return 'shareInvalid';
    case ErrorCode.SHARE_EXPIRED: return 'shareExpired';
    case ErrorCode.REVOKED: return 'revoked';
    case ErrorCode.SHARE_PASSCODE_REQUIRED: return 'passcodeRequired';
    case ErrorCode.PIN_INVALID: return 'passcodeInvalid';
    case ErrorCode.PIN_LOCKED: return 'passcodeLocked';
    default: return classifyClose(code, { authenticated, opened });
  }
}

export class ShareRelayConnection {
  #url; #link; #passcode; #nickname; #WebSocket; #timers; #random; #makeClient; #available; #isHidden;
  #status; #listeners = new Set(); #generation = 0; #client = null; #socket = null;
  #retryTimer = null; #tickTimer = null; #attempt = 0; #canChatHint = false;

  #wake = new WakeRecovery(); #connectingSince = 0;
  #diagnostics = new ConnectionDiagnostics();

  constructor({
    url, link, passcode = '', nickname = '',
    WebSocket = globalThis.WebSocket, timers = defaultTimers, random = Math.random,
    makeClient = (options) => new RelayClient(options), cryptoAvailable: available = cryptoAvailable,
    isHidden = () => globalThis.document?.visibilityState === 'hidden',
  }) {
    this.#url = url;
    this.#link = link;
    try { this.broker = new BrokerSubscriber({agentId: (typeof link === 'string' ? parseShareLink(link) : link).agentId}); } catch { this.broker = null; }
    this.#passcode = passcode || '';
    this.#nickname = nickname || '';
    this.#WebSocket = WebSocket;
    this.#timers = timers;
    this.#random = random;
    this.#makeClient = makeClient;
    this.#available = available;
    this.#isHidden = isHidden;
    this.#status = Object.freeze({
      state: 'idle', reason: null, code: null, agentOnline: null, agentName: null,
      attempt: 0, retryAt: null, session: 0, terminal: false, recovering: false, recoveryUntil: null,
      maxStreams: 0, canChat: false, protocolVersion: 1,
    });
  }

  get status() { return this.#status; }
  get diagnostics() { return this.#diagnostics.records; }
  get client() { return this.#status.state === 'connected' ? this.#client : null; }
  get canChatHint() { return this.#canChatHint; }

  subscribe(listener) {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  #set(changes) {
    const next = { ...this.#status, ...changes };
    next.terminal = next.state === 'stopped';
    next.protocolVersion = next.state === 'connected' ? this.#client?.version ?? 1 : 1;
    this.#status = Object.freeze(next);
    if (changes.state === 'connected') {
      this.#diagnostics.record('connected', next, {authenticated: true, opened: true});
    }
    for (const listener of [...this.#listeners]) {
      try { listener(this.#status); } catch { /* ignore listener errors */ }
    }
  }

  start() {
    if (!this.#available()) {
      this.stop('crypto');
      return;
    }
    this.#connect();
  }

  reconnectWith({passcode = this.#passcode, nickname = this.#nickname} = {}) {
    this.#passcode = passcode || '';
    this.#nickname = nickname || '';
    this.#wake.reset();
    this.#restart(null);
  }

  stop(reason = 'stopped', extra = {}) {
    this.#wake.reset();
    this.broker?.close();
    this.#discardLink('localStop');
    this.#set({state: 'stopped', reason, retryAt: null, recovering: false, recoveryUntil: null, ...extra});
  }

  nudge() {
    const {state, recoveryUntil} = this.#status;
    if (state === 'waiting') {
      this.#timers.clearTimeout(this.#retryTimer);
      this.#retryTimer = null;
      this.#connect();
    } else if (state === 'connecting' && recoveryUntil && recoveryUntil <= Date.now()) {
      this.#wake.startRetries();
      this.#restart(Date.now() + RECOVERY_GRACE_MS);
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

  whenConnected({ signal = null, timeoutMs = 15000, wait = false } = {}) {
    const ready = () => this.#status.state === 'connected' && !this.#status.recovering && this.#client;
    if (ready()) return Promise.resolve(this.#client);
    const refusal = () => {
      if (this.#status.terminal) return new Error(`share connection stopped: ${this.#status.reason}`);
      if (!wait && FAST_FAIL.has(this.#status.reason)
          && !(this.#status.recovering && isTransientDisconnect(this.#status.reason))) return new Error(`share connection unavailable: ${this.#status.reason}`);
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
        const err = refusal();
        if (err) done(reject, err);
      });
      if (!wait) timer = this.#timers.setTimeout(() => done(reject, new Error('share connection timed out')), timeoutMs);
      if (signal) {
        if (signal.aborted) return onAbort();
        signal.addEventListener('abort', onAbort, { once: true });
      }
    });
  }

  async #connect(recovery = {}) {
    const generation = ++this.#generation;
    this.#attempt++;
    this.#connectingSince = Date.now();
    this.#set({ state: 'connecting', attempt: this.#attempt, retryAt: null, ...recovery });
    let client = null;
    try {
      ({ client } = await openLink({
        url: this.#url,
        store: null,
        WebSocket: this.#WebSocket,
        makeClient: this.#makeClient,
        onClient: (made, socket) => {
          this.#client = made;
          this.broker?.reattachClient(made);
          for (const topic of ['share:session', 'share:messages', 'share:meta']) this.broker?.subscribe(topic).catch(() => {});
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
      const accepted = await client.connectShare(this.#link, {
        passcode: this.#passcode,
        nickname: this.#nickname,
      });
      if (generation !== this.#generation) return;
      this.#attempt = 0;
      this.#wake.reset();
      this.#canChatHint = Boolean(accepted.canChat);
      this.#set({
        state: 'connected', reason: null, code: null, agentOnline: true, recovering: false, recoveryUntil: null,
        agentName: accepted.agentName, attempt: 0,
        session: this.#status.session + 1, maxStreams: accepted.maxStreams,
        canChat: Boolean(accepted.canChat),
      });
    } catch (err) {
      if (generation === this.#generation && err instanceof SharePasscodeRequired) {
        this.#canChatHint = Boolean(err.canChat);
      }
      if (generation === this.#generation && client.phase !== 'closed') {
        const code = err?.code ?? ErrorCode.INTERNAL_ERROR;
        client.close(code).catch(() => {});
      }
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

  #ended(generation, client, code, authenticated, opened, diagnosticCode = code) {
    if (generation !== this.#generation) return;
    this.#generation++;
    this.#stopTicks();
    if (this.#client === client) { this.#client = null; this.broker?.reattachClient(null); }
    try { this.#socket?.close(); } catch { /* closed */ }
    this.#socket = null;
    const reason = classifyShareClose(code, { authenticated, opened });
    this.#diagnostics.record('closed', this.#status, {reason, code: diagnosticCode, authenticated, opened});
    if (SHARE_TERMINAL.has(reason)) {
      this.stop(reason, { code, canChat: this.#canChatHint });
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
    this.#set({ state: 'waiting', reason, code, agentOnline, recovering, recoveryUntil, retryAt: Date.now() + delayMs });
  }
}
