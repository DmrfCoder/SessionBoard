// Identifiers, transcript hashing, the key schedule and version negotiation (mirrors tatai/remote/schedule.py).

import {
  AGENT_ID_LABEL, DEVICE_ID_LABEL, ErrorCode, FINISHED_SIZE, HKDF_SALT, IV_SIZE, KEY_SIZE, LABEL_PREFIX,
  MAX_VERSIONS, PAIRING_ID_LABEL, PAIRING_ID_SIZE, SHARE_ID_LABEL, SHARE_ID_SIZE,
  VERIFICATION_CODE_DIGITS, VERIFICATION_CODE_SIZE,
} from './constants.js';
import { asciiBytes, concat, toBytes, u32 } from './bytes.js';
import { hkdfSha256, hmacSha256, sha256 } from './crypto.js';
import { RelayProtocolError } from './errors.js';

export const agentIdFor = (publicRaw) => sha256(concat(AGENT_ID_LABEL, Uint8Array.of(0), publicRaw));
export const deviceIdFor = (publicRaw) => sha256(concat(DEVICE_ID_LABEL, Uint8Array.of(0), publicRaw));
export const pairingIdFor = (secret) => hkdfSha256(secret, HKDF_SALT, PAIRING_ID_LABEL, PAIRING_ID_SIZE);
export const shareIdFor = (secret) => hkdfSha256(secret, HKDF_SALT, SHARE_ID_LABEL, SHARE_ID_SIZE);

// Ordered entries; digest = SHA-256 over (u32 length || bytes) of each entry, starting with the context.
export class Transcript {
  #entries;

  constructor(context) {
    this.#entries = [toBytes(context).slice()];
  }

  add(...entries) {
    for (const entry of entries) this.#entries.push(toBytes(entry).slice());
  }

  digest() {
    return sha256(concat(...this.#entries.flatMap((entry) => [u32(entry.length), entry])));
  }
}

// HKDF-SHA256(IKM, salt = "tatai-relay-v1", info = prefix || label || 0x00 || transcript hash).
export function kdf(ikm, label, transcriptHash, length) {
  return hkdfSha256(ikm, HKDF_SALT, concat(LABEL_PREFIX, asciiBytes(label), Uint8Array.of(0), transcriptHash), length);
}

export const signatureMessage = (purpose, transcriptHash) => concat(LABEL_PREFIX, asciiBytes(purpose), Uint8Array.of(0), transcriptHash);

export const finishedMac = (key, transcriptHash) => hmacSha256(key, transcriptHash);

async function direction(ikm, prefix, name, th) {
  return { key: await kdf(ikm, `${prefix} ${name} key`, th, KEY_SIZE), iv: await kdf(ikm, `${prefix} ${name} iv`, th, IV_SIZE) };
}

// phase is "pair" or "hs".
export async function derivePhaseKeys(ikm, phase, th) {
  return {
    a2d: await direction(ikm, phase, 'a2d', th),
    d2a: await direction(ikm, phase, 'd2a', th),
    finishedAgent: await kdf(ikm, `${phase} agent finished`, th, FINISHED_SIZE),
    finishedDevice: await kdf(ikm, `${phase} device finished`, th, FINISHED_SIZE),
  };
}

export async function deriveTrafficKeys(ikm, th) {
  return { a2d: await direction(ikm, 'app', 'a2d', th), d2a: await direction(ikm, 'app', 'd2a', th) };
}

// The 6-digit pairing code both screens show: u64(KDF(IKM, "pair verification code", th, 8)) mod 10^6, where IKM is
// the pairing IKM (ECDH shared secret || pairing secret) and th the complete pairing transcript. Bias < 2^-44.
export async function verificationCode(ikm, transcriptHash) {
  const raw = await kdf(ikm, 'pair verification code', transcriptHash, VERIFICATION_CODE_SIZE);
  const value = new DataView(raw.buffer, raw.byteOffset, raw.byteLength).getBigUint64(0);
  return Number(value % (10n ** BigInt(VERIFICATION_CODE_DIGITS)));
}

// Display form: zero-padded and split in two groups, e.g. "042 917".
export function formatVerificationCode(code) {
  const digits = String(code).padStart(VERIFICATION_CODE_DIGITS, '0');
  return `${digits.slice(0, 3)} ${digits.slice(3)}`;
}

// 96-bit AES-GCM nonce: the per-direction IV XOR the 64-bit big-endian sequence number.
export function nonceFor(iv, sequence) {
  const nonce = toBytes(iv).slice();
  let seq = BigInt(sequence);
  for (let i = 11; i >= 4; i--) {
    nonce[i] ^= Number(seq & 0xffn);
    seq >>= 8n;
  }
  return nonce;
}

export function validateVersions(versions) {
  const list = Array.from(versions);
  const ok = list.length >= 1 && list.length <= MAX_VERSIONS
    && list.every((v) => Number.isInteger(v) && v >= 1 && v <= 255)
    && list.every((v, i) => i === 0 || list[i - 1] > v);
  if (!ok) throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid version list');
  return list;
}

export function selectVersion(offered, supported) {
  const common = offered.filter((v) => supported.includes(v));
  if (!common.length) throw new RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'no common protocol version');
  return Math.max(...common);
}

// Device-side downgrade check: the agent must pick the highest version both sides list.
export function checkSelectedVersion(selected, offered, agentVersions) {
  if (!offered.includes(selected) || !agentVersions.includes(selected)) {
    throw new RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'selected version was not offered');
  }
  if (selected !== Math.max(...offered.filter((v) => agentVersions.includes(v)))) {
    throw new RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'version downgrade');
  }
}
