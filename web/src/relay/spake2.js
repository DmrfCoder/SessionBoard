// SPAKE2 over P-256 (RFC 9382) for 6-digit PIN unlock and persistent browser device registration.
// Mirrors tatai/remote/spake2.py byte-for-byte.

import {
  ErrorCode, FINISHED_SIZE, InnerType, IV_SIZE, PIN_DIGITS, PROTOCOL_VERSION, PUBLIC_KEY_SIZE, SIGNATURE_SIZE,
} from './constants.js';
import { Reader, asciiBytes, concat, decodeName, encodeName, fromHex, toBytes, u8, u16 } from './bytes.js';
import {
  aesGcmOpen, aesGcmSeal, constantTimeEqual, ecdsaVerify, hkdfSha256, hmacSha256, importAesKey, sha256,
} from './crypto.js';
import { normalizeSlug } from './envelope.js';
import { RelayProtocolError } from './errors.js';
import { agentIdFor } from './schedule.js';

const P256_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffffn;
const P256_B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604bn;
const P256_ORDER = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551n;
const P256_GX = 0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296n;
const P256_GY = 0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5n;

const M_UNCOMPRESSED = fromHex(
  '04886e2f97ace46e55ba9dd7242579f2993b64e16ef3dcab95afd497333d8fa12f'
  + '5ff355163e43ce224e0b0e65ff02ac8e5c7be09419c785e0ca547d55a12e2d20',
);
const N_UNCOMPRESSED = fromHex(
  '04d8bbd6c639c62937b04d997f38c3770719c629d7014d49a24b4f98baa1292b49'
  + '07d60aa6bfade45008a636337f5168c64d9bd36034808cd564490b1e656edbe7',
);

const PIN_SALT = asciiBytes('tatai-relay-v1 pin-salt');
const PIN_W_INFO = asciiBytes('spake2-w');
const PIN_TRANSCRIPT_LABEL = concat(asciiBytes('tatai-relay-v1 pin-spake2'), Uint8Array.of(0));
const PIN_KEYS_INFO = asciiBytes('tatai-relay-v1 pin-keys');
const PIN_AGENT_CONFIRM = concat(asciiBytes('agent-confirm'), Uint8Array.of(0));
const PIN_DEVICE_CONFIRM = concat(asciiBytes('device-confirm'), Uint8Array.of(0));
const PIN_AGENT_SIG = concat(asciiBytes('tatai-relay-v1 pin-agent-sig'), Uint8Array.of(0));
const PIN_DEVICE_SIG = concat(asciiBytes('tatai-relay-v1 pin-device-sig'), Uint8Array.of(0));

const PIN_RE = new RegExp(`^[0-9]{${PIN_DIGITS}}$`);

export function validatePin(pin) {
  if (typeof pin !== 'string') throw new TypeError('invalid pin');
  const cleaned = pin.trim();
  if (!PIN_RE.test(cleaned)) throw new TypeError('invalid pin');
  return cleaned;
}

const mod = (n, m = P256_P) => {
  const r = n % m;
  return r < 0n ? r + m : r;
};

function modPow(base, exp, m) {
  let result = 1n;
  let b = mod(base, m);
  let e = exp;
  while (e > 0n) {
    if (e & 1n) result = (result * b) % m;
    b = (b * b) % m;
    e >>= 1n;
  }
  return result;
}

function bytesToBigInt(bytes) {
  let out = 0n;
  for (let i = 0; i < bytes.length; i++) out = (out << 8n) | BigInt(bytes[i]);
  return out;
}

function bigIntToBytes32(value) {
  const out = new Uint8Array(32);
  let v = value;
  for (let i = 31; i >= 0; i--) {
    out[i] = Number(v & 0xffn);
    v >>= 8n;
  }
  return out;
}

function decodePoint(raw) {
  const bytes = toBytes(raw);
  if (bytes.length !== PUBLIC_KEY_SIZE || bytes[0] !== 0x04) {
    throw new RelayProtocolError(ErrorCode.BAD_KEY, 'invalid uncompressed P-256 point');
  }
  const x = bytesToBigInt(bytes.subarray(1, 33));
  const y = bytesToBigInt(bytes.subarray(33, 65));
  if (x >= P256_P || y >= P256_P) throw new RelayProtocolError(ErrorCode.BAD_KEY, 'point coordinate out of range');
  const rhs = mod(x * x * x - 3n * x + P256_B);
  if (mod(y * y) !== rhs) throw new RelayProtocolError(ErrorCode.BAD_KEY, 'point not on P-256 curve');
  return [x, y, 1n];
}

function pointNeg(pt) {
  if (!pt) return null;
  return [pt[0], mod(-pt[1]), pt[2]];
}

function pointDouble(pt) {
  if (!pt || pt[1] === 0n) return null;
  const [x1, y1, z1] = pt;
  const z2 = mod(z1 * z1);
  const m = mod(3n * (x1 - z2) * (x1 + z2));
  const y2 = mod(y1 * y1);
  const s = mod(4n * x1 * y2);
  const x3 = mod(m * m - 2n * s);
  const y4 = mod(y2 * y2);
  const y3 = mod(m * (s - x3) - 8n * y4);
  const z3 = mod(2n * y1 * z1);
  return [x3, y3, z3];
}

function pointAdd(p1, p2) {
  if (!p1) return p2;
  if (!p2) return p1;
  const [x1, y1, z1] = p1;
  const [x2, y2, z2] = p2;
  const z1z1 = mod(z1 * z1);
  const z2z2 = mod(z2 * z2);
  const u1 = mod(x1 * z2z2);
  const u2 = mod(x2 * z1z1);
  const s1 = mod(y1 * z2 * z2z2);
  const s2 = mod(y2 * z1 * z1z1);
  if (u1 === u2) return s1 === s2 ? pointDouble(p1) : null;
  const h = mod(u2 - u1);
  const r = mod(s2 - s1);
  const hh = mod(h * h);
  const hhh = mod(h * hh);
  const v = mod(u1 * hh);
  const x3 = mod(r * r - hhh - 2n * v);
  const y3 = mod(r * (v - x3) - s1 * hhh);
  const z3 = mod(h * z1 * z2);
  return [x3, y3, z3];
}

function scalarMul(k, pt) {
  if (!pt || k % P256_ORDER === 0n) return null;
  let acc = null;
  let addend = pt;
  let n = k;
  while (n > 0n) {
    if (n & 1n) acc = pointAdd(acc, addend);
    addend = pointDouble(addend);
    n >>= 1n;
  }
  return acc;
}

function encodePoint(pt) {
  if (!pt || pt[2] === 0n) throw new RelayProtocolError(ErrorCode.BAD_KEY, 'point at infinity');
  const [x, y, z] = pt;
  const invZ = modPow(z, P256_P - 2n, P256_P);
  const invZ2 = mod(invZ * invZ);
  const invZ3 = mod(invZ2 * invZ);
  const ax = mod(x * invZ2);
  const ay = mod(y * invZ3);
  return concat(Uint8Array.of(0x04), bigIntToBytes32(ax), bigIntToBytes32(ay));
}

const G_PT = [P256_GX, P256_GY, 1n];
const M_PT = decodePoint(M_UNCOMPRESSED);
const N_PT = decodePoint(N_UNCOMPRESSED);

export async function derivePinScalar(slug, pin) {
  const slugRaw = asciiBytes(normalizeSlug(slug));
  const pinRaw = asciiBytes(validatePin(pin));
  const okm = await hkdfSha256(concat(slugRaw, Uint8Array.of(0), pinRaw), PIN_SALT, PIN_W_INFO, 48);
  return (bytesToBigInt(okm) % (P256_ORDER - 1n)) + 1n;
}

function randomScalar(randomness) {
  const raw = randomness.randomBytes(48);
  return (bytesToBigInt(raw) % (P256_ORDER - 1n)) + 1n;
}

async function deriveSchedule(slug, xBytes, yBytes, kBytes, wScalar) {
  const slugRaw = asciiBytes(slug);
  const th = await sha256(concat(
    PIN_TRANSCRIPT_LABEL,
    u8(slugRaw.length),
    slugRaw,
    xBytes,
    yBytes,
    kBytes,
    bigIntToBytes32(wScalar),
  ));
  const okm = await hkdfSha256(kBytes, th, PIN_KEYS_INFO, 184);
  return {
    th,
    confirmA: okm.subarray(0, 32),
    confirmD: okm.subarray(32, 64),
    s2cKey: await importAesKey(okm.subarray(64, 96)),
    s2cIv: okm.subarray(96, 108),
    c2sKey: await importAesKey(okm.subarray(108, 140)),
    c2sIv: okm.subarray(140, 152),
    doneKey: await importAesKey(okm.subarray(152, 184)),
    doneIv: new Uint8Array(IV_SIZE),
  };
}

export class DevicePinUnlock {
  #slug; #pin; #identity; #deviceName; #randomness;
  #w = null; #xScalar = null; #xBytes = null; #keys = null; #agentPublic = null; #agentName = null;

  constructor(slug, pin, identity, deviceName, randomness) {
    this.#slug = normalizeSlug(slug);
    this.#pin = validatePin(pin);
    this.#identity = identity;
    encodeName(deviceName);
    this.#deviceName = deviceName;
    this.#randomness = randomness;
  }

  async start() {
    this.#w = await derivePinScalar(this.#slug, this.#pin);
    this.#xScalar = randomScalar(this.#randomness);
    const xPt = pointAdd(scalarMul(this.#xScalar, G_PT), scalarMul(this.#w, M_PT));
    this.#xBytes = encodePoint(xPt);
    const slugRaw = asciiBytes(this.#slug);
    return concat(Uint8Array.of(PROTOCOL_VERSION, InnerType.PIN_HELLO), u8(slugRaw.length), slugRaw, this.#xBytes);
  }

  async receiveReply(payload) {
    const bytes = toBytes(payload);
    const reader = new Reader(bytes);
    if (reader.u8() !== PROTOCOL_VERSION) throw new RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unsupported version');
    if (reader.u8() !== InnerType.PIN_REPLY) throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected PIN_REPLY');
    const yBytes = reader.take(PUBLIC_KEY_SIZE);
    const macA = reader.take(FINISHED_SIZE);
    const ctAgent = reader.rest();

    const yPt = decodePoint(yBytes);
    const basePt = pointAdd(yPt, pointNeg(scalarMul(this.#w, N_PT)));
    if (!basePt) throw new RelayProtocolError(ErrorCode.BAD_KEY, 'invalid SPAKE2 share');
    const kBytes = encodePoint(scalarMul(this.#xScalar, basePt));

    const keys = await deriveSchedule(this.#slug, this.#xBytes, yBytes, kBytes, this.#w);
    this.#keys = keys;
    const expectedMac = await hmacSha256(keys.confirmA, concat(PIN_AGENT_CONFIRM, keys.th));
    if (!constantTimeEqual(macA, expectedMac)) {
      throw new RelayProtocolError(ErrorCode.PIN_INVALID, 'incorrect PIN');
    }

    const aad = bytes.subarray(0, 2 + PUBLIC_KEY_SIZE + FINISHED_SIZE);
    const pt = await aesGcmOpen(keys.s2cKey, keys.s2cIv, ctAgent, aad, ErrorCode.PIN_INVALID);
    const inner = new Reader(pt);
    const agentPublic = inner.take(PUBLIC_KEY_SIZE);
    const agentSig = inner.take(SIGNATURE_SIZE);
    const nlen = inner.u8();
    const agentName = decodeName(inner.take(nlen));
    inner.end();

    if (!(await ecdsaVerify(agentPublic, agentSig, concat(PIN_AGENT_SIG, keys.th)))) {
      throw new RelayProtocolError(ErrorCode.HANDSHAKE_FAILED, 'agent signature invalid');
    }
    this.#agentPublic = agentPublic;
    this.#agentName = agentName;

    const macD = await hmacSha256(keys.confirmD, concat(PIN_DEVICE_CONFIRM, keys.th));
    const nameRaw = encodeName(this.#deviceName);
    const sigD = await this.#identity.sign(concat(PIN_DEVICE_SIG, keys.th));
    const ptDev = concat(this.#identity.publicRaw, sigD, u8(nameRaw.length), nameRaw);
    const header = concat(Uint8Array.of(PROTOCOL_VERSION, InnerType.PIN_AUTH), macD);
    const ctDev = await aesGcmSeal(keys.c2sKey, keys.c2sIv, ptDev, header);
    return concat(header, ctDev);
  }

  async receiveDone(payload) {
    const bytes = toBytes(payload);
    const reader = new Reader(bytes);
    if (reader.u8() !== PROTOCOL_VERSION) throw new RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unsupported version');
    if (reader.u8() !== InnerType.PIN_DONE) throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'expected PIN_DONE');
    const ct = reader.rest();
    const pt = await aesGcmOpen(this.#keys.doneKey, this.#keys.doneIv, ct, bytes.subarray(0, 2), ErrorCode.DECRYPT_FAILED);
    const inner = new Reader(pt);
    const status = inner.u16();
    inner.end();
    return {
      status,
      agentId: await agentIdFor(this.#agentPublic),
      agentPublic: this.#agentPublic,
      agentName: this.#agentName,
      slug: this.#slug,
    };
  }
}
