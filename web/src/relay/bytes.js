// Byte-level helpers shared by every module: big-endian integers, a strict reader, hex,
// canonical base64url and display-name rules. No dependencies.

import { ErrorCode, MAX_NAME_BYTES } from './constants.js';
import { RelayProtocolError } from './errors.js';

const encoder = new TextEncoder();
const strictDecoder = new TextDecoder('utf-8', { fatal: true });

export function toBytes(value) {
  if (value instanceof Uint8Array) return value;
  if (value instanceof ArrayBuffer) return new Uint8Array(value);
  if (ArrayBuffer.isView(value)) return new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
  throw new TypeError('expected bytes');
}

export function concat(...parts) {
  const chunks = parts.map(toBytes);
  const out = new Uint8Array(chunks.reduce((sum, chunk) => sum + chunk.length, 0));
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.length;
  }
  return out;
}

function checkUint(value, max) {
  if (!Number.isInteger(value) || value < 0 || value > max) throw new RangeError('integer out of range');
}

export const u8 = (value) => { checkUint(value, 0xff); return Uint8Array.of(value); };
export const u16 = (value) => { checkUint(value, 0xffff); return Uint8Array.of(value >>> 8, value & 0xff); };
export function u32(value) {
  checkUint(value, 0xffffffff);
  const out = new Uint8Array(4);
  new DataView(out.buffer).setUint32(0, value);
  return out;
}
export function u64(value) {
  const big = BigInt(value);
  if (big < 0n || big > 0xffffffffffffffffn) throw new RangeError('integer out of range');
  const out = new Uint8Array(8);
  new DataView(out.buffer).setBigUint64(0, big);
  return out;
}

// Sequential parser; malformed input raises RelayProtocolError(PROTOCOL_ERROR).
export class Reader {
  #data;
  #pos = 0;

  constructor(data) {
    this.#data = toBytes(data);
  }

  get offset() { return this.#pos; }

  remaining() { return this.#data.length - this.#pos; }

  take(size) {
    const end = this.#pos + size;
    if (size < 0 || end > this.#data.length) throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'truncated message');
    const chunk = this.#data.slice(this.#pos, end);
    this.#pos = end;
    return chunk;
  }

  u8() { return this.take(1)[0]; }
  u16() { const b = this.take(2); return (b[0] << 8) | b[1]; }
  u32() { const b = this.take(4); return new DataView(b.buffer).getUint32(0); }
  u64() { const b = this.take(8); return new DataView(b.buffer).getBigUint64(0); }
  rest() { return this.take(this.#data.length - this.#pos); }

  end() {
    if (this.#pos !== this.#data.length) throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'trailing bytes');
  }
}

export function toHex(data) {
  return Array.from(toBytes(data), (b) => b.toString(16).padStart(2, '0')).join('');
}

export function fromHex(text) {
  if (typeof text !== 'string' || text.length % 2 || /[^0-9a-f]/i.test(text)) throw new TypeError('invalid hex');
  const out = new Uint8Array(text.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(text.slice(2 * i, 2 * i + 2), 16);
  return out;
}

const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_';

export function b64urlEncode(data) {
  const bytes = toBytes(data);
  let out = '';
  for (let i = 0; i < bytes.length; i += 3) {
    const n = (bytes[i] << 16) | ((bytes[i + 1] ?? 0) << 8) | (bytes[i + 2] ?? 0);
    const chars = Math.min(4, Math.ceil(((bytes.length - i) * 8) / 6));
    for (let j = 0; j < chars; j++) out += B64[(n >> (18 - 6 * j)) & 63];
  }
  return out;
}

// Decode unpadded base64url; non-canonical spellings are rejected so every value has exactly one.
export function b64urlDecode(text, size = null) {
  if (typeof text !== 'string' || /[^A-Za-z0-9_-]/.test(text) || text.length % 4 === 1) throw new TypeError('invalid base64url');
  const out = new Uint8Array(Math.floor((text.length * 6) / 8));
  let bits = 0;
  let acc = 0;
  let pos = 0;
  for (const ch of text) {
    acc = (acc << 6) | B64.indexOf(ch);
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      out[pos++] = (acc >> bits) & 0xff;
    }
    acc &= (1 << bits) - 1;
  }
  if (b64urlEncode(out) !== text || (size !== null && out.length !== size)) throw new TypeError('invalid base64url');
  return out;
}

// A display name: 1..96 bytes of UTF-8 (no lone surrogates) without C0/C1 control characters.
export function encodeName(name) {
  if (typeof name !== 'string') throw new TypeError('name must be a string');
  const bytes = encoder.encode(name);
  let valid = bytes.length >= 1 && bytes.length <= MAX_NAME_BYTES && strictDecoder.decode(bytes) === name;
  for (const ch of name) {
    const cp = ch.codePointAt(0);
    if (cp < 0x20 || (cp >= 0x7f && cp <= 0x9f)) valid = false;
  }
  if (!valid) throw new TypeError('invalid display name');
  return bytes;
}

export function decodeName(bytes) {
  try {
    const name = strictDecoder.decode(toBytes(bytes));
    encodeName(name);
    return name;
  } catch {
    throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'invalid display name');
  }
}

export const nameField = (name) => { const bytes = encodeName(name); return concat(u8(bytes.length), bytes); };
export const readName = (reader) => decodeName(reader.take(reader.u8()));

export const asciiBytes = (text) => {
  if (typeof text !== 'string' || /[^\x00-\x7f]/.test(text)) throw new TypeError('expected ASCII');
  return encoder.encode(text);
};

export const asciiText = (bytes) => String.fromCharCode(...toBytes(bytes));
