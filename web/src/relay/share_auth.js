// End-to-end encrypted single-session share handshake (mirrors tatai/remote/share_auth.py):
// SHARE_HELLO -> SHARE_REPLY -> SHARE_AUTH -> TrafficKeys.

import {
  ErrorCode, FINISHED_SIZE, ID_SIZE, InnerType, LINK_VERSION, MAX_NAME_BYTES, MAX_SHARE_PASSCODE_BYTES,
  PUBLIC_KEY_SIZE, SHARE_CONTEXT, SHARE_FLAG_CHAT, SHARE_FLAG_PASSCODE, SHARE_SECRET_SIZE,
  SIGNATURE_SIZE, SUPPORTED_VERSIONS,
} from './constants.js';
import { b64urlDecode, b64urlEncode, concat, u8 } from './bytes.js';
import { aesGcmOpen, aesGcmSeal, constantTimeEqual, ecdsaVerify, importAesKey } from './crypto.js';
import { RelayProtocolError } from './errors.js';
import { encodeHello, header, parseReply } from './messages.js';
import {
  Transcript, agentIdFor, checkSelectedVersion, derivePhaseKeys, deriveTrafficKeys,
  finishedMac, nonceFor, shareIdFor, signatureMessage, validateVersions,
} from './schedule.js';

const textEncoder = new TextEncoder();

export function parseShareLink(text) {
  if (typeof text !== 'string' || !text) throw new TypeError('invalid share link');
  const fragment = text.includes('#') ? text.slice(text.indexOf('#') + 1) : text;
  const fields = new Map();
  for (const part of fragment.split('&')) {
    const at = part.indexOf('=');
    const key = at < 0 ? null : part.slice(0, at);
    if (key === null || fields.has(key)) throw new TypeError('invalid share link');
    fields.set(key, part.slice(at + 1));
  }
  const version = fields.get('v');
  if (!fields.has('a') || !fields.has('s') || !/^[0-9]{1,3}$/.test(version ?? '')) {
    throw new TypeError('invalid share link');
  }
  return Object.freeze({
    version: Number(version),
    agentId: b64urlDecode(fields.get('a'), ID_SIZE),
    secret: b64urlDecode(fields.get('s'), SHARE_SECRET_SIZE),
  });
}

export function formatShareFragment(agentId, secret) {
  return `v=${LINK_VERSION}&a=${b64urlEncode(agentId)}&s=${b64urlEncode(secret)}`;
}

export class SharePasscodeRequired extends RelayProtocolError {
  constructor({ canChat = false } = {}) {
    super(ErrorCode.SHARE_PASSCODE_REQUIRED, 'share passcode required');
    this.name = 'SharePasscodeRequired';
    this.canChat = Boolean(canChat);
  }
}

function encodeOptionalText(value, maxBytes, label) {
  if (value === null || value === undefined || value === '') return new Uint8Array(0);
  if (typeof value !== 'string') throw new TypeError(`invalid ${label}`);
  for (let i = 0; i < value.length; i++) {
    const c = value.charCodeAt(i);
    if (c < 0x20 || (c >= 0x7f && c <= 0x9f)) throw new TypeError(`control character in ${label}`);
  }
  const raw = textEncoder.encode(value);
  if (raw.length > maxBytes) throw new TypeError(`${label} too long`);
  return raw;
}

const fail = (detail) => new RelayProtocolError(ErrorCode.HANDSHAKE_FAILED, detail);

export class GuestShareAuth {
  #link; #randomness; #passcodeBytes; #nicknameBytes; #versions;
  #state = 'start'; #ephemeral = null; #hello = null;

  constructor(link, randomness, { passcode = '', nickname = '', versions = SUPPORTED_VERSIONS } = {}) {
    if (link.version !== LINK_VERSION) {
      throw new RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unknown share link version');
    }
    this.#link = link;
    this.#randomness = randomness;
    this.#passcodeBytes = encodeOptionalText(passcode, MAX_SHARE_PASSCODE_BYTES, 'passcode');
    this.#nicknameBytes = encodeOptionalText(nickname, MAX_NAME_BYTES, 'nickname');
    this.#versions = validateVersions(versions);
    this.result = null;
  }

  async start() {
    if (this.#state !== 'start') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'share auth already started');
    this.#state = 'failed';
    this.#ephemeral = await this.#randomness.ephemeral();
    const nonce = this.#randomness.nonce();
    this.#hello = encodeHello(
      InnerType.SHARE_HELLO,
      this.#versions,
      this.#link.agentId,
      this.#ephemeral.publicRaw,
      nonce,
      await shareIdFor(this.#link.secret),
    );
    this.#state = 'hello';
    return this.#hello;
  }

  async receiveReply(data) {
    if (this.#state !== 'hello') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'share auth not awaiting reply');
    this.#state = 'failed';
    const reply = parseReply(data, InnerType.SHARE_REPLY);
    checkSelectedVersion(reply.version, this.#versions, reply.versions);
    const shared = await this.#ephemeral.exchange(reply.ephemeral);
    this.#ephemeral = null;
    const transcript = new Transcript(SHARE_CONTEXT);
    transcript.add(this.#hello, reply.prefix);
    const ikm = concat(shared, this.#link.secret);
    shared.fill(0);
    try {
      const keys = await derivePhaseKeys(ikm, 'share', await transcript.digest());
      const a2d = await importAesKey(keys.a2d.key);
      const d2a = await importAesKey(keys.d2a.key);
      const plaintext = await aesGcmOpen(a2d, nonceFor(keys.a2d.iv, 0), reply.ciphertext, reply.prefix, ErrorCode.HANDSHAKE_FAILED);
      const agentPublic = plaintext.slice(0, PUBLIC_KEY_SIZE);
      const flagsByte = plaintext.slice(PUBLIC_KEY_SIZE, PUBLIC_KEY_SIZE + 1);
      const signature = plaintext.slice(PUBLIC_KEY_SIZE + 1, PUBLIC_KEY_SIZE + 1 + SIGNATURE_SIZE);
      const finished = plaintext.slice(PUBLIC_KEY_SIZE + 1 + SIGNATURE_SIZE);
      if (finished.length !== FINISHED_SIZE) throw fail('share reply length mismatch');
      if (!constantTimeEqual(await agentIdFor(agentPublic), this.#link.agentId)) {
        throw fail('agent key does not match the share link');
      }
      transcript.add(agentPublic, flagsByte);
      if (!await ecdsaVerify(agentPublic, signature, signatureMessage('share agent-sig', await transcript.digest()))) {
        throw fail('agent signature invalid');
      }
      transcript.add(signature);
      if (!constantTimeEqual(finished, await finishedMac(keys.finishedAgent, await transcript.digest()))) {
        throw fail('agent finished mismatch');
      }
      transcript.add(finished);
      const flags = flagsByte[0];
      const passcodeRequired = Boolean(flags & SHARE_FLAG_PASSCODE);
      const canChat = Boolean(flags & SHARE_FLAG_CHAT);
      if (passcodeRequired && this.#passcodeBytes.length === 0) {
        throw new SharePasscodeRequired({ canChat });
      }
      transcript.add(this.#passcodeBytes, this.#nicknameBytes);
      const guestFinished = await finishedMac(keys.finishedDevice, await transcript.digest());
      transcript.add(guestFinished);
      const trafficKeys = await deriveTrafficKeys(ikm, await transcript.digest());
      const aad = header(reply.version, InnerType.SHARE_AUTH);
      const body = concat(
        u8(this.#passcodeBytes.length), this.#passcodeBytes,
        u8(this.#nicknameBytes.length), this.#nicknameBytes,
        guestFinished,
      );
      const sealed = await aesGcmSeal(d2a, nonceFor(keys.d2a.iv, 0), body, aad);
      this.result = {
        version: reply.version,
        keys: trafficKeys,
        canChat,
        passcodeRequired,
      };
      this.#state = 'done';
      return concat(aad, sealed);
    } finally {
      ikm.fill(0);
    }
  }
}
