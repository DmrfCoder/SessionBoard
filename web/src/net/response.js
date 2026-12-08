// fetch()-compatible pieces for the relay transport: the Response the page gets back, its Headers, and the
// errors fetch() would raise. The page itself only reads `ok`, `status`, `text()` and `json()` (see the
// list in web/README.md, "中继传输"); the rest of the commonly used surface is here too so code written
// against fetch keeps working, and tests/test_net_relay.mjs pins every member.

// Read-only, case-insensitive view of response headers (the relay only ever carries its whitelist).
export class RelayHeaders {
  #map = new Map();

  constructor(entries = []) {
    for (const [name, value] of entries) this.#map.set(String(name).toLowerCase(), String(value));
  }

  get(name) { return this.#map.get(String(name).toLowerCase()) ?? null; }
  has(name) { return this.#map.has(String(name).toLowerCase()); }
  forEach(callback, thisArg) { for (const [name, value] of this) callback.call(thisArg, value, name, this); }
  keys() { return [...this].map(([name]) => name)[Symbol.iterator](); }
  values() { return [...this].map(([, value]) => value)[Symbol.iterator](); }
  entries() { return this[Symbol.iterator](); }
  [Symbol.iterator]() { return [...this.#map.entries()].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))[Symbol.iterator](); }
}

// fetch() rejects with a TypeError on network failure and with the signal's reason (an AbortError
// DOMException by default) when aborted.
export function networkError(cause) {
  const error = new TypeError('Failed to fetch');
  if (cause !== undefined) error.cause = cause;
  return error;
}

export function abortError(signal) {
  if (signal?.reason !== undefined) return signal.reason;
  return new DOMException('The operation was aborted.', 'AbortError');
}

const STATUS_TEXT = {200: 'OK', 201: 'Created', 202: 'Accepted', 204: 'No Content', 304: 'Not Modified', 400: 'Bad Request', 403: 'Forbidden',
  404: 'Not Found', 409: 'Conflict', 413: 'Payload Too Large', 415: 'Unsupported Media Type', 429: 'Too Many Requests',
  500: 'Internal Server Error', 502: 'Bad Gateway', 503: 'Service Unavailable', 504: 'Gateway Timeout'};

// The Response of a relayed request. `inner` is the core's RelayResponse (web/src/relay/client.js) for the
// head; `body` is a promise of the whole body, which relay.js drains in the background as soon as the head
// arrives (reading returns flow-control credit; a body nobody reads must not pin its stream).
export class RelayFetchResponse {
  #body; #used = false;

  constructor(inner, {url = '', body}) {
    this.#body = body;
    this.status = inner.status;
    this.ok = inner.status >= 200 && inner.status < 300;
    this.statusText = STATUS_TEXT[inner.status] ?? '';
    this.headers = new RelayHeaders(inner.headers);
    this.url = url;
    this.redirected = false;
    this.type = 'basic';
  }

  get bodyUsed() { return this.#used; }

  // The body as a ReadableStream where the platform has one (the page's code does not use it); the body
  // counts as used once the stream is first read.
  get body() {
    if (typeof ReadableStream !== 'function') return null;
    const take = () => this.#take();
    return new ReadableStream({
      async pull(controller) {
        try {
          const value = await take();
          if (value.length) controller.enqueue(value);
          controller.close();
        } catch (err) {
          controller.error(err);
        }
      },
    });
  }

  #take() {
    if (this.#used) return Promise.reject(new TypeError('Body has already been consumed.'));
    this.#used = true;
    return this.#body;
  }

  async arrayBuffer() { return (await this.#take()).buffer; }
  async text() { return new TextDecoder().decode(await this.#take()); }
  async json() { return JSON.parse(await this.text()); }
  async blob() {
    const bytes = await this.#take();
    return new Blob([bytes], {type: this.headers.get('content-type') ?? ''});
  }

  clone() { throw new TypeError('clone() is not supported by the relay transport'); }
}
