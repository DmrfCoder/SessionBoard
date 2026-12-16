// Opening streams on the current relay session, within the number of concurrent streams the computer
// announced in ACCEPT (max_streams, specification 8.2). Shared by requests (relay.js) and event streams
// (events.js).

import { requestHeadersFor } from '../relay/constants.js';
import { abortError } from './response.js';

// FIFO within each priority; waiting honours AbortSignal.
export class StreamLimiter {
  #limit; #active = 0; #queue = [];

  constructor(limit) { this.#limit = Math.max(1, limit); }

  get active() { return this.#active; }
  get waiting() { return this.#queue.length; }

  acquire(signal = null, priority = null) {
    if (signal?.aborted) return Promise.reject(abortError(signal));
    if (this.#active < this.#limit) {
      this.#active++;
      return Promise.resolve(this.#releaser());
    }
    return new Promise((resolve, reject) => {
      const high = priority === 'high';
      const entry = {resolve, signal, high, onAbort: null};
      if (signal) {
        entry.onAbort = () => {
          const at = this.#queue.indexOf(entry);
          if (at >= 0) this.#queue.splice(at, 1);
          reject(abortError(signal));
        };
        signal.addEventListener('abort', entry.onAbort, {once: true});
      }
      const firstNormal = high ? this.#queue.findIndex(waiter => !waiter.high) : -1;
      if (firstNormal < 0) this.#queue.push(entry);
      else this.#queue.splice(firstNormal, 0, entry);
    });
  }

  #releaser() {
    let released = false;
    return () => {
      if (released) return;
      released = true;
      const next = this.#queue.shift();
      if (next) {
        next.signal?.removeEventListener('abort', next.onAbort);
        next.resolve(this.#releaser());
      } else {
        this.#active--;
      }
    };
  }
}

const limiters = new WeakMap();

export function limiterFor(client, maxStreams) {
  if (!limiters.has(client)) limiters.set(client, new StreamLimiter(maxStreams || 32));
  return limiters.get(client);
}

// Open one stream; resolves with the core's response (at its head) and `release`, which frees the slot
// (call it once the body is done or abandoned).
export async function openStream(connection, {
  method = 'GET', path, headers = [], body = null, signal = null, wait = false, prepareHeaders = null, priority = null,
} = {}) {
  const client = await connection.whenConnected({signal, wait});
  const release = await limiterFor(client, connection.status.maxStreams).acquire(signal, priority);
  try {
    const allowed = requestHeadersFor(client.version ?? 1);
    const prepared = prepareHeaders ? prepareHeaders(client) : headers;
    const filtered = prepared.filter(([name]) => allowed.includes(name));
    return {response: await client.request({method, path, headers: filtered, body, signal}), release};
  } catch (err) {
    release();
    throw err;
  }
}
