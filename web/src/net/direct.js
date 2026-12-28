import {createVideoCache} from './transport.js';

// The direct transport: the page talks to the board it was served by, exactly as it always has.
// Requests and uploads are plain fetch() calls, the event stream is the browser's EventSource, image
// addresses are board URLs. Board paths get the base path the page is served under (the remote gateway
// serves it below a prefix and says so in <meta name="board-base-path">).

// Board-owned paths are prefixed with the base path; anything else is left as it is. The same rule as
// the legacy boardPath() (web/src/legacy/board-path.js); tests/test_net.mjs keeps the two in step.
export function boardPath(base, path) {
  return typeof path === 'string' && (/^\/(?:api\/|assets\/|tasks\/|\?|$)/).test(path) ? base + path : path;
}

// The base path the page declares; '' when the board serves the page itself.
export function pageBase(document = globalThis.document) {
  return document?.querySelector('meta[name="board-base-path"]')?.content || '';
}

// `fetch` is captured when the transport is made, as the page captured window.fetch when it loaded;
// `EventSource` is looked up on every call, as the page looked it up when it connected.
export function createDirectTransport({
  base = '',
  fetch = globalThis.fetch.bind(globalThis),
  eventSource = () => globalThis.EventSource,
  images = null,
} = {}) {
  const at = path => boardPath(base, path);
  const videos = createVideoCache();
  const upload = (path, body, type, opts) => {
    if (!opts?.onProgress || typeof globalThis.XMLHttpRequest !== 'function') {
      return fetch(at(path), {method: 'POST', headers: {'Content-Type': type}, body});
    }
    return new Promise((resolve, reject) => {
      const xhr = new globalThis.XMLHttpRequest();
      const signal = opts?.signal;
      const abort = () => xhr.abort();
      const cleanup = () => signal?.removeEventListener('abort', abort);
      if (signal?.aborted) { reject(signal.reason || new DOMException('Aborted', 'AbortError')); return; }
      xhr.open('POST', at(path));
      xhr.setRequestHeader('Content-Type', type);
      xhr.upload.onprogress = event => {
        try { opts.onProgress({loaded: event.loaded, total: event.lengthComputable ? event.total : body.size || 0}); } catch {}
      };
      xhr.onload = () => {
        cleanup();
        const headers = new Headers();
        for (const line of xhr.getAllResponseHeaders().trim().split(/[\r\n]+/)) {
          const at = line.indexOf(':');
          if (at > 0) headers.append(line.slice(0, at), line.slice(at + 1).trim());
        }
        const text = xhr.responseText;
        resolve({ok: xhr.status >= 200 && xhr.status < 300, status: xhr.status, headers,
          text: async () => text, json: async () => JSON.parse(text)});
      };
      xhr.onerror = () => { cleanup(); reject(new TypeError('Upload failed')); };
      xhr.onabort = () => { cleanup(); reject(signal?.reason || new DOMException('Aborted', 'AbortError')); };
      signal?.addEventListener('abort', abort, {once: true});
      xhr.send(body);
    });
  };
  return {
    name: 'direct',
    images,
    videos,
    loadVideo: (path, opts) => {
      if (opts?.signal?.aborted) return Promise.reject(opts.signal.reason || new DOMException('Aborted', 'AbortError'));
      return Promise.resolve(videos.peek(path) || at(path));
    },
    request: (path, init) => fetch(at(path), init),
    upload,
    canStream: () => typeof eventSource() === 'function',
    events: path => new (eventSource())(at(path)),
    image: path => (images && typeof path === 'string' && /^\/api\//.test(path) ? images.get(path) : at(path)),
    dispose: () => { images?.dispose(); videos.dispose(); },
  };
}
