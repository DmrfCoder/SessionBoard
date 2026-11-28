// Encoding of the end-to-end pairing and handshake messages (mirrors tatai/remote/messages.py).

import {
  ErrorCode, FINISHED_SIZE, HELLO_FRAMING, ID_SIZE, InnerType, MAX_INNER_MESSAGE_SIZE, NONCE_SIZE, PAIRING_ID_SIZE,
  PROTOCOL_VERSION, PUBLIC_KEY_SIZE, SIGNATURE_SIZE, TAG_SIZE,
} from './constants.js';
import { Reader, concat, toBytes, u8, u16 } from './bytes.js';
import { RelayProtocolError } from './errors.js';
import { validateVersions } from './schedule.js';

export const REPLY_PLAINTEXT = Object.freeze({
  [InnerType.PAIR_REPLY]: PUBLIC_KEY_SIZE + SIGNATURE_SIZE + FINISHED_SIZE,
  [InnerType.SHARE_REPLY]: PUBLIC_KEY_SIZE + 1 + SIGNATURE_SIZE + FINISHED_SIZE,
  [InnerType.HELLO_REPLY]: SIGNATURE_SIZE + FINISHED_SIZE,
});
export const AUTH_PLAINTEXT = PUBLIC_KEY_SIZE + SIGNATURE_SIZE + FINISHED_SIZE;

export function peekType(data) {
  const bytes = toBytes(data);
  if (bytes.length > MAX_INNER_MESSAGE_SIZE) throw new RelayProtocolError(ErrorCode.MESSAGE_TOO_LARGE, 'inner message too large');
  if (bytes.length < 2) throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'inner message too short');
  return [bytes[0], bytes[1]];
}

export function encodeVersions(versions) {
  const list = validateVersions(versions);
  return concat(u8(list.length), Uint8Array.from(list));
}

const readVersions = (reader) => validateVersions(reader.take(reader.u8()));

export function encodeHello(kind, versions, agentId, ephemeral, nonce, pairingId = null) {
  const parts = [Uint8Array.of(HELLO_FRAMING, kind), encodeVersions(versions), agentId];
  if (kind === InnerType.PAIR_HELLO || kind === InnerType.SHARE_HELLO) parts.push(pairingId);
  return concat(...parts, ephemeral, nonce);
}

export function parseHello(data, kind) {
  const [first, seen] = peekType(data);
  if (seen !== kind) throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected message type');
  if (first !== HELLO_FRAMING) throw new RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unknown hello framing');
  const reader = new Reader(data);
  reader.take(2);
  const versions = readVersions(reader);
  const agentId = reader.take(ID_SIZE);
  const pairingId = (kind === InnerType.PAIR_HELLO || kind === InnerType.SHARE_HELLO) ? reader.take(PAIRING_ID_SIZE) : null;
  const ephemeral = reader.take(PUBLIC_KEY_SIZE);
  const nonce = reader.take(NONCE_SIZE);
  reader.end();
  return { versions, agentId, pairingId, ephemeral, nonce };
}

export function encodeReplyPrefix(kind, version, versions, ephemeral, nonce) {
  return concat(Uint8Array.of(version, kind), encodeVersions(versions), ephemeral, nonce);
}

export function parseReply(data, kind) {
  const bytes = toBytes(data);
  const [version, seen] = peekType(bytes);
  if (seen !== kind) throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected message type');
  const reader = new Reader(bytes);
  reader.take(2);
  const versions = readVersions(reader);
  const ephemeral = reader.take(PUBLIC_KEY_SIZE);
  const nonce = reader.take(NONCE_SIZE);
  const prefix = bytes.slice(0, reader.offset);
  const ciphertext = reader.take(REPLY_PLAINTEXT[kind] + TAG_SIZE);
  reader.end();
  return { version, versions, ephemeral, nonce, prefix, ciphertext };
}

export const header = (version, kind) => Uint8Array.of(version, kind);

// AUTH, PAIR_AUTH and PAIR_DONE: [2-byte header used as AAD, ciphertext].
export function splitSealed(data, kind, version) {
  const bytes = toBytes(data);
  const [first, seen] = peekType(bytes);
  if (seen !== kind) throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'unexpected message type');
  if (first !== version) throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'version mismatch');
  if (bytes.length < 2 + TAG_SIZE) throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'ciphertext too short');
  return [bytes.slice(0, 2), bytes.slice(2)];
}

export const encodeAlert = (code, version = PROTOCOL_VERSION) => concat(Uint8Array.of(version, InnerType.ALERT), u16(code));

export function parseAlert(data) {
  const reader = new Reader(data);
  reader.take(2);
  const code = reader.u16();
  reader.end();
  return code;
}
