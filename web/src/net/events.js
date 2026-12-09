// EventSource over the relay: GET <path> with `accept: text/event-stream` on the encrypted session, parsed
// here (sse.js). The semantics follow the browser's EventSource, which is what the page relies on
// (transport.js):
// - readyState CONNECTING (0) until the response head arrives, then OPEN (1) and an `open` event;
// - when the stream ends (the board ends it every 300 s), breaks, or the session is rebuilt (rekey,
//   network change, reconnect), an `error` event fires, readyState goes back to CONNECTING and the stream
//   reopens by itself after the retry delay -- on the next session if the old one is gone -- sending the
//   last event id;
// - a response that is not 200 text/event-stream, or a connection that stopped for good (device revoked,
//   key lost, unpaired), fails the stream: readyState CLOSED and one `error`; the page then decides whether
//   to call events() again;
// - close() stops everything silently (and cancels the stream).
// Message events carry `data`, `lastEventId` and `type` (named events go to addEventListener only).

import { EVENT_STREAM_TYPE } from '../relay/constants.js';
import { EventStreamParser } from './sse.js';
import { openStream } from './streams.js';
import { CLOSED, CONNECTING, OPEN } from './transport.js';

const DEFAULT_RETRY_MS = 3000;

function makeEvent(type, fields = {}) {
  if (type !== 'open' && type !== 'error' && typeof MessageEvent === 'function') return new MessageEvent(type, fields);
  if ((type === 'open' || type === 'error') && typeof Event === 'function') return new Event(type);
  return {type, ...fields};
}

export function dispatchRelayEvent(source, listeners, {type, ...fields}) {
  const event = makeEvent(type, fields);
  const handler = type === 'open' || type === 'message' || type === 'error' ? source['on' + type] : null;
  try { if (typeof handler === 'function') handler.call(source, event); } catch (err) { queueMicrotask(() => { throw err; }); }
  for (const listener of [...(listeners.get(type) ?? [])]) {
    try {
      if (typeof listener === 'function') listener.call(source, event); else listener.handleEvent?.(event);
    } catch (err) { queueMicrotask(() => { throw err; }); }
  }
}

export class RelayEventSource {
  static CONNECTING = CONNECTING;
  static OPEN = OPEN;
  static CLOSED = CLOSED;

  #connection; #listeners = new Map(); #controller = null; #retry = DEFAULT_RETRY_MS; #lastEventId = '';
  #timers; #wake = null; #onEvent;

  constructor(url, {connection, timers = globalThis, onEvent = null, lastEventId = ''}) {
    this.url = url;
    this.withCredentials = false;
    this.readyState = CONNECTING;
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    this.#connection = connection;
    this.#timers = timers;
    this.#onEvent = onEvent;
    this.#lastEventId = lastEventId;
    this.#run();
  }

  get CONNECTING() { return CONNECTING; }
  get OPEN() { return OPEN; }
  get CLOSED() { return CLOSED; }

  addEventListener(type, listener) {
    if (!listener) return;
    if (!this.#listeners.has(type)) this.#listeners.set(type, new Set());
    this.#listeners.get(type).add(listener);
  }

  removeEventListener(type, listener) {
    this.#listeners.get(type)?.delete(listener);
  }

  close() {
    if (this.readyState === CLOSED) return;
    this.readyState = CLOSED;
    this.#controller?.abort();
    this.#wake?.();
  }

  #emit(type, fields) {
    const event = {type, ...fields};
    this.#onEvent?.({...event, readyState: this.readyState});
    dispatchRelayEvent(this, this.#listeners, event);
  }

  // Fail for good: CLOSED, then one error event.
  #fail() {
    if (this.readyState === CLOSED) return;
    this.readyState = CLOSED;
    this.#emit('error');
  }

  #sleep(ms) {
    return new Promise((resolve) => {
      const timer = this.#timers.setTimeout(() => { this.#wake = null; resolve(); }, ms);
      this.#wake = () => { this.#timers.clearTimeout(timer); this.#wake = null; resolve(); };
    });
  }

  async #run() {
    while (this.readyState !== CLOSED) {
      const controller = new AbortController();
      this.#controller = controller;
      const headers = [['accept', EVENT_STREAM_TYPE]];
      if (this.#lastEventId) headers.push(['last-event-id', this.#lastEventId]);
      let opened;
      try {
        opened = await openStream(this.#connection, {path: this.url, headers, signal: controller.signal, wait: true});
      } catch {
        if (this.readyState === CLOSED) return;
        if (this.#connection.status.terminal) return this.#fail();
        await this.#reconnecting();
        continue;
      }
      const {response, release} = opened;
      const type = (response.headers.get('content-type') ?? '').split(';')[0].trim().toLowerCase();
      if (this.readyState === CLOSED) {
        response.cancel();
        release();
        return;
      }
      if (response.status !== 200 || type !== EVENT_STREAM_TYPE) {
        response.cancel();
        release();
        return this.#fail();
      }
      this.readyState = OPEN;
      this.#emit('open');
      const decoder = new TextDecoder();
      const parser = new EventStreamParser({
        lastEventId: this.#lastEventId,
        onRetry: (ms) => { this.#retry = ms; },
        onEvent: ({type: name, data, lastEventId}) => {
          this.#lastEventId = lastEventId;
          if (this.readyState === OPEN) this.#emit(name, {data, lastEventId, origin: ''});
        },
      });
      try {
        for await (const chunk of response.body) {
          if (this.readyState === CLOSED) break;
          parser.push(decoder.decode(chunk, {stream: true}));
        }
      } catch {
        // The session ended under the stream; reopen below.
      } finally {
        release();
      }
      parser.end();
      if (this.readyState === CLOSED) {
        response.cancel();
        return;
      }
      this.#lastEventId = parser.lastEventId;
      await this.#reconnecting();
    }
  }

  // The stream broke or ended: CONNECTING, one error event, then wait the retry delay.
  async #reconnecting() {
    if (this.readyState === CLOSED) return;
    this.readyState = CONNECTING;
    this.#emit('error');
    if (this.readyState === CLOSED) return;
    await this.#sleep(this.#retry);
  }
}
