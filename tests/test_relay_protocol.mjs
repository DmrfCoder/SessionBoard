// Relay protocol, browser side (web/src/relay): shared v1 vectors, unit tests, and an end-to-end interop test
// in which this JS device talks to the Python agent (tests/relay_interop_agent.py) through a byte-forwarding
// fake relay. Run: node --test tests/test_relay_protocol.mjs
// The interop test needs a Python with `cryptography` (TATAI_TEST_PYTHON, else .venv/bin/python); without
// one it is skipped.

import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import * as R from '../web/src/relay/index.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const V = JSON.parse(readFileSync(path.join(ROOT, 'tests/vectors/relay_v1.json'), 'utf8'));
const { ErrorCode, EnvelopeType, InnerType, MuxType, fromHex: hex, toHex } = R;
const SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae';
const T0 = 1000;
const text = (bytes) => new TextDecoder().decode(bytes);
const utf8 = (value) => new TextEncoder().encode(value);

test('media limits preserve protocol versions and header contracts', () => {
  assert.equal(R.MAX_REQUEST_BODY, 64 * 1024 * 1024);
  assert.equal(R.MAX_RESPONSE_BODY, 64 * 1024 * 1024);
  assert.deepEqual(R.SUPPORTED_VERSIONS, [3, 2, 1]);
  assert.deepEqual(R.REQUEST_HEADERS_V1, ['accept', 'content-type', 'last-event-id']);
  assert.deepEqual(R.REQUEST_HEADERS_V2, [...R.REQUEST_HEADERS_V1, 'accept-encoding', 'if-none-match']);
  assert.deepEqual(R.RESPONSE_HEADERS_V1, ['cache-control', 'content-length', 'content-type', 'retry-after']);
  assert.deepEqual(R.RESPONSE_HEADERS_V2, [...R.RESPONSE_HEADERS_V1, 'content-encoding', 'etag']);
});

// ----- helpers ---------------------------------------------------------------------------------------------

// WebCrypto ECDSA is randomized, so vector signatures are replayed: each recorded signature must verify
// over the message this implementation reproduced, which proves every byte up to the signature matches.
function vectorIdentity(entry, signatures) {
  const publicRaw = hex(entry.public);
  const queue = signatures.map(hex);
  return {
    publicRaw,
    async sign(message) {
      const signature = queue.shift();
      assert.ok(signature, 'no recorded signature left');
      assert.ok(await R.ecdsaVerify(publicRaw, signature, message), 'recorded signature does not verify over the reproduced message');
      return signature;
    },
  };
}

const fixed = (nonce, keyEntry) => new R.FixedRandomness([hex(nonce)], [R.vectorKeyToJwk(keyEntry)]);

function vectorTrafficKeys() {
  const t = V.handshake.traffic;
  return { a2d: { key: hex(t.a2d_key), iv: hex(t.a2d_iv) }, d2a: { key: hex(t.d2a_key), iv: hex(t.d2a_iv) } };
}

const keysJson = (keys) => ({
  a2d_key: toHex(keys.a2d.key), a2d_iv: toHex(keys.a2d.iv), d2a_key: toHex(keys.d2a.key), d2a_iv: toHex(keys.d2a.iv),
  agent_finished_key: toHex(keys.finishedAgent), device_finished_key: toHex(keys.finishedDevice),
});

function encodeFrameFields(f) {
  switch (f.type) {
    case 'ACCEPT': return R.mux.encodeAccept(f.agent_name, f.max_streams, f.heartbeat, f.agent_time_ms);
    case 'CLOSE': return R.mux.encodeClose(f.code);
    case 'PING': return R.mux.encodePing(hex(f.payload));
    case 'PONG': return R.mux.encodePong(hex(f.payload));
    case 'WINDOW': return R.mux.encodeWindow(f.stream_id, f.increment);
    case 'REQUEST': return R.mux.encodeRequest(f.stream_id, f.method, f.path, f.headers, f.body_length);
    case 'RESPONSE': return R.mux.encodeResponse(f.stream_id, f.status, f.headers, f.end_stream);
    case 'DATA': return R.mux.encodeData(f.stream_id, hex(f.data), f.end_stream);
    case 'CANCEL': return R.mux.encodeCancel(f.stream_id, f.code);
    default: throw new Error(`unknown frame ${f.type}`);
  }
}

function encodeEnvelopeFields(type, f) {
  const E = R.envelope;
  switch (type) {
    case 'CHALLENGE': return E.encodeChallenge(hex(f.nonce));
    case 'AGENT_AUTH': return E.encodeAgentAuth(hex(f.agent_public), hex(f.signature));
    case 'AGENT_READY': return E.encodeAgentReady(hex(f.agent_id), f.max_clients, f.max_devices, f.max_envelope, f.daily_quota_mib);
    case 'CONN_OPEN': case 'CONN_READY': case 'CONN_CLOSE': case 'CONN_CLOSED': return E.encodeConn(EnvelopeType[type], f.conn_id, f.code ?? null);
    case 'DATA': return E.encodeData(f.conn_id, hex(f.payload));
    case 'CLIENT_OPEN': return E.encodeClientOpen(hex(f.agent_id));
    case 'CLIENT_OPENED': return E.encodeClientOpened();
    case 'CLIENT_DATA': return E.encodeClientData(hex(f.payload));
    case 'PING': case 'PONG': return E.encodePing(EnvelopeType[type], hex(f.payload));
    case 'ERROR': return E.encodeError(f.code);
    default: throw new Error(`unknown envelope ${type}`);
  }
}

async function rejectsWith(promise, code) {
  await assert.rejects(promise, (err) => {
    assert.equal(err.code, code, `expected ${R.ERROR_NAMES[code]}, got ${err.message}`);
    return true;
  });
}

// In-process JS agent and device (no relay) for the unit tests.
async function jsPair({ secret = R.randomBytes(16), linkSecret = secret, agent = null } = {}) {
  const agentIdentity = agent ?? await R.importIdentityJwk(await randomJwk());
  const agentId = await R.agentIdFor(agentIdentity.publicRaw);
  const device = await R.generateIdentity();
  const link = R.parsePairingLink(`https://relay.test/pair#${R.formatPairingFragment(agentId, linkSecret)}`);
  const devicePairing = new R.DevicePairing(link, device, '单元测试', R.systemRandomness);
  const agentPairing = new R.AgentPairing(agentIdentity, { secret, pairingId: await R.pairingIdFor(secret) }, R.systemRandomness);
  return { agentIdentity, agentId, device, devicePairing, agentPairing };
}

async function randomJwk() {
  const pair = await crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, true, ['sign', 'verify']);
  return crypto.subtle.exportKey('jwk', pair.privateKey);
}

async function jsHandshake({ versions = R.SUPPORTED_VERSIONS, agentVersions = R.SUPPORTED_VERSIONS, mitm = {} } = {}) {
  const agentIdentity = await R.importIdentityJwk(await randomJwk());
  const device = await R.generateIdentity();
  const agentId = await R.agentIdFor(agentIdentity.publicRaw);
  const deviceHs = await R.DeviceHandshake.create(agentId, agentIdentity.publicRaw, device, R.systemRandomness, versions);
  const agentHs = new R.AgentHandshake(agentIdentity, R.systemRandomness, agentVersions);
  const pass = (name, bytes) => (mitm[name] ? mitm[name](bytes) : bytes);
  const reply = pass('reply', await agentHs.receiveHello(pass('hello', await deviceHs.start())));
  const auth = pass('auth', await deviceHs.receiveReply(reply));
  const result = await agentHs.receiveAuth(auth);
  return { agentHs, deviceHs, result, device };
}

async function jsSessions(options = {}) {
  const { deviceHs, result } = await jsHandshake();
  const agent = await R.SecureSession.create('agent', result.keys, result.version, T0, options);
  const device = await R.SecureSession.create('device', deviceHs.result.keys, deviceHs.result.version, T0, options);
  agent.accept('MacBook Pro', T0 * 1000);
  for (const record of await agent.drain()) await device.receive(record, T0);
  return { agent, device };
}

async function transfer(sender, receiver, now = T0) {
  const events = [];
  for (const record of await sender.drain()) events.push(...await receiver.receive(record, now));
  return events;
}

// ----- vectors ---------------------------------------------------------------------------------------------

test('vectors: identifiers, pairing link and pairing id', async () => {
  const agentPublic = hex(V.keys.agent_identity.public);
  assert.equal(toHex(await R.agentIdFor(agentPublic)), V.ids.agent_id);
  assert.equal(toHex(await R.deviceIdFor(hex(V.keys.device_identity.public))), V.ids.device_id);
  assert.equal(R.b64urlEncode(hex(V.ids.agent_id)), V.ids.agent_id_b64url);
  const link = R.parsePairingLink(V.ids.pairing_url);
  assert.equal(toHex(link.secret), V.inputs.pairing_secret);
  assert.equal(`${V.inputs.relay_origin}/pair#${R.formatPairingFragment(link.agentId, link.secret)}`, V.ids.pairing_url);
  assert.equal(toHex(await R.pairingIdFor(link.secret)), V.ids.pairing_id);
});

test('vectors: pairing messages and intermediates reproduce byte for byte', async () => {
  const P = V.pairing;
  const link = R.parsePairingLink(V.ids.pairing_url);
  const agentIdentity = vectorIdentity(V.keys.agent_identity, [P.agent_signature]);
  const deviceIdentity = vectorIdentity(V.keys.device_identity, [P.device_signature]);
  const device = new R.DevicePairing(link, deviceIdentity, V.inputs.device_name,
    fixed(V.inputs.pairing_device_nonce, V.keys.pairing_device_ephemeral), [1]);
  const agent = new R.AgentPairing(agentIdentity, { secret: link.secret, pairingId: await R.pairingIdFor(link.secret) },
    fixed(V.inputs.pairing_agent_nonce, V.keys.pairing_agent_ephemeral), [1]);
  const hello = await device.start();
  assert.equal(toHex(hello), P.messages.pair_hello);
  const reply = await agent.receiveHello(hello);
  assert.equal(toHex(reply), P.messages.pair_reply);
  const auth = await device.receiveReply(reply);
  assert.equal(toHex(auth), P.messages.pair_auth);
  const paired = await agent.receiveAuth(auth);
  assert.equal(toHex(paired.deviceId), V.ids.device_id);
  assert.equal(paired.name, V.inputs.device_name);
  assert.equal(paired.verificationCode, P.verification_code.code);
  assert.equal(device.verificationCode, P.verification_code.code);
  const wait = await agent.wait(P.confirmation_timeout);
  assert.equal(toHex(wait), P.messages.pair_wait);
  assert.equal(await device.receiveWait(wait), P.confirmation_timeout);
  const done = await agent.done(ErrorCode.OK, V.inputs.agent_name);
  assert.equal(toHex(done), P.messages.pair_done);
  const result = await device.receiveDone(done);
  assert.deepEqual([result.status, result.agentName, toHex(result.agentPublic)], [0, V.inputs.agent_name, V.keys.agent_identity.public]);

  const parsed = R.parseReply(reply, InnerType.PAIR_REPLY);
  const ephemeral = await fixed(V.inputs.pairing_device_nonce, V.keys.pairing_device_ephemeral).ephemeral();
  const shared = await ephemeral.exchange(parsed.ephemeral);
  assert.equal(toHex(shared), P.ecdh_shared);
  const transcript = new R.Transcript(R.PAIRING_CONTEXT);
  transcript.add(hello, parsed.prefix);
  const thKeys = await transcript.digest();
  assert.equal(toHex(thKeys), P.th_keys);
  const keys = await R.derivePhaseKeys(R.concat(shared, link.secret), 'pair', thKeys);
  assert.deepEqual(keysJson(keys), P.keys);
  transcript.add(hex(V.keys.agent_identity.public));
  assert.equal(toHex(await transcript.digest()), P.th_agent_sig);
  transcript.add(hex(P.agent_signature));
  assert.equal(toHex(await transcript.digest()), P.th_agent_finished);
  assert.equal(toHex(await R.finishedMac(keys.finishedAgent, hex(P.th_agent_finished))), P.agent_finished);
  transcript.add(hex(P.agent_finished), hex(V.keys.device_identity.public), utf8(V.inputs.device_name));
  assert.equal(toHex(await transcript.digest()), P.th_device_sig);
  transcript.add(hex(P.device_signature));
  assert.equal(toHex(await transcript.digest()), P.th_device_finished);
  assert.equal(toHex(await R.finishedMac(keys.finishedDevice, hex(P.th_device_finished))), P.device_finished);
  transcript.add(hex(P.device_finished));
  assert.equal(toHex(await transcript.digest()), P.th_complete);
  const ikm = R.concat(shared, link.secret);
  assert.equal(toHex(await R.kdf(ikm, 'pair verification code', hex(P.th_complete), 8)), P.verification_code.kdf_output);
  assert.equal(await R.verificationCode(ikm, hex(P.th_complete)), P.verification_code.code);
  assert.equal(R.formatVerificationCode(P.verification_code.code), P.verification_code.display);
  for (const { code, display } of V.verification_code_formatting) assert.equal(R.formatVerificationCode(code), display);
});

test('vectors: handshake messages, intermediates and traffic keys reproduce byte for byte', async () => {
  const H = V.handshake;
  const agentIdentity = vectorIdentity(V.keys.agent_identity, [H.agent_signature]);
  const deviceIdentity = vectorIdentity(V.keys.device_identity, [H.device_signature]);
  const device = await R.DeviceHandshake.create(hex(V.ids.agent_id), hex(V.keys.agent_identity.public), deviceIdentity,
    fixed(V.inputs.handshake_device_nonce, V.keys.handshake_device_ephemeral), [1]);
  const agent = new R.AgentHandshake(agentIdentity, fixed(V.inputs.handshake_agent_nonce, V.keys.handshake_agent_ephemeral), [1]);
  const hello = await device.start();
  assert.equal(toHex(hello), H.messages.hello);
  const reply = await agent.receiveHello(hello);
  assert.equal(toHex(reply), H.messages.hello_reply);
  const auth = await device.receiveReply(reply);
  assert.equal(toHex(auth), H.messages.auth);
  const result = await agent.receiveAuth(auth);
  assert.equal(toHex(result.deviceId), V.ids.device_id);
  for (const keys of [result.keys, device.result.keys]) {
    assert.deepEqual({ a2d_key: toHex(keys.a2d.key), a2d_iv: toHex(keys.a2d.iv), d2a_key: toHex(keys.d2a.key), d2a_iv: toHex(keys.d2a.iv) }, H.traffic);
  }

  const parsed = R.parseReply(reply, InnerType.HELLO_REPLY);
  const shared = await (await fixed(V.inputs.handshake_device_nonce, V.keys.handshake_device_ephemeral).ephemeral()).exchange(parsed.ephemeral);
  assert.equal(toHex(shared), H.ecdh_shared);
  const transcript = new R.Transcript(R.HANDSHAKE_CONTEXT);
  transcript.add(hello, parsed.prefix);
  assert.equal(toHex(await transcript.digest()), H.th_keys);
  assert.deepEqual(keysJson(await R.derivePhaseKeys(shared, 'hs', hex(H.th_keys))), H.keys);
  transcript.add(hex(V.keys.agent_identity.public));
  assert.equal(toHex(await transcript.digest()), H.th_agent_sig);
  transcript.add(hex(H.agent_signature));
  assert.equal(toHex(await transcript.digest()), H.th_agent_finished);
  transcript.add(hex(H.agent_finished), hex(V.keys.device_identity.public));
  assert.equal(toHex(await transcript.digest()), H.th_device_sig);
  transcript.add(hex(H.device_signature));
  assert.equal(toHex(await transcript.digest()), H.th_device_finished);
  transcript.add(hex(H.device_finished));
  assert.equal(toHex(await transcript.digest()), H.th_final);
  const traffic = await R.deriveTrafficKeys(shared, hex(H.th_final));
  assert.equal(toHex(traffic.d2a.iv), H.traffic.d2a_iv);
});

test('vectors: the scripted session reproduces every record', async () => {
  const now = V.inputs.now;
  const agent = await R.SecureSession.create('agent', vectorTrafficKeys(), 1, now);
  const device = await R.SecureSession.create('device', vectorTrafficKeys(), 1, now);
  const produced = [];
  async function deliver(sender, receiver, direction) {
    for (const record of await sender.drain()) {
      produced.push({ direction, record: toHex(record) });
      const events = await receiver.receive(record, now);
      assert.ok(!events.some((e) => e.type === 'closed' && !e.byPeer), 'scripted session stays open');
    }
  }
  const followup = utf8('{"prompt":"继续，并补充测试"}');
  agent.accept(V.inputs.agent_name, V.inputs.agent_time_ms);
  await deliver(agent, device, 'a2d');
  const stream = device.openRequest('POST', `/api/sessions/${SID}/followup`, [['accept', 'application/json'], ['content-type', 'application/json']], followup.length);
  device.sendData(stream, followup);
  await deliver(device, agent, 'd2a');
  agent.sendResponse(stream, 200, [['content-type', 'application/json; charset=utf-8']]);
  agent.sendData(stream, utf8('{"ok":true}'), true);
  await deliver(agent, device, 'a2d');
  const events = device.openRequest('GET', '/api/events', [['accept', 'text/event-stream']]);
  await deliver(device, agent, 'd2a');
  agent.sendResponse(events, 200, [['cache-control', 'no-store'], ['content-type', 'text/event-stream; charset=utf-8']]);
  agent.sendData(events, utf8('retry: 3000\ndata: 1800000000.7\n\n'));
  await deliver(agent, device, 'a2d');
  device.cancel(events);
  device.ping();
  await deliver(device, agent, 'd2a');
  await deliver(agent, device, 'a2d');
  agent.close(ErrorCode.SHUTDOWN);
  await deliver(agent, device, 'a2d');
  assert.deepEqual(produced, V.records.map(({ direction, record }) => ({ direction, record })));
});

test('vectors: records seal and open with the vector keys; frames re-encode from their fields', async () => {
  const sealers = { a2d: await R.RecordLayer.create('agent', vectorTrafficKeys(), 1), d2a: await R.RecordLayer.create('device', vectorTrafficKeys(), 1) };
  const openers = { a2d: await R.RecordLayer.create('device', vectorTrafficKeys(), 1), d2a: await R.RecordLayer.create('agent', vectorTrafficKeys(), 1) };
  for (const entry of V.records) {
    const plaintext = encodeFrameFields(entry.frame);
    assert.equal(toHex(plaintext), entry.plaintext, `${entry.direction} ${entry.seq} ${entry.frame.type}`);
    assert.equal(sealers[entry.direction].sendSeq, entry.seq);
    assert.equal(toHex(await sealers[entry.direction].seal(plaintext)), entry.record);
    assert.equal(toHex(await openers[entry.direction].open(hex(entry.record))), entry.plaintext);
    const frame = R.mux.parseFrame(plaintext);
    assert.equal(frame.type, MuxType[entry.frame.type]);
  }
  for (const entry of V.frames) {
    assert.equal(toHex(encodeFrameFields(entry.frame)), entry.encoded);
    assert.equal(R.mux.parseFrame(hex(entry.encoded)).streamId, entry.frame.stream_id);
  }
});

test('vectors: envelopes, relay authentication and alerts', async () => {
  for (const entry of V.envelopes) {
    assert.equal(toHex(encodeEnvelopeFields(entry.type, entry.fields)), entry.encoded, entry.type);
    assert.equal(R.envelope.parseEnvelope(hex(entry.encoded)).type, EnvelopeType[entry.type]);
  }
  const nonce = hex(V.inputs.relay_nonce);
  assert.equal(toHex(R.envelope.relayAuthMessage(V.inputs.relay_host, nonce, hex(V.ids.agent_id))), V.relay_auth.message);
  const identity = vectorIdentity(V.keys.agent_identity, [V.relay_auth.signature]);
  const auth = await R.envelope.signRelayAuth(identity, V.inputs.relay_host, nonce);
  assert.equal(toHex(auth), V.envelopes.find((e) => e.type === 'AGENT_AUTH').encoded);
  const parsed = R.envelope.parseEnvelope(auth);
  assert.equal(toHex(await R.envelope.verifyRelayAuth(V.inputs.relay_host, nonce, parsed.agentPublic, parsed.signature)), V.ids.agent_id);
  await rejectsWith(R.envelope.verifyRelayAuth('evil.example.cn', nonce, parsed.agentPublic, parsed.signature), ErrorCode.AGENT_AUTH_FAILED);
  for (const alert of V.alerts) assert.equal(toHex(R.encodeAlert(alert.code)), alert.encoded);
});

// ----- unit tests ------------------------------------------------------------------------------------------

test('device keys are non-extractable and peer keys are validated', async () => {
  const identity = await R.generateIdentity();
  assert.equal(identity.privateKey.extractable, false);
  await assert.rejects(crypto.subtle.exportKey('jwk', identity.privateKey));
  await assert.rejects(crypto.subtle.exportKey('pkcs8', identity.privateKey));
  const offCurve = identity.publicRaw.slice();
  offCurve[64] ^= 1;
  await rejectsWith(R.importPublicKey(offCurve, 'ecdsa'), ErrorCode.BAD_KEY);
  await rejectsWith(R.importPublicKey(offCurve, 'ecdh'), ErrorCode.BAD_KEY);
  await rejectsWith(R.importPublicKey(R.concat(Uint8Array.of(2), identity.publicRaw.slice(1, 33)), 'ecdsa'), ErrorCode.BAD_KEY);
  // The explicit curve-equation check does not depend on the browser's import validation.
  for (const entry of Object.values(V.keys)) assert.equal(R.isOnCurve(hex(entry.public)), true);
  assert.equal(R.isOnCurve(identity.publicRaw), true);
  assert.equal(R.isOnCurve(offCurve), false);
  const beyondField = new Uint8Array(65).fill(0xff);
  beyondField[0] = 4;
  assert.equal(R.isOnCurve(beyondField), false);
  assert.equal(await R.ecdsaVerify(identity.publicRaw, new Uint8Array(64), utf8('x')), false);
  assert.equal(R.constantTimeEqual(Uint8Array.of(1, 2), Uint8Array.of(1, 2)), true);
  assert.equal(R.constantTimeEqual(Uint8Array.of(1, 2), Uint8Array.of(1, 3)), false);
});

test('base64url, names and pairing links are strict', () => {
  for (const size of [0, 1, 2, 3, 16, 32]) {
    const bytes = R.randomBytes(size);
    assert.deepEqual(R.b64urlDecode(R.b64urlEncode(bytes)), bytes);
  }
  assert.throws(() => R.b64urlDecode('AB'));   // non-zero trailing bits: not canonical
  assert.throws(() => R.b64urlDecode('AA=='));
  assert.throws(() => R.encodeName('bad\nname'));
  assert.throws(() => R.encodeName('\ud800'));
  assert.throws(() => R.encodeName(''));
  assert.throws(() => R.encodeName('长'.repeat(33)));
  assert.equal(text(R.encodeName('张三的 iPhone')), '张三的 iPhone');
  const fragment = R.formatPairingFragment(R.randomBytes(32), R.randomBytes(16));
  assert.equal(R.parsePairingLink(`${fragment}&future=1`).version, 1);
  for (const bad of ['v=1&a=AAAA&s=BBBB', `${fragment}&v=1`, fragment.replace('v=1', 'v=x'), 'a=b']) {
    assert.throws(() => R.parsePairingLink(bad));
  }
});

test('pairing: happy path, wrong secret, and a substituted agent key', async () => {
  const happy = await jsPair();
  await rejectsWith(happy.agentPairing.done(ErrorCode.OK, 'Mac'), ErrorCode.UNEXPECTED_MESSAGE);
  const reply = await happy.agentPairing.receiveHello(await happy.devicePairing.start());
  const device = await happy.agentPairing.receiveAuth(await happy.devicePairing.receiveReply(reply));
  assert.deepEqual(device.deviceId, await R.deviceIdFor(happy.device.publicRaw));
  // Both screens show the same code, derived independently.
  assert.equal(device.verificationCode, happy.devicePairing.verificationCode);
  assert.match(R.formatVerificationCode(device.verificationCode), /^\d{3} \d{3}$/);
  await assert.rejects(happy.agentPairing.wait(0));
  assert.equal(await happy.devicePairing.receiveWait(await happy.agentPairing.wait(120)), 120);
  const result = await happy.devicePairing.receiveDone(await happy.agentPairing.done(ErrorCode.OK, 'Mac'));
  assert.equal(result.agentName, 'Mac');

  // A refusal after authentication is an encrypted PAIR_DONE carrying the reason.
  const refused = await jsPair();
  await refused.agentPairing.receiveAuth(await refused.devicePairing.receiveReply(await refused.agentPairing.receiveHello(await refused.devicePairing.start())));
  await refused.devicePairing.receiveWait(await refused.agentPairing.wait(120));
  assert.equal((await refused.devicePairing.receiveDone(await refused.agentPairing.done(ErrorCode.PAIRING_REJECTED, 'Mac'))).status, ErrorCode.PAIRING_REJECTED);

  // The code depends on the whole transcript and on the pairing secret.
  const ikm = R.concat(hex(V.pairing.ecdh_shared), hex(V.inputs.pairing_secret));
  const th = hex(V.pairing.th_complete);
  const tampered = th.slice();
  tampered[0] ^= 1;
  const codes = new Set([await R.verificationCode(ikm, th), await R.verificationCode(ikm, tampered), await R.verificationCode(R.concat(ikm.slice(0, 32), new Uint8Array(16)), th)]);
  assert.equal(codes.size, 3);

  const wrong = await jsPair({ linkSecret: R.randomBytes(16) });
  await rejectsWith(wrong.agentPairing.receiveHello(await wrong.devicePairing.start()), ErrorCode.PAIRING_INVALID);

  // A relay that knew the secret but not the agent's private key: the agent_id check catches the substituted key.
  const victim = await jsPair();
  const impostor = await R.importIdentityJwk(await randomJwk());
  const hello = await victim.devicePairing.start();
  const fake = new R.AgentPairing({ publicRaw: victim.agentIdentity.publicRaw, sign: impostor.sign }, { secret: R.randomBytes(16), pairingId: R.parseHello(hello, InnerType.PAIR_HELLO).pairingId }, R.systemRandomness);
  await rejectsWith(victim.devicePairing.receiveReply(await fake.receiveHello(hello)), ErrorCode.PAIRING_FAILED);
});

test('handshake: tampering, downgrade and bad keys are detected', async () => {
  const flip = (index) => (bytes) => { const copy = bytes.slice(); copy[index < 0 ? copy.length + index : index] ^= 1; return copy; };
  await rejectsWith(jsHandshake({ mitm: { hello: flip(-1) } }), ErrorCode.HANDSHAKE_FAILED);          // device nonce
  const flipReplyNonce = (bytes) => flip(R.parseReply(bytes, InnerType.HELLO_REPLY).prefix.length - 1)(bytes);
  await rejectsWith(jsHandshake({ mitm: { reply: flipReplyNonce } }), ErrorCode.HANDSHAKE_FAILED);
  await rejectsWith(jsHandshake({ mitm: { reply: flip(-1) } }), ErrorCode.HANDSHAKE_FAILED);         // ciphertext
  await rejectsWith(jsHandshake({ mitm: { auth: flip(10) } }), ErrorCode.HANDSHAKE_FAILED);
  const flipEphemeralTag = (bytes) => flip(3 + R.parseHello(bytes, InnerType.HELLO).versions.length + R.ID_SIZE)(bytes);
  await rejectsWith(jsHandshake({ mitm: { hello: flipEphemeralTag } }), ErrorCode.BAD_KEY);
  const strip = (bytes) => R.concat(bytes.slice(0, 2), Uint8Array.of(1, 1), bytes.slice(3 + R.parseHello(bytes, InnerType.HELLO).versions.length));
  await rejectsWith(jsHandshake({ mitm: { hello: strip } }), ErrorCode.UNSUPPORTED_VERSION);
  await rejectsWith(jsHandshake({ agentVersions: [1], mitm: { hello: strip } }), ErrorCode.HANDSHAKE_FAILED);
  await rejectsWith(jsHandshake({ versions: [99] }), ErrorCode.UNSUPPORTED_VERSION);
  assert.throws(() => R.checkSelectedVersion(1, [2, 1], [2, 1]), (err) => err.code === ErrorCode.UNSUPPORTED_VERSION);
});

test('handshake: peers prefer v3 and fall back to v2/v1 in both directions', async () => {
  assert.equal(R.PROTOCOL_VERSION, 1);
  assert.deepEqual(R.SUPPORTED_VERSIONS, [3, 2, 1]);
  for (const [options, version] of [[{}, 3], [{ versions: [2, 1] }, 2], [{ agentVersions: [2, 1] }, 2], [{ versions: [1] }, 1], [{ agentVersions: [1] }, 1]]) {
    const { result, deviceHs } = await jsHandshake(options);
    assert.equal(result.version, version);
    assert.equal(deviceHs.result.version, version);
  }
});

test('v2 headers are carried by secure sessions and rejected by the v1 codec', async () => {
  const requestHeaders = [['accept-encoding', 'gzip'], ['if-none-match', '"before"']];
  const responseHeaders = [['content-encoding', 'gzip'], ['etag', '"after"']];
  assert.equal(R.REQUEST_HEADERS, R.REQUEST_HEADERS_V1);
  assert.equal(R.RESPONSE_HEADERS, R.RESPONSE_HEADERS_V1);
  assert.throws(() => R.mux.encodeRequest(1, 'GET', '/api/summary', requestHeaders, 0), /header not allowed/);
  assert.throws(() => R.mux.encodeResponse(1, 200, responseHeaders, true), /header not allowed/);
  assert.throws(() => R.mux.parseFrame(R.mux.encodeRequest(1, 'GET', '/api/summary', requestHeaders, 0, 2)), /header not allowed/);
  assert.throws(() => R.mux.parseFrame(R.mux.encodeResponse(1, 200, responseHeaders, true, 2)), /header not allowed/);
  const { agent, device } = await jsSessions();
  const stream = device.openRequest('GET', '/api/summary', requestHeaders);
  const [request] = await transfer(device, agent);
  assert.deepEqual(request.headers, requestHeaders);
  agent.sendResponse(stream, 200, responseHeaders, true);
  const [response] = await transfer(agent, device);
  assert.deepEqual(response.headers, responseHeaders);
});

test('session: request, event stream, cancel, ping', async () => {
  const { agent, device } = await jsSessions();
  const body = utf8('{"prompt":"你好"}');
  const stream = device.openRequest('POST', `/api/sessions/${SID}/followup`, [['content-type', 'application/json']], body.length);
  device.sendData(stream, body);
  let events = await transfer(device, agent);
  assert.deepEqual(events.map((e) => e.type), ['request', 'data']);
  assert.deepEqual(events[1].data, body);
  agent.sendResponse(stream, 200, [['content-type', 'application/json']]);
  agent.sendData(stream, utf8('{}'), true);
  events = await transfer(agent, device);
  assert.deepEqual(events.map((e) => [e.type, e.endStream]), [['response', false], ['data', true]]);
  const sse = device.openRequest('GET', '/api/events', [['accept', 'text/event-stream']]);
  await transfer(device, agent);
  agent.sendResponse(sse, 200, [['content-type', 'text/event-stream']]);
  agent.sendData(sse, utf8('data: 1\n\n'));
  events = await transfer(agent, device);
  assert.equal(text(events[1].data), 'data: 1\n\n');
  device.cancel(sse);
  device.ping();
  events = await transfer(device, agent);
  assert.deepEqual(events.map((e) => [e.type, e.code]), [['cancelled', ErrorCode.CANCELLED]]);
  events = await transfer(agent, device);
  assert.deepEqual(events.map((e) => e.type), ['pong']);
  assert.equal(device.activeStreams, 0);
});

test('session: tampered, replayed and reordered records close the session', async () => {
  let { agent, device } = await jsSessions();
  device.ping();
  const [record] = await device.drain();
  const tampered = record.slice();
  tampered[tampered.length - 1] ^= 1;
  assert.deepEqual((await agent.receive(tampered, T0)).map((e) => [e.type, e.code]), [['closed', ErrorCode.DECRYPT_FAILED]]);

  ({ agent, device } = await jsSessions());
  device.ping();
  const [once] = await device.drain();
  assert.deepEqual(await agent.receive(once, T0), []);
  assert.equal((await agent.receive(once, T0))[0].code, ErrorCode.REPLAY_OR_REORDER);

  ({ agent, device } = await jsSessions());
  device.ping();
  device.ping();
  const [, second] = await device.drain();
  assert.equal((await agent.receive(second, T0))[0].code, ErrorCode.REPLAY_OR_REORDER);
  const closing = await transfer(agent, device);
  assert.deepEqual(closing.map((e) => [e.type, e.code, e.byPeer]), [['closed', ErrorCode.REPLAY_OR_REORDER, true]]);
});

test('session: limits on sizes, streams, windows and record counts', async () => {
  let { agent, device } = await jsSessions();
  assert.throws(() => device.openRequest('POST', '/api/threads', [], R.MAX_REQUEST_BODY + 1));
  assert.throws(() => R.mux.encodeRequest(1, 'GET', '/api/sessions', [['cookie', 'a=b']], 0));
  assert.throws(() => R.mux.encodeRequest(1, 'DELETE', '/api/sessions', [], 0));
  assert.throws(() => R.mux.parseFrame(new Uint8Array(R.MAX_RECORD_PLAINTEXT + 1)), (err) => err.code === ErrorCode.MESSAGE_TOO_LARGE);

  // A full 8 MiB upload moves in window-sized rounds.
  const body = new Uint8Array(8 * 1024 * 1024).map((_, i) => i & 0xff);
  const stream = device.openRequest('POST', `/api/drafts/${SID}/uploads`, [['content-type', 'image/png']], body.length);
  device.sendData(stream, body);
  let received = 0;
  let rounds = 0;
  while (received < body.length) {
    rounds += 1;
    let inFlight = 0;
    for (const event of await transfer(device, agent)) {
      if (event.type !== 'data') continue;
      inFlight += event.data.length;
      received += event.data.length;
      agent.ack(event.streamId, event.data.length);
    }
    assert.ok(inFlight <= R.STREAM_WINDOW, `in flight ${inFlight}`);
    assert.deepEqual(await transfer(agent, device), []);
    assert.ok(rounds < 400);
  }
  assert.ok(rounds > 10);

  ({ agent, device } = await jsSessions({ maxStreams: 2 }));
  assert.equal(device.maxStreams, 2);
  device.openRequest('GET', '/api/events');
  device.openRequest('GET', '/api/events');
  device.maxStreams = 32;
  device.openRequest('GET', '/api/sessions');
  assert.equal((await transfer(device, agent)).length, 2);
  assert.deepEqual((await transfer(agent, device)).map((e) => [e.type, e.streamId, e.code]), [['cancelled', 3, ErrorCode.REFUSED_STREAM]]);

  ({ agent, device } = await jsSessions({ maxRecords: 4 }));
  for (let i = 0; i < 5; i++) device.ping();
  const records = await device.drain();
  assert.equal(records.length, 4);
  assert.equal(device.state, 'closed');
  const events = [];
  for (const record of records) events.push(...await agent.receive(record, T0));
  assert.deepEqual(events.map((e) => [e.type, e.code]), [['closed', ErrorCode.REKEY]]);
});

test('session: controls precede paced DATA and records keep contiguous sequences', async () => {
  const agent = await R.SecureSession.create('agent', vectorTrafficKeys(), 1, T0);
  const device = await R.SecureSession.create('device', vectorTrafficKeys(), 1, T0);
  const inspect = await R.RecordLayer.create('device', vectorTrafficKeys(), 1);
  agent.accept('MacBook Pro', T0 * 1000);
  const [accept] = await agent.drain();
  await inspect.open(accept);
  await device.receive(accept, T0);

  const [bulk, fast, cancelled] = Array.from({ length: 3 }, () => device.openRequest('GET', '/api/sessions'));
  const upload = device.openRequest('POST', '/api/threads', [], R.STREAM_WINDOW);
  device.sendData(upload, new Uint8Array(R.STREAM_WINDOW / 2));
  await transfer(device, agent);

  const content = Uint8Array.from({ length: 6 * R.MAX_DATA_CHUNK }, (_, i) => i % 251);
  agent.sendResponse(bulk, 200);
  agent.sendData(bulk, content, true);
  agent.ping();
  device.ping();
  await transfer(device, agent);
  agent.ack(upload, R.STREAM_WINDOW / 2);
  agent.cancel(cancelled);
  agent.sendResponse(fast, 204, [], true);

  const controls = await agent.drain(0);
  const kinds = [];
  for (const record of controls) {
    kinds.push((await inspect.open(record))[0]);
    await device.receive(record, T0);
  }
  assert.deepEqual(kinds, [MuxType.RESPONSE, MuxType.PING, MuxType.PONG, MuxType.WINDOW, MuxType.CANCEL, MuxType.RESPONSE]);
  assert.equal(agent.hasPendingFrames, true);
  const sequence = (record) => new DataView(record.buffer, record.byteOffset + 2, 8).getBigUint64(0);
  const sequences = controls.map(sequence);
  const events = [];
  while (agent.hasPendingFrames) {
    const records = await agent.drain(2);
    assert.equal(records.length, 2);
    for (const record of records) {
      sequences.push(sequence(record));
      events.push(...await device.receive(record, T0));
    }
  }
  assert.deepEqual(sequences, sequences.map((_, i) => BigInt(i + 1)));
  assert.deepEqual(R.concat(...events.map((event) => event.data)), content);
  assert.equal(events.at(-1).endStream, true);
  assert.equal(agent.pendingBytes(), 0);
});

test('session: either peer can cancel unsealed DATA and return its exact credit', async () => {
  for (const byPeer of [false, true]) {
    const { agent, device } = await jsSessions();
    const streams = Array.from({ length: R.CONNECTION_WINDOW / R.STREAM_WINDOW + 1 },
      () => device.openRequest('GET', '/api/sessions'));
    await transfer(device, agent);
    for (const stream of streams) {
      agent.sendResponse(stream, 200);
      const excess = byPeer && stream === streams[0] ? R.MAX_DATA_CHUNK : 0;
      agent.sendData(stream, new Uint8Array(R.STREAM_WINDOW + excess), true);
    }
    for (const record of await agent.drain(1)) await device.receive(record, T0);
    assert.equal(agent.pendingBytes(streams[0]), byPeer ? R.STREAM_WINDOW : R.STREAM_WINDOW - R.MAX_DATA_CHUNK);

    if (byPeer) {
      device.cancel(streams[0]);
      assert.deepEqual((await transfer(device, agent)).map((event) => event.type), ['cancelled']);
    } else {
      agent.cancel(streams[0]);
    }
    assert.equal(agent.pendingBytes(streams[0]), 0);
    const events = await transfer(agent, device);
    if (!byPeer) assert.equal(events[0].type, 'cancelled');
    const data = events.filter((event) => event.type === 'data');
    const bytes = (items) => items.reduce((sum, event) => sum + event.data.length, 0);
    assert.ok(data.every((event) => event.streamId !== streams[0]));
    assert.equal(bytes(data), R.CONNECTION_WINDOW - R.MAX_DATA_CHUNK);
    assert.equal(bytes(data.filter((event) => event.streamId === streams.at(-1))), R.STREAM_WINDOW - R.MAX_DATA_CHUNK);
    assert.equal(agent.pendingBytes(streams.at(-1)), R.MAX_DATA_CHUNK);
    assert.equal(agent.hasPendingFrames, false);
  }
});

test('session: explicit CLOSE and REKEY clear both send queues', async () => {
  for (const explicitClose of [false, true]) {
    const { agent, device } = await jsSessions({ maxRecords: 4 });
    const stream = device.openRequest('POST', '/api/threads', [], 100);
    device.sendData(stream, new Uint8Array(100));
    for (let i = 0; i < 4; i++) device.ping();
    if (explicitClose) device.close();
    const events = [];
    for (const record of await device.drain(1)) events.push(...await agent.receive(record, T0));
    assert.equal(events.at(-1).code, explicitClose ? ErrorCode.SHUTDOWN : ErrorCode.REKEY);
    assert.ok(events.every((event) => event.type !== 'data'));
    assert.equal(device.hasPendingFrames, false);
    assert.equal(device.pendingBytes(), 0);
  }
});

test('session: heartbeat and idle timeout', async () => {
  const { agent, device } = await jsSessions();
  assert.deepEqual(device.tick(T0 + 5), []);
  assert.deepEqual(await device.drain(), []);
  device.tick(T0 + 21);
  const pings = await device.drain();
  assert.equal(pings.length, 1);
  await agent.receive(pings[0], T0 + 21);
  assert.deepEqual((await transfer(agent, device, T0 + 21)).map((e) => e.type), ['pong']);
  assert.equal(agent.tick(T0 + 81)[0].code, ErrorCode.TIMEOUT);
});

test('key store keeps the non-extractable key handle', async () => {
  const store = new R.MemoryKeyStore();
  const identity = await R.generateIdentity();
  await store.put({ agentId: 'abc', agentPublic: R.randomBytes(65), agentName: 'Mac', deviceId: 'd', devicePublic: identity.publicRaw, devicePrivateKey: identity.privateKey, pairedAt: 1 });
  const record = await store.get('abc');
  assert.equal(record.devicePrivateKey, identity.privateKey);
  assert.equal((await store.list()).length, 1);
  await assert.rejects(store.put({ agentId: 'x', devicePrivateKey: 'not a key' }));
  assert.equal(await store.delete('abc'), true);
  assert.equal(await store.get('abc'), null);
  assert.throws(() => new R.IndexedDBKeyStore({ indexedDB: null }));
  assert.equal(await R.requestPersistentStorage(), false);
});

test('client link: relay PINGs are answered before a session, and ERROR(replaced) ends the link', async () => {
  const sent = [];
  let closedWith = null;
  const client = new R.RelayClient({
    link: { send: (bytes) => sent.push(R.envelope.parseEnvelope(bytes)), close: (code) => { closedWith = code; } },
    store: new R.MemoryKeyStore(),
  });
  assert.equal(client.version, 1);
  const closed = new Promise((resolve) => { client.onclose = (code, info) => resolve({ code, ...info }); });
  const agentId = new Uint8Array(32).fill(7);
  const opening = client.open(agentId);
  assert.deepEqual(sent.map((m) => m.type), [EnvelopeType.CLIENT_OPEN]);
  client.receive(R.envelope.encodeClientOpened());
  await opening;
  // The relay pings a link that has been quiet for 30 s (spec 9.4), e.g. while the user confirms on the computer.
  const payload = utf8('relay-01');
  client.receive(R.envelope.encodePing(EnvelopeType.PING, payload));
  await until(() => sent.length === 2);
  assert.equal(sent[1].type, EnvelopeType.PONG);
  assert.deepEqual(sent[1].payload, payload);
  // The agent reconnected on a new link: the device should reconnect at once (not show "computer offline").
  client.receive(R.envelope.encodeError(ErrorCode.REPLACED));
  assert.deepEqual(await closed, { code: ErrorCode.REPLACED, authenticated: false });
  assert.equal(closedWith, 4000 + ErrorCode.REPLACED);
});

test('PIN unlock rejects a reassigned discovered slug before starting the PIN handshake', async () => {
  const store = new R.MemoryKeyStore();
  const sent = [];
  const client = new R.RelayClient({
    link: {send: (bytes) => sent.push(R.envelope.parseEnvelope(bytes)), close() {}},
    store,
  });
  const expectedAgentId = R.b64urlEncode(new Uint8Array(32).fill(7));
  const unlock = client.unlockWithPin('jingang', '135790', 'Test browser', {expectedAgentId});
  client.receive(R.envelope.encodeClientSlugOpened(new Uint8Array(32).fill(8)));
  await rejectsWith(unlock, ErrorCode.HANDSHAKE_FAILED);
  assert.deepEqual(sent.map((message) => message.type), [EnvelopeType.CLIENT_OPEN_SLUG]);
  assert.deepEqual(await store.list(), []);
});

// ----- interop: JS device <-> Python agent ----------------------------------------------------------------

const CLEAN_ENV = Object.fromEntries(Object.entries(process.env).filter(([name]) => ![
  'SESSION_BOARD_CLI_RUNNER', 'SESSION_BOARD_ROOT_SESSION', 'BOARD_DATA_DIR', 'BOARD_PORT', 'PLUGIN_DATA',
  'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_EFFORT'].includes(name)));

function findPython() {
  const candidates = [process.env.TATAI_TEST_PYTHON, path.join(ROOT, '.venv/bin/python')].filter(Boolean);
  for (const candidate of candidates) {
    if (!existsSync(candidate)) continue;
    const probe = spawnSync(candidate, ['-c', 'import cryptography'], { env: CLEAN_ENV });
    if (probe.status === 0) return candidate;
  }
  return null;
}

class AgentProcess {
  constructor(python) {
    this.proc = spawn(python, ['-u', path.join(ROOT, 'tests/relay_interop_agent.py')], { cwd: ROOT, env: CLEAN_ENV, stdio: ['pipe', 'pipe', 'pipe'] });
    this.messages = [];
    this.waiters = [];
    this.stderr = '';
    this.onEnvelope = null;
    this.proc.stderr.on('data', (chunk) => { this.stderr += chunk; });
    createInterface({ input: this.proc.stdout }).on('line', (line) => this.#push(JSON.parse(line)));
  }

  #push(message) {
    if (message.op === 'env') {
      this.onEnvelope?.(new Uint8Array(Buffer.from(message.data, 'base64')));
      return;
    }
    const index = this.waiters.findIndex((w) => w.match(message));
    if (index >= 0) this.waiters.splice(index, 1)[0].resolve(message);
    else this.messages.push(message);
  }

  next(match, timeout = 20000) {
    const index = this.messages.findIndex(match);
    if (index >= 0) return Promise.resolve(this.messages.splice(index, 1)[0]);
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`timed out waiting for the Python agent\n${this.stderr}`)), timeout);
      this.waiters.push({ match, resolve: (m) => { clearTimeout(timer); resolve(m); } });
    });
  }

  event(type) {
    return this.next((m) => m.op === 'event' && m.type === type);
  }

  send(message) {
    this.proc.stdin.write(`${JSON.stringify(message)}\n`);
  }

  sendEnvelope(bytes) {
    this.send({ op: 'env', data: Buffer.from(bytes).toString('base64') });
  }

  cmd(cmd, extra = {}) {
    this.send({ op: 'cmd', cmd, ...extra });
  }

  async stop() {
    this.cmd('quit');
    this.proc.stdin.end();
    await new Promise((resolve) => this.proc.once('exit', resolve));
  }
}

// Forwards bytes like the real relay: it parses only envelopes, verifies the agent's challenge signature,
// assigns connection ids, and never looks inside DATA. `tamper` lets a test play a malicious relay.
class FakeRelay {
  #auth = null;

  constructor(agent, host) {
    this.agent = agent;
    this.host = host;
    this.clients = new Map();
    this.nextConn = 1;
    this.tamper = null;
    this.clientPings = 0;
    agent.onEnvelope = (bytes) => this.#fromAgent(bytes);
  }

  async startAgentLink() {
    this.agent.cmd('link_open');
    const nonce = R.randomBytes(32);
    const auth = new Promise((resolve) => { this.#auth = resolve; });
    this.agent.sendEnvelope(R.envelope.encodeChallenge(nonce));
    const message = await auth;
    this.agentId = await R.envelope.verifyRelayAuth(this.host, nonce, message.agentPublic, message.signature);
    this.agent.sendEnvelope(R.envelope.encodeAgentReady(this.agentId, 8, 5, R.MAX_ENVELOPE_SIZE, 0));
  }

  #fromAgent(bytes) {
    const message = R.envelope.parseEnvelope(bytes);
    const conn = this.clients.get(message.connId);
    if (message.type === EnvelopeType.AGENT_AUTH) this.#auth(message);
    else if (message.type === EnvelopeType.DATA) conn?.deliver(R.envelope.encodeClientData(message.payload));
    else if (message.type === EnvelopeType.CONN_READY && conn) conn.ready = true;
    else if (message.type === EnvelopeType.CONN_CLOSE && conn) {
      this.clients.delete(conn.id);
      conn.shut(4000 + message.code);
    }
  }

  connectClient(makeClient) {
    const relay = this;
    const conn = {
      id: null, ready: false, closed: false, client: null,
      deliver(bytes) { if (!this.closed) setImmediate(() => this.client.receive(bytes)); },
      shut(code) { if (this.closed) return; this.closed = true; setImmediate(() => this.client.linkClosed(code - 4000)); },
    };
    const link = {
      send: (bytes) => relay.#fromClient(conn, bytes),
      close: (code) => {
        if (conn.closed) return;
        conn.closed = true;
        if (conn.id !== null && relay.clients.delete(conn.id)) {
          relay.agent.sendEnvelope(R.envelope.encodeConn(EnvelopeType.CONN_CLOSED, conn.id, ErrorCode.OK));
        }
      },
    };
    conn.client = makeClient(link);
    return conn.client;
  }

  #fromClient(conn, bytes) {
    if (conn.closed) return;
    const message = R.envelope.parseEnvelope(bytes);
    if (message.type === EnvelopeType.CLIENT_OPEN) {
      if (!R.constantTimeEqual(message.agentId, this.agentId)) {
        conn.deliver(R.envelope.encodeError(ErrorCode.AGENT_OFFLINE));
        return;
      }
      conn.id = this.nextConn++;
      this.lastConnId = conn.id;
      this.clients.set(conn.id, conn);
      this.agent.sendEnvelope(R.envelope.encodeConn(EnvelopeType.CONN_OPEN, conn.id));
      conn.deliver(R.envelope.encodeClientOpened());
    } else if (message.type === EnvelopeType.CLIENT_DATA) {
      const payloads = this.tamper ? this.tamper(conn.id, message.payload) : [message.payload];
      for (const payload of payloads) this.agent.sendEnvelope(R.envelope.encodeData(conn.id, payload));
    } else if (message.type === EnvelopeType.PING) {
      this.clientPings += 1;
      conn.deliver(R.envelope.encodePing(EnvelopeType.PONG, message.payload));
    }
  }
}

function closedPromise(client) {
  return new Promise((resolve) => { client.onclose = (code, info) => resolve({ code, ...info }); });
}

async function until(predicate, timeout = 10000) {
  const deadline = Date.now() + timeout;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error('condition not reached');
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

// Pair through the relay, playing the user: compare the two codes, then confirm (or reject) on the computer.
async function pairWithConfirmation(agent, client, url, name, decision = 'confirm') {
  let shown = null;
  const pairing = client.pair(url, name, { onConfirmationRequired: (info) => { shown = info; } });
  pairing.catch(() => {});
  const request = await agent.event('confirm_request');
  assert.equal(request.name, name);
  await until(() => shown !== null);
  assert.deepEqual([shown.code, shown.display, shown.timeoutSeconds], [request.code, request.display, 120]);
  assert.equal(client.phase, 'awaitingConfirmation');
  agent.cmd(decision, { attempt_id: request.attempt_id });
  return { pairing, request };
}

test('interop: JS device <-> Python agent through a byte-forwarding relay', { timeout: 120000 }, async (t) => {
  const python = findPython();
  if (!python) {
    t.skip('no Python with cryptography (set TATAI_TEST_PYTHON or create .venv)');
    return;
  }
  const agent = new AgentProcess(python);
  t.after(() => agent.stop());
  const ready = await agent.next((m) => m.op === 'ready' || m.op === 'unavailable');
  assert.equal(ready.op, 'ready');
  const relay = new FakeRelay(agent, 'relay.test');
  await relay.startAgentLink();
  assert.equal(toHex(relay.agentId), ready.agent_id);
  const store = new R.MemoryKeyStore();
  let clockOffset = 0;
  const clock = () => Date.now() / 1000 + clockOffset;
  const newClient = () => relay.connectClient((link) => new R.RelayClient({ link, store, clock }));

  // 1. Pairing from the QR link, confirmed on the computer after comparing codes; then a handshake on the same
  //    connection. While waiting, the device keeps its relay link alive with envelope PINGs.
  agent.cmd('pair');
  const { url } = await agent.event('pairing');
  assert.ok(url.startsWith('https://relay.test/pair#v=1&a='));
  const client = newClient();
  let shown = null;
  const pairing = client.pair(url, '集成测试手机', { onConfirmationRequired: (info) => { shown = info; } });
  const request = await agent.event('confirm_request');
  await until(() => shown !== null);
  assert.deepEqual([shown.code, shown.display, shown.timeoutSeconds], [request.code, request.display, 120]);
  assert.match(shown.display, /^\d{3} \d{3}$/);
  const pings = relay.clientPings;
  await client.tick(Date.now() / 1000 + R.CLIENT_LINK_PING_SECONDS + 1);
  assert.equal(relay.clientPings, pings + 1);
  assert.equal(await store.get(R.b64urlEncode(relay.agentId)), null);   // nothing is stored before confirmation
  agent.cmd('confirm', { attempt_id: request.attempt_id });
  assert.equal((await agent.event('confirmed')).ok, true);
  const record = await pairing;
  const paired = await agent.event('paired');
  assert.equal(paired.device_id, request.device_id);
  assert.equal(paired.name, '集成测试手机');
  assert.equal(paired.device_id, toHex(R.b64urlDecode(record.deviceId)));
  assert.equal((await store.get(record.agentId)).devicePrivateKey.extractable, false);
  const accepted = await client.connect(record.agentId);
  assert.equal(accepted.agentName, 'Interop Mac');
  assert.equal(client.version, 3);
  const opened = await agent.event('session');
  assert.equal(opened.device_id, paired.device_id);

  await t.test('wake probe uses the encrypted computer link and defers the idle timeout', async () => {
    let sent = 0;
    relay.tamper = (_connId, payload) => { sent++; return [payload]; };
    assert.equal(await client.probe(), true);
    assert.equal(sent, 0, 'ACCEPT is recent authenticated activity');

    clockOffset += R.IDLE_TIMEOUT_SECONDS + 1;
    assert.equal(client.needsProbe, true);
    const probe = client.probe();
    await client.tick();
    assert.equal(client.phase, 'session');
    assert.equal(await probe, true);
    assert.equal(sent, 1, 'sent an encrypted PING to the computer');

    clockOffset += 4;
    let delayed;
    relay.tamper = (connId, payload) => { delayed = R.envelope.encodeData(connId, payload); return []; };
    const silent = client.probe({timeoutMs: 50});
    relay.clients.get(relay.lastConnId).deliver(R.envelope.encodePing(EnvelopeType.PONG, new Uint8Array(8)));
    assert.equal(await silent, false, 'a relay PONG does not prove that the computer is alive');
    await until(() => delayed);
    relay.tamper = null;
    relay.agent.sendEnvelope(delayed);
  });

  // 2. A request with a body, and the response; the agent sees which device sent it.
  const followup = JSON.stringify({ prompt: '你好，塔台' });
  const response = await client.request({ method: 'POST', path: `/api/sessions/${SID}/followup`, headers: { 'Content-Type': 'application/json' }, body: followup });
  assert.equal(response.status, 200);
  const echo = await response.json();
  assert.equal(echo.bytes, utf8(followup).length);
  assert.equal(echo.sha256, toHex(await R.sha256(utf8(followup))));
  assert.equal(echo.device, paired.device_id);

  // A maximum-size (8 MiB) image upload exercises flow control across the language boundary.
  const image = new Uint8Array(8 * 1024 * 1024);
  for (let i = 0; i < image.length; i += 65536) crypto.getRandomValues(image.subarray(i, i + 65536));
  const upload = await client.request({ method: 'POST', path: `/api/drafts/${SID}/uploads`, headers: [['content-type', 'image/png']], body: image });
  assert.equal(upload.status, 201);
  const stored = await upload.json();
  assert.deepEqual([stored.bytes, stored.sha256, stored.content_type], [image.length, toHex(await R.sha256(image)), 'image/png']);
  assert.equal((await client.request({ path: '/internal/claude-hooks' })).status, 403);

  // 3. A long-lived event stream is relayed as events arrive, then cancelled by the device.
  const events = await client.request({ path: '/api/events', headers: { accept: 'text/event-stream' } });
  assert.equal(events.headers.get('content-type'), 'text/event-stream; charset=utf-8');
  const reader = events.body[Symbol.asyncIterator]();
  assert.equal(text((await reader.next()).value), 'retry: 3000\ndata: 0\n\n');
  for (const n of ['1', '2']) {
    agent.cmd('sse', { data: n });
    assert.equal(text((await reader.next()).value), `data: ${n}\n\n`);
  }
  events.cancel();
  assert.equal((await agent.event('cancelled')).code, ErrorCode.CANCELLED);
  assert.deepEqual(await reader.next(), { value: undefined, done: true });

  // 4. A malicious relay: a flipped bit or a replayed record ends that session with an authenticated CLOSE.
  // The tampered request never reaches the agent; the replayed one is answered once, then the duplicate kills the session.
  for (const [name, tamper, code, requestOutcome] of [
    ['tamper', (connId, payload) => { const copy = payload.slice(); copy[copy.length - 1] ^= 1; return [copy]; }, ErrorCode.DECRYPT_FAILED, 'rejected'],
    ['replay', (connId, payload) => [payload, payload], ErrorCode.REPLAY_OR_REORDER, 200],
  ]) {
    const victim = newClient();
    await victim.connect(record.agentId);
    const target = relay.lastConnId;
    const closed = closedPromise(victim);
    relay.tamper = (connId, payload) => {
      if (connId !== target || payload[1] !== InnerType.RECORD) return [payload];
      relay.tamper = null;
      return tamper(connId, payload);
    };
    const outcome = await victim.request({ path: '/api/sessions' }).then((r) => r.status, () => 'rejected');
    const result = await closed;
    assert.deepEqual([outcome, result.code, result.authenticated], [requestOutcome, code, true], name);
  }

  // 5. Revocation closes the live session at once; the next handshake gets an authenticated refusal.
  const closed = closedPromise(client);
  agent.cmd('revoke', { device_id: paired.device_id });
  assert.equal((await agent.event('revoked')).removed, true);
  const revoked = await closed;
  assert.deepEqual([revoked.code, revoked.authenticated], [ErrorCode.REVOKED, true]);
  await assert.rejects(newClient().connect(record.agentId), (err) => {
    assert.deepEqual([err.code, err.authenticated], [ErrorCode.DEVICE_NOT_RECOGNIZED, true]);
    return true;
  });

  // 6. A used QR code cannot be reused.
  const reused = newClient();
  await rejectsWith(reused.pair(url, '重复使用'), ErrorCode.PAIRING_INVALID);

  // 7. A request the user rejects on the computer ends with an authenticated pairing_rejected on the phone.
  agent.cmd('pair');
  const fresh = (await agent.event('pairing')).url;
  const stranger = newClient();
  const { pairing: refused } = await pairWithConfirmation(agent, stranger, fresh, '陌生设备', 'reject');
  assert.equal((await agent.event('rejected')).ok, true);
  await assert.rejects(refused, (err) => {
    assert.deepEqual([err.code, err.authenticated], [ErrorCode.PAIRING_REJECTED, true]);
    return true;
  });
  assert.equal((await agent.event('confirm_ended')).code, ErrorCode.PAIRING_REJECTED);
  const second = newClient();
  const { pairing: accepted2 } = await pairWithConfirmation(agent, second, fresh, '第二台手机');
  assert.equal((await accepted2).agentName, 'Interop Mac');
});
