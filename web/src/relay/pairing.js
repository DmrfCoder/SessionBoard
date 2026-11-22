// First-contact pairing (mirrors tatai/remote/pairing.py). The device side is what the pairing page uses;
// the agent side exists for test vectors and in-process tests.

import {
  ErrorCode, FINISHED_SIZE, ID_SIZE, InnerType, LINK_VERSION, MAX_CONFIRMATION_TIMEOUT_SECONDS, PAIRING_CONTEXT,
  PAIRING_SECRET_SIZE, PUBLIC_KEY_SIZE, SIGNATURE_SIZE, SUPPORTED_VERSIONS,
} from './constants.js';
import { Reader, b64urlDecode, b64urlEncode, concat, decodeName, nameField, readName, u16 } from './bytes.js';
import { aesGcmOpen, aesGcmSeal, constantTimeEqual, ecdsaVerify, importAesKey, importPublicKey } from './crypto.js';
import { RelayProtocolError } from './errors.js';
import { encodeHello, encodeReplyPrefix, header, parseHello, parseReply, splitSealed } from './messages.js';
import {
  Transcript, agentIdFor, checkSelectedVersion, derivePhaseKeys, deviceIdFor, finishedMac, nonceFor, pairingIdFor,
  selectVersion, signatureMessage, validateVersions, verificationCode,
} from './schedule.js';

// Fixed AES-GCM sequence numbers under the pairing keys, one per message type.
const A2D_REPLY = 0;
const A2D_WAIT = 1;
const A2D_DONE = 2;
const D2A_AUTH = 0;

function checkTimeout(seconds) {
  if (!Number.isInteger(seconds) || seconds < 1 || seconds > MAX_CONFIRMATION_TIMEOUT_SECONDS) {
    throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'confirmation timeout out of range');
  }
  return seconds;
}

// Parse the QR link (full URL or just the fragment). Throws TypeError on anything malformed.
export function parsePairingLink(text) {
  const fragment = text.includes('#') ? text.slice(text.indexOf('#') + 1) : text;
  const fields = new Map();
  for (const part of fragment.split('&')) {
    const at = part.indexOf('=');
    const key = at < 0 ? null : part.slice(0, at);
    if (key === null || fields.has(key)) throw new TypeError('invalid pairing link');
    fields.set(key, part.slice(at + 1));
  }
  const version = fields.get('v');
  if (!fields.has('a') || !fields.has('s') || !/^[0-9]{1,3}$/.test(version ?? '')) throw new TypeError('invalid pairing link');
  return Object.freeze({
    version: Number(version),
    agentId: b64urlDecode(fields.get('a'), ID_SIZE),
    secret: b64urlDecode(fields.get('s'), PAIRING_SECRET_SIZE),
  });
}

export function formatPairingFragment(agentId, secret) {
  return `v=${LINK_VERSION}&a=${b64urlEncode(agentId)}&s=${b64urlEncode(secret)}`;
}

const fail = (detail) => new RelayProtocolError(ErrorCode.PAIRING_FAILED, detail);

// Agent side of one attempt. `offer` is { secret, pairingId }.
export class AgentPairing {
  #identity; #offer; #randomness; #versions; #state = 'start'; #transcript; #keys; #a2d; #d2a; #ikm;

  constructor(identity, offer, randomness, versions = SUPPORTED_VERSIONS) {
    this.#identity = identity;
    this.#offer = offer;
    this.#randomness = randomness;
    this.#versions = validateVersions(versions);
  }

  async receiveHello(data) {
    if (this.#state !== 'start') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing already started');
    this.#state = 'failed';
    const hello = parseHello(data, InnerType.PAIR_HELLO);
    this.version = selectVersion(hello.versions, this.#versions);
    if (!constantTimeEqual(hello.agentId, await agentIdFor(this.#identity.publicRaw))
        || !constantTimeEqual(hello.pairingId, this.#offer.pairingId)) {
      throw new RelayProtocolError(ErrorCode.PAIRING_INVALID, 'unknown pairing');
    }
    const ephemeral = await this.#randomness.ephemeral();
    const nonce = this.#randomness.nonce();
    const prefix = encodeReplyPrefix(InnerType.PAIR_REPLY, this.version, this.#versions, ephemeral.publicRaw, nonce);
    const shared = await ephemeral.exchange(hello.ephemeral);
    this.#transcript = new Transcript(PAIRING_CONTEXT);
    this.#transcript.add(data, prefix);
    this.#ikm = concat(shared, this.#offer.secret);
    this.#keys = await derivePhaseKeys(this.#ikm, 'pair', await this.#transcript.digest());
    this.#a2d = await importAesKey(this.#keys.a2d.key);
    this.#d2a = await importAesKey(this.#keys.d2a.key);
    this.#transcript.add(this.#identity.publicRaw);
    const signature = await this.#identity.sign(signatureMessage('pair agent-sig', await this.#transcript.digest()));
    this.#transcript.add(signature);
    const finished = await finishedMac(this.#keys.finishedAgent, await this.#transcript.digest());
    this.#transcript.add(finished);
    const sealed = await aesGcmSeal(this.#a2d, nonceFor(this.#keys.a2d.iv, A2D_REPLY), concat(this.#identity.publicRaw, signature, finished), prefix);
    this.#state = 'replied';
    return concat(prefix, sealed);
  }

  async receiveAuth(data) {
    if (this.#state !== 'replied') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not awaiting auth');
    this.#state = 'failed';
    const [aad, ciphertext] = splitSealed(data, InnerType.PAIR_AUTH, this.version);
    const plaintext = await aesGcmOpen(this.#d2a, nonceFor(this.#keys.d2a.iv, D2A_AUTH), ciphertext, aad, ErrorCode.PAIRING_FAILED);
    const reader = new Reader(plaintext);
    const devicePublic = reader.take(PUBLIC_KEY_SIZE);
    await importPublicKey(devicePublic, 'ecdsa');
    const nameBytes = reader.take(reader.u8());
    const name = decodeName(nameBytes);
    const signature = reader.take(SIGNATURE_SIZE);
    const finished = reader.take(FINISHED_SIZE);
    reader.end();
    this.#transcript.add(devicePublic, nameBytes);
    if (!await ecdsaVerify(devicePublic, signature, signatureMessage('pair device-sig', await this.#transcript.digest()))) {
      throw fail('device signature invalid');
    }
    this.#transcript.add(signature);
    if (!constantTimeEqual(finished, await finishedMac(this.#keys.finishedDevice, await this.#transcript.digest()))) {
      throw fail('device finished mismatch');
    }
    this.#transcript.add(finished);
    const code = await verificationCode(this.#ikm, await this.#transcript.digest());
    this.#state = 'authenticated';
    return { publicRaw: devicePublic, deviceId: await deviceIdFor(devicePublic), name, verificationCode: code };
  }

  get authenticated() {
    return this.#state === 'authenticated' || this.#state === 'waiting';
  }

  // PAIR_WAIT: the device's proof was accepted; its user now has `timeoutSeconds` to confirm on the computer.
  async wait(timeoutSeconds) {
    if (this.#state !== 'authenticated') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not authenticated');
    checkTimeout(timeoutSeconds);
    this.#state = 'waiting';
    const aad = header(this.version, InnerType.PAIR_WAIT);
    return concat(aad, await aesGcmSeal(this.#a2d, nonceFor(this.#keys.a2d.iv, A2D_WAIT), u16(timeoutSeconds), aad));
  }

  async done(status, agentName) {
    if (!this.authenticated) throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not authenticated');
    this.#state = 'done';
    const aad = header(this.version, InnerType.PAIR_DONE);
    const sealed = await aesGcmSeal(this.#a2d, nonceFor(this.#keys.a2d.iv, A2D_DONE), concat(u16(status), nameField(agentName)), aad);
    return concat(aad, sealed);
  }
}

// Device side: start() -> PAIR_HELLO, receiveReply() -> PAIR_AUTH (then `verificationCode` is known),
// receiveWait() for an optional PAIR_WAIT, receiveDone() -> result.
export class DevicePairing {
  #link; #identity; #nameField; #randomness; #versions; #state = 'start'; #ephemeral; #hello; #keys; #a2d; #agentPublic;

  constructor(link, identity, deviceName, randomness, versions = SUPPORTED_VERSIONS) {
    if (link.version !== LINK_VERSION) throw new RelayProtocolError(ErrorCode.UNSUPPORTED_VERSION, 'unknown pairing link version');
    this.#link = link;
    this.#identity = identity;
    this.#nameField = nameField(deviceName);
    this.#randomness = randomness;
    this.#versions = validateVersions(versions);
  }

  async start() {
    if (this.#state !== 'start') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing already started');
    this.#state = 'failed';
    this.#ephemeral = await this.#randomness.ephemeral();
    const nonce = this.#randomness.nonce();
    this.#hello = encodeHello(InnerType.PAIR_HELLO, this.#versions, this.#link.agentId, this.#ephemeral.publicRaw, nonce,
      await pairingIdFor(this.#link.secret));
    this.#state = 'hello';
    return this.#hello;
  }

  async receiveReply(data) {
    if (this.#state !== 'hello') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not awaiting reply');
    this.#state = 'failed';
    const reply = parseReply(data, InnerType.PAIR_REPLY);
    checkSelectedVersion(reply.version, this.#versions, reply.versions);
    this.version = reply.version;
    const shared = await this.#ephemeral.exchange(reply.ephemeral);
    this.#ephemeral = null;
    const transcript = new Transcript(PAIRING_CONTEXT);
    transcript.add(this.#hello, reply.prefix);
    const ikm = concat(shared, this.#link.secret);
    shared.fill(0);
    const keys = await derivePhaseKeys(ikm, 'pair', await transcript.digest());
    this.#a2d = await importAesKey(keys.a2d.key);
    const d2a = await importAesKey(keys.d2a.key);
    const plaintext = await aesGcmOpen(this.#a2d, nonceFor(keys.a2d.iv, A2D_REPLY), reply.ciphertext, reply.prefix, ErrorCode.PAIRING_FAILED);
    const agentPublic = plaintext.slice(0, PUBLIC_KEY_SIZE);
    const signature = plaintext.slice(PUBLIC_KEY_SIZE, PUBLIC_KEY_SIZE + SIGNATURE_SIZE);
    const finished = plaintext.slice(PUBLIC_KEY_SIZE + SIGNATURE_SIZE);
    if (!constantTimeEqual(await agentIdFor(agentPublic), this.#link.agentId)) throw fail('agent key does not match the QR code');
    transcript.add(agentPublic);
    if (!await ecdsaVerify(agentPublic, signature, signatureMessage('pair agent-sig', await transcript.digest()))) {
      throw fail('agent signature invalid');
    }
    transcript.add(signature);
    if (!constantTimeEqual(finished, await finishedMac(keys.finishedAgent, await transcript.digest()))) throw fail('agent finished mismatch');
    transcript.add(finished, this.#identity.publicRaw, this.#nameField.slice(1));
    const deviceSignature = await this.#identity.sign(signatureMessage('pair device-sig', await transcript.digest()));
    transcript.add(deviceSignature);
    const deviceFinished = await finishedMac(keys.finishedDevice, await transcript.digest());
    transcript.add(deviceFinished);
    this.verificationCode = await verificationCode(ikm, await transcript.digest());
    ikm.fill(0);
    const aad = header(this.version, InnerType.PAIR_AUTH);
    const sealed = await aesGcmSeal(d2a, nonceFor(keys.d2a.iv, D2A_AUTH), concat(this.#identity.publicRaw, this.#nameField, deviceSignature, deviceFinished), aad);
    this.#keys = keys;
    this.#agentPublic = agentPublic;
    this.#state = 'authenticated';
    return concat(aad, sealed);
  }

  // PAIR_WAIT: the computer verified this device and asks its user to confirm; resolves to the timeout in seconds.
  async receiveWait(data) {
    if (this.#state !== 'authenticated') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not awaiting confirmation');
    this.#state = 'failed';
    const [aad, ciphertext] = splitSealed(data, InnerType.PAIR_WAIT, this.version);
    const reader = new Reader(await aesGcmOpen(this.#a2d, nonceFor(this.#keys.a2d.iv, A2D_WAIT), ciphertext, aad, ErrorCode.PAIRING_FAILED));
    const timeout = checkTimeout(reader.u16());
    reader.end();
    this.#state = 'waiting';
    return timeout;
  }

  async receiveDone(data) {
    if (this.#state !== 'authenticated' && this.#state !== 'waiting') {
      throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'pairing not awaiting done');
    }
    this.#state = 'failed';
    const [aad, ciphertext] = splitSealed(data, InnerType.PAIR_DONE, this.version);
    const plaintext = await aesGcmOpen(this.#a2d, nonceFor(this.#keys.a2d.iv, A2D_DONE), ciphertext, aad, ErrorCode.PAIRING_FAILED);
    const reader = new Reader(plaintext);
    const status = reader.u16();
    const agentName = readName(reader);
    reader.end();
    this.#state = 'done';
    return { status, agentPublic: this.#agentPublic, agentId: this.#link.agentId, agentName };
  }
}
