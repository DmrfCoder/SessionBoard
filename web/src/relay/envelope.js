// The relay-visible outer envelope and the agent's signed relay challenge (mirrors tatai/remote/envelope.py).

import {
  ENVELOPE_VERSION, EnvelopeType, ErrorCode, ID_SIZE, MAX_ENVELOPE_SIZE, MAX_SLUG_BYTES, MIN_SLUG_BYTES,
  NONCE_SIZE, PING_SIZE, PUBLIC_KEY_SIZE, RELAY_AUTH_LABEL, RESERVED_SLUGS, SIGNATURE_SIZE,
} from './constants.js';
import { Reader, asciiBytes, concat, toBytes, u8, u16, u32 } from './bytes.js';
import { ecdsaVerify } from './crypto.js';
import { RelayProtocolError } from './errors.js';
import { agentIdFor } from './schedule.js';

const HOST = /^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?$/;
const SLUG = /^[a-z0-9][a-z0-9_-]{1,31}$/;
const RESERVED_SET = new Set(RESERVED_SLUGS);
const decoder = new TextDecoder('utf-8', { fatal: true });
const head = (type) => Uint8Array.of(ENVELOPE_VERSION, type);

export function normalizeSlug(slug) {
  if (typeof slug !== 'string') throw new TypeError('invalid slug');
  const cleaned = slug.trim().toLowerCase();
  if (cleaned.length < MIN_SLUG_BYTES || cleaned.length > MAX_SLUG_BYTES || !SLUG.test(cleaned) || RESERVED_SET.has(cleaned)) {
    throw new TypeError('invalid slug');
  }
  return cleaned;
}

function readSlug(reader) {
  const len = reader.u8();
  const raw = reader.take(len);
  for (let i = 0; i < raw.length; i++) {
    if (raw[i] < 0x20 || raw[i] > 0x7e) throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid slug');
  }
  try {
    return normalizeSlug(decoder.decode(raw));
  } catch {
    throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid slug');
  }
}

export const encodeChallenge = (nonce) => concat(head(EnvelopeType.CHALLENGE), nonce);
export const encodeAgentAuth = (agentPublic, signature) => concat(head(EnvelopeType.AGENT_AUTH), agentPublic, signature);
export const encodeAgentReady = (agentId, maxClients, maxDevices, maxEnvelope, dailyQuotaMib) =>
  concat(head(EnvelopeType.AGENT_READY), agentId, u16(maxClients), u16(maxDevices), u32(maxEnvelope), u32(dailyQuotaMib));
export function encodeAgentSlug(slug) {
  const raw = asciiBytes(normalizeSlug(slug));
  return concat(head(EnvelopeType.AGENT_SLUG), u8(raw.length), raw);
}
export function encodeAgentSlugAck(code, slug) {
  const raw = asciiBytes(normalizeSlug(slug));
  return concat(head(EnvelopeType.AGENT_SLUG_ACK), u16(code), u8(raw.length), raw);
}
export function encodeConn(type, connId, code = null) {
  const withCode = type === EnvelopeType.CONN_CLOSE || type === EnvelopeType.CONN_CLOSED;
  return concat(head(type), u32(connId), withCode ? u16(code) : new Uint8Array(0));
}
export const encodeData = (connId, payload) => concat(head(EnvelopeType.DATA), u32(connId), payload);
export const encodeClientOpen = (agentId) => concat(head(EnvelopeType.CLIENT_OPEN), agentId);
export function encodeClientOpenSlug(slug) {
  const raw = asciiBytes(normalizeSlug(slug));
  return concat(head(EnvelopeType.CLIENT_OPEN_SLUG), u8(raw.length), raw);
}
export const encodeClientOpened = () => head(EnvelopeType.CLIENT_OPENED);
export const encodeClientSlugOpened = (agentId) => concat(head(EnvelopeType.CLIENT_SLUG_OPENED), agentId);
export const encodeClientData = (payload) => concat(head(EnvelopeType.CLIENT_DATA), payload);
export function encodePing(type, payload) {
  if (toBytes(payload).length !== PING_SIZE) throw new TypeError('ping payload size');
  return concat(head(type), payload);
}
export const encodeError = (code) => concat(head(EnvelopeType.ERROR), u16(code));

export function parseEnvelope(data) {
  const bytes = toBytes(data);
  if (bytes.length > MAX_ENVELOPE_SIZE) throw new RelayProtocolError(ErrorCode.MESSAGE_TOO_LARGE, 'envelope too large');
  const reader = new Reader(bytes);
  if (reader.u8() !== ENVELOPE_VERSION) throw new RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unknown envelope version');
  const type = reader.u8();
  let envelope;
  switch (type) {
    case EnvelopeType.CHALLENGE: envelope = { type, nonce: reader.take(NONCE_SIZE) }; break;
    case EnvelopeType.AGENT_AUTH: envelope = { type, agentPublic: reader.take(PUBLIC_KEY_SIZE), signature: reader.take(SIGNATURE_SIZE) }; break;
    case EnvelopeType.AGENT_READY:
      envelope = { type, agentId: reader.take(ID_SIZE), maxClients: reader.u16(), maxDevices: reader.u16(), maxEnvelope: reader.u32(), dailyQuotaMib: reader.u32() };
      break;
    case EnvelopeType.AGENT_SLUG: envelope = { type, slug: readSlug(reader) }; break;
    case EnvelopeType.AGENT_SLUG_ACK: envelope = { type, code: reader.u16(), slug: readSlug(reader) }; break;
    case EnvelopeType.CONN_OPEN:
    case EnvelopeType.CONN_READY: envelope = { type, connId: reader.u32() }; break;
    case EnvelopeType.CONN_CLOSE:
    case EnvelopeType.CONN_CLOSED: envelope = { type, connId: reader.u32(), code: reader.u16() }; break;
    // Payload limits are enforced per connection by the endpoints (see the Python module).
    case EnvelopeType.DATA: return { type, connId: reader.u32(), payload: reader.rest() };
    case EnvelopeType.CLIENT_DATA: return { type, payload: reader.rest() };
    case EnvelopeType.PING:
    case EnvelopeType.PONG: envelope = { type, payload: reader.take(PING_SIZE) }; break;
    case EnvelopeType.ERROR: envelope = { type, code: reader.u16() }; break;
    case EnvelopeType.CLIENT_OPEN: envelope = { type, agentId: reader.take(ID_SIZE) }; break;
    case EnvelopeType.CLIENT_OPEN_SLUG: envelope = { type, slug: readSlug(reader) }; break;
    case EnvelopeType.CLIENT_OPENED: envelope = { type }; break;
    case EnvelopeType.CLIENT_SLUG_OPENED: envelope = { type, agentId: reader.take(ID_SIZE) }; break;
    default: throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'unknown envelope type');
  }
  reader.end();
  return envelope;
}

export function normalizeRelayHost(host) {
  const value = String(host).toLowerCase();
  if (!HOST.test(value)) throw new TypeError('invalid relay host');
  return value;
}

export function relayAuthMessage(relayHost, nonce, agentId) {
  const host = asciiBytes(normalizeRelayHost(relayHost));
  return concat(RELAY_AUTH_LABEL, Uint8Array.of(0), u8(host.length), host, nonce, agentId);
}

// Agent side (used by tests here; the agent itself is the Python connector).
export async function signRelayAuth(identity, relayHost, nonce) {
  const agentId = await agentIdFor(identity.publicRaw);
  return encodeAgentAuth(identity.publicRaw, await identity.sign(relayAuthMessage(relayHost, nonce, agentId)));
}

// Relay side: resolves to the authenticated agent_id or throws AGENT_AUTH_FAILED. No registry needed.
export async function verifyRelayAuth(relayHost, nonce, agentPublic, signature) {
  let valid = false;
  let agentId = null;
  try {
    agentId = await agentIdFor(agentPublic);
    valid = await ecdsaVerify(agentPublic, signature, relayAuthMessage(relayHost, nonce, agentId));
  } catch (err) {
    if (!(err instanceof RelayProtocolError)) throw err;
  }
  if (!valid) throw new RelayProtocolError(ErrorCode.AGENT_AUTH_FAILED, 'relay challenge signature invalid');
  return agentId;
}
