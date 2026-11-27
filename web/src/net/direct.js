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
  return {
    name: 'direct',
    images,
    request: (path, init) => fetch(at(path), init),
    upload: (path, body, type) => fetch(at(path), {method: 'POST', headers: {'Content-Type': type}, body}),
    canStream: () => typeof eventSource() === 'function',
    events: path => new (eventSource())(at(path)),
    image: path => (images && typeof path === 'string' && /^\/api\//.test(path) ? images.get(path) : at(path)),
    dispose: () => images?.dispose(),
  };
}
