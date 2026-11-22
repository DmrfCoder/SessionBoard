// Pairing page, logic layer (no DOM): the QR fragment, the default device name, the pairing state machine
// and the choice of message for each outcome. pairing-view.js renders it.
//
// States of PairingFlow (flow.state, with details in flow.view):
//   'ready'       waiting for the user to confirm or edit the device name
//   'connecting'  link opening, PAIR_HELLO / PAIR_REPLY / PAIR_AUTH under way
//   'confirm'     the computer verified this browser and waits for its user: show the 6-digit code and the
//                 time left (view.display, view.deadline)
//   'success'     paired and stored (view.record, view.persisted)
//   'failed'      view.outcome = {key, title, body, retry}; retry says whether the same QR code may still work

import { ERROR_NAMES, ErrorCode, LINK_VERSION } from '../relay/constants.js';
import { encodeName } from '../relay/bytes.js';
import { RelayProtocolError } from '../relay/errors.js';
import { requestPersistentStorage } from '../relay/keystore.js';
import { parsePairingLink } from '../relay/pairing.js';
import { COPY } from './copy.js';
import { LinkUnreachable } from './link.js';

// The pairing fragment (specification 5.1): any order, duplicate or missing keys rejected, unknown keys
// ignored, canonical base64url of the exact sizes. Returns {ok: true, fragment, agentId} or
// {ok: false, problem: 'missing' | 'malformed' | 'version'}.
export function parsePairingFragment(hash) {
  const fragment = typeof hash === 'string' ? hash.replace(/^#/, '') : '';
  if (!fragment) return {ok: false, problem: 'missing'};
  let link;
  try {
    link = parsePairingLink(fragment);
  } catch {
    return {ok: false, problem: 'malformed'};
  }
  if (link.version !== LINK_VERSION) return {ok: false, problem: 'version'};
  return {ok: true, fragment, agentId: link.agentId};
}

const DEVICES = [
  [/iPad/, 'iPad'], [/iPhone/, 'iPhone'], [/HarmonyOS/i, '华为设备'], [/Android/, 'Android 手机'],
  [/Macintosh|Mac OS X/, 'Mac'], [/Windows/, 'Windows 电脑'], [/CrOS/, 'Chromebook'], [/Linux/, 'Linux 电脑'],
];
const BROWSERS = [
  [/MicroMessenger/i, '微信'], [/Lark|Feishu/i, '飞书'], [/DingTalk/i, '钉钉'], [/QQ\//, 'QQ'], [/MQQBrowser/, 'QQ 浏览器'],
  [/UCBrowser/, 'UC 浏览器'], [/EdgiOS|EdgA|Edg\//, 'Edge'], [/FxiOS|Firefox\//, 'Firefox'], [/CriOS|Chrome\//, 'Chrome'],
  [/Safari\//, 'Safari'],
];

// "机型 · 浏览器" (specification 5.1), from the user agent. iPadOS reports itself as a Mac; touch tells them apart.
export function defaultDeviceName(userAgent = '', {touch = false} = {}) {
  let device = DEVICES.find(([re]) => re.test(userAgent))?.[1] ?? '浏览器';
  if (device === 'Mac' && touch) device = 'iPad';
  const browser = BROWSERS.find(([re]) => re.test(userAgent))?.[1];
  return browser ? `${device} · ${browser}` : device;
}

// The name to send, or null when it breaks the protocol's rules (1–96 bytes of UTF-8, no control characters).
export function cleanDeviceName(name) {
  const trimmed = typeof name === 'string' ? name.trim().replace(/\s+/g, ' ') : '';
  try {
    encodeName(trimmed);
    return trimmed;
  } catch {
    return null;
  }
}

export function formatRemaining(seconds) {
  const s = Math.max(0, Math.ceil(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

// Same QR code worth trying again: the offer is still valid after these (5.8: a rejection or a timeout does
// not use it up; connection problems never reached it).
const RETRYABLE = new Set(['pairing_rejected', 'pairing_unconfirmed', 'agent_offline', 'unreachable', 'busy', 'timeout',
  'tampered', 'cancelled', 'failed']);

export function outcomeKey(error) {
  if (error instanceof LinkUnreachable) return 'unreachable';
  if (error?.storageFailure) return 'storage';
  if (!(error instanceof RelayProtocolError)) return 'failed';
  switch (error.code) {
    case ErrorCode.PAIRING_REJECTED: case ErrorCode.PAIRING_UNCONFIRMED: case ErrorCode.PAIRING_INVALID:
    case ErrorCode.PAIRING_SUPERSEDED: case ErrorCode.DEVICE_LIMIT: case ErrorCode.AGENT_OFFLINE: case ErrorCode.UNSUPPORTED_VERSION:
      return ERROR_NAMES[error.code];
    case ErrorCode.RATE_LIMITED: case ErrorCode.TOO_MANY_CLIENTS: return 'busy';
    case ErrorCode.QUOTA_EXCEEDED: return 'quota';
    case ErrorCode.TIMEOUT: return 'timeout';
    case ErrorCode.CANCELLED: return 'cancelled';
    case ErrorCode.PAIRING_FAILED: case ErrorCode.DECRYPT_FAILED: case ErrorCode.HANDSHAKE_FAILED: case ErrorCode.BAD_KEY:
    case ErrorCode.REPLAY_OR_REORDER: return 'tampered';
    default: return 'failed';
  }
}

export function pairingOutcome(error) {
  const key = outcomeKey(error);
  const [title, body] = COPY.outcome[key] ?? COPY.outcome.failed;
  return {key, title, body, retry: RETRYABLE.has(key)};
}

// A key store whose write failures are marked, so they read as "could not save" rather than "failed".
function markingStore(store) {
  return {
    get: (id) => store.get(id),
    list: () => store.list(),
    delete: (id) => store.delete(id),
    async put(record) {
      try {
        return await store.put(record);
      } catch (err) {
        const marked = err instanceof Error ? err : new Error(String(err));
        marked.storageFailure = true;
        throw marked;
      }
    },
  };
}

// The pairing state machine. `openLink({store})` opens a client link (link.js) and resolves {client};
// `now()` is in milliseconds; `timers` drives the envelope keep-alive while waiting for confirmation.
export class PairingFlow {
  #fragment; #openLink; #store; #now; #timers; #persist; #listeners = new Set(); #client = null; #tick = null;
  #run = 0;

  constructor({fragment, openLink, store, now = () => Date.now(), timers = globalThis, persist = requestPersistentStorage, name = ''}) {
    this.#fragment = fragment;
    this.#openLink = openLink;
    this.#store = markingStore(store);
    this.#now = now;
    this.#timers = timers;
    this.#persist = persist;
    this.state = 'ready';
    this.view = {name};
  }

  subscribe(listener) {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  #set(state, view) {
    this.state = state;
    this.view = view;
    for (const listener of [...this.#listeners]) listener(state, view);
  }

  // Start (or, after a retryable failure, restart) pairing under `name`. Resolves when the flow settles.
  async start(name) {
    const clean = cleanDeviceName(name);
    if (clean === null) throw new TypeError('invalid device name');
    if (this.state !== 'ready' && this.state !== 'failed') throw new TypeError('pairing already under way');
    const run = ++this.#run;
    this.#set('connecting', {name: clean});
    try {
      const {client} = await this.#openLink({store: this.#store});
      if (run !== this.#run) {
        client.close(ErrorCode.CANCELLED).catch(() => {});
        return;
      }
      this.#client = client;
      this.#startTicks(client);
      const record = await client.pair(this.#fragment, clean, {
        onConfirmationRequired: ({code, display, timeoutSeconds}) => {
          if (run !== this.#run) return;
          this.#set('confirm', {name: clean, code, display, timeoutSeconds, deadline: this.#now() + timeoutSeconds * 1000});
        },
      });
      if (run !== this.#run) return;
      this.#stopTicks();
      client.close(ErrorCode.SHUTDOWN).catch(() => {});
      this.#client = null;
      const persisted = await this.#persist();
      if (run !== this.#run) return;
      this.#set('success', {name: clean, record, persisted});
    } catch (err) {
      if (run !== this.#run) return;
      this.#stopTicks();
      this.#client?.close(ErrorCode.SHUTDOWN).catch(() => {});
      this.#client = null;
      this.#set('failed', {name: clean, outcome: pairingOutcome(err)});
    }
  }

  // The user gave up while connecting or waiting: tell the computer (ALERT is not needed; closing the link
  // ends the attempt, specification 5.8) and show the cancelled outcome.
  cancel() {
    if (this.state !== 'connecting' && this.state !== 'confirm') return;
    this.#run++;
    this.#stopTicks();
    this.#client?.close(ErrorCode.CANCELLED).catch(() => {});
    this.#client = null;
    this.#set('failed', {name: this.view.name, outcome: pairingOutcome(new RelayProtocolError(ErrorCode.CANCELLED))});
  }

  remaining() {
    return this.state === 'confirm' ? Math.max(0, (this.view.deadline - this.#now()) / 1000) : null;
  }

  #startTicks(client) {
    this.#stopTicks();
    this.#tick = this.#timers.setInterval(() => { client.tick().catch(() => {}); }, 1000);
  }

  #stopTicks() {
    if (this.#tick !== null) this.#timers.clearInterval(this.#tick);
    this.#tick = null;
  }
}
