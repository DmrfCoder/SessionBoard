// Per-connection session handshake (mirrors tatai/remote/handshake.py): HELLO -> HELLO_REPLY -> AUTH.
// Ephemeral ECDH gives forward secrecy; long-term ECDSA signatures and finished MACs authenticate both sides.

import { ErrorCode, HANDSHAKE_CONTEXT, InnerType, PUBLIC_KEY_SIZE, SIGNATURE_SIZE, SUPPORTED_VERSIONS, TAG_SIZE } from './constants.js';
import { concat, toBytes } from './bytes.js';
import { aesGcmOpen, aesGcmSeal, constantTimeEqual, ecdsaVerify, importAesKey, importPublicKey } from './crypto.js';
import { RelayProtocolError } from './errors.js';
import { AUTH_PLAINTEXT, encodeHello, encodeReplyPrefix, header, parseHello, parseReply, splitSealed } from './messages.js';
import {
  Transcript, agentIdFor, checkSelectedVersion, derivePhaseKeys, deriveTrafficKeys, deviceIdFor, finishedMac, nonceFor,
  selectVersion, signatureMessage, validateVersions,
} from './schedule.js';

const fail = (detail) => new RelayProtocolError(ErrorCode.HANDSHAKE_FAILED, detail);

export class AgentHandshake {
  #identity; #randomness; #versions; #state = 'start'; #shared; #transcript; #keys;

  constructor(identity, randomness, versions = SUPPORTED_VERSIONS) {
    this.#identity = identity;
    this.#randomness = randomness;
    this.#versions = validateVersions(versions);
  }

  async receiveHello(data) {
    if (this.#state !== 'start') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'handshake already started');
    this.#state = 'failed';
    const hello = parseHello(data, InnerType.HELLO);
    this.version = selectVersion(hello.versions, this.#versions);
    if (!constantTimeEqual(hello.agentId, await agentIdFor(this.#identity.publicRaw))) throw fail('hello addressed to another agent');
    const ephemeral = await this.#randomness.ephemeral();
    const nonce = this.#randomness.nonce();
    const prefix = encodeReplyPrefix(InnerType.HELLO_REPLY, this.version, this.#versions, ephemeral.publicRaw, nonce);
    this.#shared = await ephemeral.exchange(hello.ephemeral);
    this.#transcript = new Transcript(HANDSHAKE_CONTEXT);
    this.#transcript.add(data, prefix);
    this.#keys = await derivePhaseKeys(this.#shared, 'hs', await this.#transcript.digest());
    this.#transcript.add(this.#identity.publicRaw);
    const signature = await this.#identity.sign(signatureMessage('hs agent-sig', await this.#transcript.digest()));
    this.#transcript.add(signature);
    const finished = await finishedMac(this.#keys.finishedAgent, await this.#transcript.digest());
    this.#transcript.add(finished);
    const sealed = await aesGcmSeal(await importAesKey(this.#keys.a2d.key), nonceFor(this.#keys.a2d.iv, 0), concat(signature, finished), prefix);
    this.#state = 'replied';
    return concat(prefix, sealed);
  }

  async receiveAuth(data) {
    if (this.#state !== 'replied') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'handshake not awaiting auth');
    this.#state = 'failed';
    const [aad, ciphertext] = splitSealed(data, InnerType.AUTH, this.version);
    if (ciphertext.length !== AUTH_PLAINTEXT + TAG_SIZE) throw new RelayProtocolError(ErrorCode.PROTOCOL_ERROR, 'auth length');
    const plaintext = await aesGcmOpen(await importAesKey(this.#keys.d2a.key), nonceFor(this.#keys.d2a.iv, 0), ciphertext, aad, ErrorCode.HANDSHAKE_FAILED);
    const devicePublic = plaintext.slice(0, PUBLIC_KEY_SIZE);
    const signature = plaintext.slice(PUBLIC_KEY_SIZE, PUBLIC_KEY_SIZE + SIGNATURE_SIZE);
    const finished = plaintext.slice(PUBLIC_KEY_SIZE + SIGNATURE_SIZE);
    await importPublicKey(devicePublic, 'ecdsa');
    this.#transcript.add(devicePublic);
    if (!await ecdsaVerify(devicePublic, signature, signatureMessage('hs device-sig', await this.#transcript.digest()))) {
      throw fail('device signature invalid');
    }
    this.#transcript.add(signature);
    if (!constantTimeEqual(finished, await finishedMac(this.#keys.finishedDevice, await this.#transcript.digest()))) {
      throw fail('device finished mismatch');
    }
    this.#transcript.add(finished);
    const keys = await deriveTrafficKeys(this.#shared, await this.#transcript.digest());
    this.#shared.fill(0);
    this.#state = 'done';
    return { version: this.version, keys, devicePublic, deviceId: await deviceIdFor(devicePublic) };
  }
}

export class DeviceHandshake {
  #agentId; #agentPublic; #identity; #randomness; #versions; #state = 'start'; #ephemeral; #hello;

  // Use DeviceHandshake.create(); the constructor cannot check agentId asynchronously.
  constructor(agentId, agentPublic, identity, randomness, versions = SUPPORTED_VERSIONS) {
    this.#agentId = toBytes(agentId).slice();
    this.#agentPublic = toBytes(agentPublic).slice();
    this.#identity = identity;
    this.#randomness = randomness;
    this.#versions = validateVersions(versions);
  }

  static async create(agentId, agentPublic, identity, randomness, versions = SUPPORTED_VERSIONS) {
    if (!constantTimeEqual(await agentIdFor(agentPublic), agentId)) throw new TypeError('agent public key does not match agent_id');
    return new DeviceHandshake(agentId, agentPublic, identity, randomness, versions);
  }

  async start() {
    if (this.#state !== 'start') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'handshake already started');
    this.#state = 'failed';
    this.#ephemeral = await this.#randomness.ephemeral();
    const nonce = this.#randomness.nonce();
    this.#hello = encodeHello(InnerType.HELLO, this.#versions, this.#agentId, this.#ephemeral.publicRaw, nonce);
    this.#state = 'hello';
    return this.#hello;
  }

  // Verify the agent and return AUTH; the traffic keys are then in `result`.
  async receiveReply(data) {
    if (this.#state !== 'hello') throw new RelayProtocolError(ErrorCode.UNEXPECTED_MESSAGE, 'handshake not awaiting reply');
    this.#state = 'failed';
    const reply = parseReply(data, InnerType.HELLO_REPLY);
    checkSelectedVersion(reply.version, this.#versions, reply.versions);
    const shared = await this.#ephemeral.exchange(reply.ephemeral);
    this.#ephemeral = null;
    const transcript = new Transcript(HANDSHAKE_CONTEXT);
    transcript.add(this.#hello, reply.prefix);
    const keys = await derivePhaseKeys(shared, 'hs', await transcript.digest());
    const plaintext = await aesGcmOpen(await importAesKey(keys.a2d.key), nonceFor(keys.a2d.iv, 0), reply.ciphertext, reply.prefix, ErrorCode.HANDSHAKE_FAILED);
    const signature = plaintext.slice(0, SIGNATURE_SIZE);
    const finished = plaintext.slice(SIGNATURE_SIZE);
    transcript.add(this.#agentPublic);
    if (!await ecdsaVerify(this.#agentPublic, signature, signatureMessage('hs agent-sig', await transcript.digest()))) {
      throw fail('agent signature invalid');
    }
    transcript.add(signature);
    if (!constantTimeEqual(finished, await finishedMac(keys.finishedAgent, await transcript.digest()))) throw fail('agent finished mismatch');
    transcript.add(finished, this.#identity.publicRaw);
    const deviceSignature = await this.#identity.sign(signatureMessage('hs device-sig', await transcript.digest()));
    transcript.add(deviceSignature);
    const deviceFinished = await finishedMac(keys.finishedDevice, await transcript.digest());
    transcript.add(deviceFinished);
    const aad = header(reply.version, InnerType.AUTH);
    const sealed = await aesGcmSeal(await importAesKey(keys.d2a.key), nonceFor(keys.d2a.iv, 0), concat(this.#identity.publicRaw, deviceSignature, deviceFinished), aad);
    this.result = {
      version: reply.version,
      keys: await deriveTrafficKeys(shared, await transcript.digest()),
      devicePublic: this.#identity.publicRaw,
      deviceId: await deviceIdFor(this.#identity.publicRaw),
    };
    shared.fill(0);
    this.#state = 'done';
    return concat(aad, sealed);
  }
}
