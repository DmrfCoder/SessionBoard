// Opening streams on the current relay session, within the number of concurrent streams the computer
// announced in ACCEPT (max_streams, specification 8.2). Shared by requests (relay.js) and event streams
// (events.js).

import { requestHeadersFor } from '../relay/constants.js';
import { abortError } from './response.js';

// FIFO within each priority (high > normal > low); waiting honours AbortSignal.
// Low-priority (bulk/media/background) streams are capped below the full stream limit when
// capacity allows so high/normal control and list refreshes always have immediate slots.
const PRIORITY_RANK = {high: 0, normal: 1, low: 2};

function normalizePriority(priority) {
  return priority === 'high' ? 'high' : priority === 'low' ? 'low' : 'normal';
}

export class StreamLimiter {
  #limit; #lowLimit; #active = 0; #activeLow = 0; #queue = [];

  constructor(limit, {lowLimit = null} = {}) {
    this.#limit = Math.max(1, limit);
    this.#lowLimit = lowLimit == null
      ? (this.#limit >= 4 ? Math.max(1, Math.min(4, Math.floor(this.#limit / 4))) : this.#limit)
      : Math.max(1, Math.min(this.#limit, lowLimit));
  }

  get active() { return this.#active; }
  get waiting() { return this.#queue.length; }

  #canStart(priority) {
    if (this.#active >= this.#limit) return false;
    if (priority === 'low' && this.#activeLow >= this.#lowLimit) return false;
    return true;
  }

  acquire(signal = null, priority = null) {
    if (signal?.aborted) return Promise.reject(abortError(signal));
    const level = normalizePriority(priority);
    if (this.#canStart(level)) {
      this.#active++;
      if (level === 'low') this.#activeLow++;
      return Promise.resolve(this.#releaser(level));
    }
    return new Promise((resolve, reject) => {
      const rank = PRIORITY_RANK[level];
      const entry = {resolve, signal, level, rank, onAbort: null};
      if (signal) {
        entry.onAbort = () => {
          const at = this.#queue.indexOf(entry);
          if (at >= 0) this.#queue.splice(at, 1);
          reject(abortError(signal));
        };
        signal.addEventListener('abort', entry.onAbort, {once: true});
      }
      const insertAt = this.#queue.findIndex(waiter => waiter.rank > rank);
      if (insertAt < 0) this.#queue.push(entry);
      else this.#queue.splice(insertAt, 0, entry);
    });
  }

  #releaser(level) {
    let released = false;
    return () => {
      if (released) return;
      released = true;
      this.#active--;
      if (level === 'low') this.#activeLow--;
      const nextIndex = this.#queue.findIndex(waiter => this.#canStart(waiter.level));
      if (nextIndex >= 0) {
        const [next] = this.#queue.splice(nextIndex, 1);
        next.signal?.removeEventListener('abort', next.onAbort);
        this.#active++;
        if (next.level === 'low') this.#activeLow++;
        next.resolve(this.#releaser(next.level));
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
