// One client link: a WebSocket to wss://<relay>/v1/client wired to a RelayClient (web/src/relay/client.js).
// Resolves once the socket is open (the client may send from then on); rejects with LinkUnreachable when it
// closes before opening or takes too long to open. Afterwards a closing socket is reported to the client
// (relay close codes are 4000 + protocol code, specification 12), and text frames end the link as a protocol error.

import { ErrorCode } from '../relay/constants.js';
import { RelayClient } from '../relay/client.js';
import { normalizeSlug } from '../relay/envelope.js';

export class LinkUnreachable extends Error {
  constructor(code = null) {
    super('the relay could not be reached');
    this.name = 'LinkUnreachable';
    this.wsCode = code;
  }
}

export const closeCodeToError = (code) => (code >= 4000 && code <= 4999 ? code - 4000 : ErrorCode.SHUTDOWN);

// Derive optional base path prefix (e.g. '/tower' when served at https://jofun.net/tower/ or /tower/pair or /tower/share).
export function relayBasePath(pathname = '') {
  if (!pathname || pathname === '/' || pathname === '/pair' || pathname === '/share' || pathname === '/index.html') return '';
  let p = String(pathname);
  const taskMatch = p.match(/^(.*)\/tasks\/[^/]+\/?$/);
  if (taskMatch) p = taskMatch[1];
  else if (p.endsWith('/pair')) p = p.slice(0, -5);
  else if (p.endsWith('/share')) p = p.slice(0, -6);
  else if (p.endsWith('/index.html')) p = p.slice(0, -11);
  else if (p.endsWith('/')) p = p.slice(0, -1);
  return p === '/' ? '' : p;
}

export function findBoardBaseMeta(doc = globalThis.document) {
  const direct = doc?.querySelector?.('meta[name="board-base-path"]');
  if (direct) return direct;
  const kids = doc?.head?.children;
  if (Array.isArray(kids)) {
    return kids.find((el) => el?.tagName === 'META' && el?.getAttribute?.('name') === 'board-base-path') || null;
  }
  return null;
}

// Read explicit base path injected at build time (<meta name="board-base-path" content="/tower">),
// falling back to '' when absent.
export function readShellBase(doc = globalThis.document) {
  const meta = findBoardBaseMeta(doc);
  const configured = meta?.getAttribute?.('content') || meta?.content || '';
  if (configured) return configured.replace(/\/+$/, '');
  return '';
}

// Extract custom access slug from URL pathname (e.g. '/tower/xue' -> 'xue' when shellBase is '/tower').
export function extractUrlSlug(pathname = '', shellBase = '') {
  if (!pathname) return null;
  let rest = String(pathname);
  if (shellBase) {
    if (rest === shellBase || rest === `${shellBase}/`) return null;
    if (!rest.startsWith(`${shellBase}/`)) return null;
    rest = rest.slice(shellBase.length + 1);
  } else {
    rest = rest.replace(/^\/+/, '');
  }
  rest = rest.replace(/\/+$/, '');
  if (!rest) return null;
  const first = rest.split('/')[0];
  try {
    return normalizeSlug(first);
  } catch {
    return null;
  }
}

// The relay endpoint of the origin (+ optional base path) that served the shell.
export function relayEndpoint(location = globalThis.location, explicitBase = null) {
  const base = explicitBase !== null ? explicitBase : relayBasePath(location?.pathname || '');
  return `${location.protocol === 'http:' ? 'ws:' : 'wss:'}//${location.host}${base}/v1/client`;
}

export function openLink({
  url, store, WebSocket = globalThis.WebSocket, makeClient = (options) => new RelayClient(options),
  onClient = null, connectTimeoutMs = 15000, timers = globalThis,
}) {
  return new Promise((resolve, reject) => {
    let socket;
    try {
      socket = new WebSocket(url);
      socket.binaryType = 'arraybuffer';
    } catch {
      reject(new LinkUnreachable());
      return;
    }
    let opened = false;
    let closed = false;
    const link = {
      send: (bytes) => { try { socket.send(bytes); } catch { /* closing */ } },
      close: (code) => { try { socket.close(code); } catch { /* closed */ } },
    };
    const client = makeClient({link, store});
    onClient?.(client, socket);
    const connectTimer = timers.setTimeout(() => {
      closed = true;
      reject(new LinkUnreachable());
      try { socket.close(); } catch { /* already closed */ }
    }, connectTimeoutMs);
    socket.onopen = () => {
      if (closed) return;
      timers.clearTimeout(connectTimer);
      opened = true;
      resolve({client, socket});
    };
    socket.onmessage = (event) => {
      if (closed) return;
      if (typeof event.data === 'string') {
        client.close(ErrorCode.PROTOCOL_ERROR).catch(() => {});
        return;
      }
      client.receive(new Uint8Array(event.data));
    };
    socket.onerror = () => {};
    socket.onclose = (event) => {
      if (closed) return;
      closed = true;
      timers.clearTimeout(connectTimer);
      if (!opened) reject(new LinkUnreachable(event.code));
      else client.linkClosed(closeCodeToError(event.code));
    };
  });
}
