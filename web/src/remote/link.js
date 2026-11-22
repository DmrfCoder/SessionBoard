// One client link: a WebSocket to wss://<relay>/v1/client wired to a RelayClient (web/src/relay/client.js).
// Resolves once the socket is open (the client may send from then on); rejects with LinkUnreachable when it
// closes before opening. Afterwards a closing socket is reported to the client (relay close codes are
// 4000 + protocol code, specification 12), and text frames end the link as a protocol error.

import { ErrorCode } from '../relay/constants.js';
import { RelayClient } from '../relay/client.js';

export class LinkUnreachable extends Error {
  constructor(code = null) {
    super('the relay could not be reached');
    this.name = 'LinkUnreachable';
    this.wsCode = code;
  }
}

export const closeCodeToError = (code) => (code >= 4000 && code <= 4999 ? code - 4000 : ErrorCode.SHUTDOWN);

// The relay endpoint of the origin that served the shell (the shell, /pair and /v1/client share one host;
// specification 9.1 and 16.2).
export function relayEndpoint(location = globalThis.location) {
  return `${location.protocol === 'http:' ? 'ws:' : 'wss:'}//${location.host}/v1/client`;
}

export function openLink({url, store, WebSocket = globalThis.WebSocket, makeClient = (options) => new RelayClient(options), onClient = null}) {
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
    const link = {
      send: (bytes) => { try { socket.send(bytes); } catch { /* closing */ } },
      close: (code) => { try { socket.close(code); } catch { /* closed */ } },
    };
    const client = makeClient({link, store});
    onClient?.(client, socket);
    socket.onopen = () => {
      opened = true;
      resolve({client, socket});
    };
    socket.onmessage = (event) => {
      if (typeof event.data === 'string') {
        client.close(ErrorCode.PROTOCOL_ERROR).catch(() => {});
        return;
      }
      client.receive(new Uint8Array(event.data));
    };
    socket.onerror = () => {};
    socket.onclose = (event) => {
      if (!opened) reject(new LinkUnreachable(event.code));
      else client.linkClosed(closeCodeToError(event.code));
    };
  });
}
