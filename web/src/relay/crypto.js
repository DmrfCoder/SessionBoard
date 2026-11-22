// Cryptographic primitives over the standard WebCrypto API only (globalThis.crypto.subtle), so the same
// module runs in browsers (secure contexts) and Node. Suite v1: P-256 ECDH/ECDSA, HKDF-SHA256, AES-256-GCM.

import { ErrorCode, NONCE_SIZE, PUBLIC_KEY_SIZE, SIGNATURE_SIZE } from './constants.js';
import { b64urlDecode, b64urlEncode, fromHex, toBytes } from './bytes.js';
import { CryptoUnavailableError, RelayProtocolError } from './errors.js';

const EC = Object.freeze({ name: 'ECDSA', namedCurve: 'P-256' });
const DH = Object.freeze({ name: 'ECDH', namedCurve: 'P-256' });
const SIGN = Object.freeze({ name: 'ECDSA', hash: 'SHA-256' });

export function subtle() {
  const value = globalThis.crypto?.subtle;
  if (!value) throw new CryptoUnavailableError();
  return value;
}

export function cryptoAvailable() {
  return Boolean(globalThis.crypto?.subtle && globalThis.crypto?.getRandomValues);
}

export function randomBytes(size) {
  const out = new Uint8Array(size);
  globalThis.crypto.getRandomValues(out);
  return out;
}

// Constant-time comparison for anything derived from keys. Lengths are public.
export function constantTimeEqual(left, right) {
  const a = toBytes(left);
  const b = toBytes(right);
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

export async function sha256(data) {
  return new Uint8Array(await subtle().digest('SHA-256', toBytes(data)));
}

export async function hmacSha256(key, data) {
  const handle = await subtle().importKey('raw', toBytes(key), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return new Uint8Array(await subtle().sign('HMAC', handle, toBytes(data)));
}

export async function hkdfSha256(ikm, salt, info, length) {
  const handle = await subtle().importKey('raw', toBytes(ikm), 'HKDF', false, ['deriveBits']);
  const bits = await subtle().deriveBits({ name: 'HKDF', hash: 'SHA-256', salt: toBytes(salt), info: toBytes(info) }, handle, length * 8);
  return new Uint8Array(bits);
}

// Import an AES-256-GCM key as non-extractable (callers that own the raw bytes wipe them afterwards).
export async function importAesKey(raw) {
  return subtle().importKey('raw', toBytes(raw), { name: 'AES-GCM' }, false, ['encrypt', 'decrypt']);
}

export async function aesGcmSeal(key, nonce, plaintext, aad) {
  const out = await subtle().encrypt({ name: 'AES-GCM', iv: toBytes(nonce), additionalData: toBytes(aad), tagLength: 128 }, key, toBytes(plaintext));
  return new Uint8Array(out);
}

export async function aesGcmOpen(key, nonce, ciphertext, aad, code) {
  try {
    const out = await subtle().decrypt({ name: 'AES-GCM', iv: toBytes(nonce), additionalData: toBytes(aad), tagLength: 128 }, key, toBytes(ciphertext));
    return new Uint8Array(out);
  } catch {
    throw new RelayProtocolError(code, 'authentication tag mismatch');
  }
}

// P-256 field prime and curve coefficient b (FIPS 186-4 D.1.2.3); a = -3.
const P256_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffffn;
const P256_B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604bn;

const bigint = (bytes) => BigInt(`0x${Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')}`);

// The WebCrypto "raw" import steps only require rejecting decode errors and the identity point, so the
// curve equation y^2 = x^3 - 3x + b (mod p) is checked here explicitly rather than trusting every browser.
// Public keys are not secret, so this check need not be constant-time.
export function isOnCurve(raw) {
  const bytes = toBytes(raw);
  if (bytes.length !== PUBLIC_KEY_SIZE || bytes[0] !== 0x04) return false;
  const x = bigint(bytes.subarray(1, 33));
  const y = bigint(bytes.subarray(33));
  if (x >= P256_P || y >= P256_P) return false;
  const rhs = (((x * x) % P256_P) * x - 3n * x + P256_B) % P256_P;
  return (y * y) % P256_P === (rhs + P256_P) % P256_P;
}

// Peer public keys: only 65-byte uncompressed points that satisfy the curve equation.
export async function importPublicKey(raw, algorithm) {
  const bytes = toBytes(raw);
  if (bytes.length !== PUBLIC_KEY_SIZE || bytes[0] !== 0x04) {
    throw new RelayProtocolError(ErrorCode.BAD_KEY, 'public key must be an uncompressed P-256 point');
  }
  if (!isOnCurve(bytes)) throw new RelayProtocolError(ErrorCode.BAD_KEY, 'public key is not a valid P-256 point');
  try {
    return await subtle().importKey('raw', bytes, algorithm === 'ecdh' ? DH : EC, true, algorithm === 'ecdh' ? [] : ['verify']);
  } catch {
    throw new RelayProtocolError(ErrorCode.BAD_KEY, 'public key is not a valid P-256 point');
  }
}

export async function exportPublicKey(publicKey) {
  return new Uint8Array(await subtle().exportKey('raw', publicKey));
}

// ECDSA-P256-SHA256 verification of a raw r || s signature. Never throws for bad signatures.
export async function ecdsaVerify(publicRaw, signature, message) {
  const key = await importPublicKey(publicRaw, 'ecdsa');
  const sig = toBytes(signature);
  if (sig.length !== SIGNATURE_SIZE) return false;
  try {
    return await subtle().verify(SIGN, key, sig, toBytes(message));
  } catch {
    return false;
  }
}

// An identity is { publicRaw, sign(message) -> Promise<Uint8Array(64)> }; the private key stays inside WebCrypto.
export function identityFromKeys(privateKey, publicRaw) {
  return Object.freeze({
    publicRaw: toBytes(publicRaw).slice(),
    privateKey,
    async sign(message) {
      return new Uint8Array(await subtle().sign(SIGN, privateKey, toBytes(message)));
    },
  });
}

// A device's long-term key: generated non-extractable, so the private key can never be read out of WebCrypto.
export async function generateIdentity() {
  const pair = await subtle().generateKey(EC, false, ['sign', 'verify']);
  return identityFromKeys(pair.privateKey, await exportPublicKey(pair.publicKey));
}

// JWK import, for tests and test vectors (fixed keys). Non-extractable unless asked otherwise.
export async function importIdentityJwk(jwk, extractable = false) {
  const privateKey = await subtle().importKey('jwk', jwk, EC, extractable, ['sign']);
  return identityFromKeys(privateKey, jwkPublicRaw(jwk));
}

export function jwkPublicRaw(jwk) {
  const out = new Uint8Array(PUBLIC_KEY_SIZE);
  out[0] = 0x04;
  out.set(b64urlDecode(jwk.x, 32), 1);
  out.set(b64urlDecode(jwk.y, 32), 33);
  return out;
}

// Vector entries carry a hex scalar and an uncompressed public key.
export function vectorKeyToJwk(entry) {
  const pub = fromHex(entry.public);
  return { kty: 'EC', crv: 'P-256', d: b64urlEncode(fromHex(entry.d)), x: b64urlEncode(pub.slice(1, 33)), y: b64urlEncode(pub.slice(33)) };
}

function ephemeralFromKeys(privateKey, publicRaw) {
  return Object.freeze({
    publicRaw,
    async exchange(peerRaw) {
      const peer = await importPublicKey(peerRaw, 'ecdh');
      return new Uint8Array(await subtle().deriveBits({ name: 'ECDH', public: peer }, privateKey, 256));
    },
  });
}

export async function generateEphemeral() {
  const pair = await subtle().generateKey(DH, false, ['deriveBits']);
  return ephemeralFromKeys(pair.privateKey, await exportPublicKey(pair.publicKey));
}

// Production randomness: CSPRNG bytes and fresh WebCrypto ephemeral keys.
export const systemRandomness = Object.freeze({
  randomBytes,
  nonce: () => randomBytes(NONCE_SIZE),
  ephemeral: generateEphemeral,
});

// Deterministic randomness for test vectors: hands out the given byte strings and JWK key pairs in order.
export class FixedRandomness {
  #chunks;
  #jwks;

  constructor(chunks = [], jwks = []) {
    this.#chunks = chunks.map((chunk) => toBytes(chunk));
    this.#jwks = [...jwks];
  }

  randomBytes(size) {
    const next = this.#chunks.shift();
    if (!next || next.length !== size) throw new Error('fixed randomness exhausted or size mismatch');
    return next;
  }

  nonce() {
    return this.randomBytes(NONCE_SIZE);
  }

  async ephemeral() {
    const jwk = this.#jwks.shift();
    if (!jwk) throw new Error('fixed ephemeral keys exhausted');
    const privateKey = await subtle().importKey('jwk', jwk, DH, false, ['deriveBits']);
    return ephemeralFromKeys(privateKey, jwkPublicRaw(jwk));
  }
}
