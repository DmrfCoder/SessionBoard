// Isolated guest connection to a single shared session through the E2EE relay.
// Implements the same status/subscribe/whenConnected/nudge/stop contract as RelayConnection
// so createRelayTransport({connection, document}) works transparently without storing any
// persistent device key.

import { ErrorCode } from '../relay/constants.js';
import { RelayClient } from '../relay/client.js';
import { cryptoAvailable } from '../relay/crypto.js';
import { SharePasscodeRequired } from '../relay/share_auth.js';
import { backoffDelay, classifyClose, FAST_FAIL } from './connection.js';
import { LinkUnreachable, openLink } from './link.js';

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
  #url; #link; #passcode; #nickname; #WebSocket; #timers; #random; #makeClient; #available;
  #status; #listeners = new Set(); #generation = 0; #client = null; #socket = null;
  #retryTimer = null; #tickTimer = null; #attempt = 0; #canChatHint = false;

  constructor({
    url, link, passcode = '', nickname = '',
    WebSocket = globalThis.WebSocket, timers = defaultTimers, random = Math.random,
    makeClient = (options) => new RelayClient(options), cryptoAvailable: available = cryptoAvailable,
  }) {
    this.#url = url;
    this.#link = link;
    this.#passcode = passcode || '';
    this.#nickname = nickname || '';
    this.#WebSocket = WebSocket;
    this.#timers = timers;
    this.#random = random;
    this.#makeClient = makeClient;
    this.#available = available;
    this.#status = Object.freeze({
      state: 'idle', reason: null, code: null, agentOnline: null, agentName: null,
      attempt: 0, retryAt: null, session: 0, terminal: false, maxStreams: 0, canChat: false,
    });
  }

  get status() { return this.#status; }
  get client() { return this.#status.state === 'connected' ? this.#client : null; }
  get canChatHint() { return this.#canChatHint; }

  subscribe(listener) {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  #set(changes) {
    const next = { ...this.#status, ...changes };
    next.terminal = next.state === 'stopped';
    this.#status = Object.freeze(next);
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

  reconnectWith({ passcode = this.#passcode, nickname = this.#nickname } = {}) {
    this.#passcode = passcode || '';
    this.#nickname = nickname || '';
    this.#attempt = 0;
    this.#timers.clearTimeout(this.#retryTimer);
    this.#retryTimer = null;
    this.#stopTicks();
    const prev = this.#client;
    this.#client = null;
    if (prev) prev.close(ErrorCode.SHUTDOWN).catch(() => {});
    this.#connect();
  }

  stop(reason = 'stopped', extra = {}) {
    this.#generation++;
    this.#timers.clearTimeout(this.#retryTimer);
    this.#retryTimer = null;
    this.#stopTicks();
    const client = this.#client;
    this.#client = null;
    if (client) client.close(ErrorCode.SHUTDOWN).catch(() => {});
    this.#set({ state: 'stopped', reason, agentOnline: this.#status.agentOnline, retryAt: null, ...extra });
  }

  nudge() {
    if (this.#status.state !== 'waiting') return;
    this.#timers.clearTimeout(this.#retryTimer);
    this.#retryTimer = null;
    this.#connect();
  }

  whenConnected({ signal = null, timeoutMs = 15000, wait = false } = {}) {
    const ready = () => this.#status.state === 'connected' && this.#client;
    if (ready()) return Promise.resolve(this.#client);
    const refusal = () => {
      if (this.#status.terminal) return new Error(`share connection stopped: ${this.#status.reason}`);
      if (!wait && FAST_FAIL.has(this.#status.reason)) return new Error(`share connection unavailable: ${this.#status.reason}`);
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

  async #connect() {
    const generation = ++this.#generation;
    this.#attempt++;
    this.#set({ state: 'connecting', attempt: this.#attempt, retryAt: null });
    let client = null;
    try {
      ({ client } = await openLink({
        url: this.#url,
        store: null,
        WebSocket: this.#WebSocket,
        makeClient: this.#makeClient,
        onClient: (made, socket) => {
          this.#client = made;
          this.#socket = socket;
          made.onclose = (code, info) => this.#ended(generation, made, code, info?.authenticated ?? false, true);
        },
      }));
    } catch (err) {
      this.#ended(generation, this.#client, err instanceof LinkUnreachable ? ErrorCode.SHUTDOWN : ErrorCode.INTERNAL_ERROR, false, false);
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
      this.#canChatHint = Boolean(accepted.canChat);
      this.#set({
        state: 'connected', reason: null, code: null, agentOnline: true,
        agentName: accepted.agentName, attempt: 0,
        session: this.#status.session + 1, maxStreams: accepted.maxStreams,
        canChat: Boolean(accepted.canChat),
      });
    } catch (err) {
      if (err instanceof SharePasscodeRequired) {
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
    this.#tickTimer = this.#timers.setInterval(() => { client.tick().catch(() => {}); }, 1000);
  }

  #stopTicks() {
    if (this.#tickTimer !== null) this.#timers.clearInterval(this.#tickTimer);
    this.#tickTimer = null;
  }

  #ended(generation, client, code, authenticated, opened) {
    if (generation !== this.#generation) return;
    this.#generation++;
    this.#stopTicks();
    if (this.#client === client) this.#client = null;
    try { this.#socket?.close(); } catch { /* closed */ }
    this.#socket = null;
    const reason = classifyShareClose(code, { authenticated, opened });
    if (SHARE_TERMINAL.has(reason)) {
      this.stop(reason, { code, canChat: this.#canChatHint });
      return;
    }
    const delay = backoffDelay(reason, this.#attempt, this.#random);
    const agentOnline = reason === 'offline' ? false : reason === 'rekey' ? true : null;
    const waitGeneration = this.#generation;
    this.#set({ state: 'waiting', reason, code, agentOnline, retryAt: Date.now() + delay * 1000 });
    this.#retryTimer = this.#timers.setTimeout(() => {
      this.#retryTimer = null;
      if (waitGeneration === this.#generation && this.#status.state === 'waiting') this.#connect();
    }, delay * 1000);
  }
}
