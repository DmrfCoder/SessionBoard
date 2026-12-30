import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, createHmac, createCipheriv } from 'node:crypto';
import { gzipSync } from 'node:zlib';
import * as C from '../web/src/relay/constants.js';
import * as E from '../web/src/relay/envelope.js';
import * as M from '../web/src/relay/mux.js';
import * as B from '../web/src/relay/broker_crypto.js';
import { concat, u64 } from '../web/src/relay/bytes.js';
import { RelayClient } from '../web/src/relay/client.js';
import { SecureSession } from '../web/src/relay/session.js';
import { generateIdentity, randomBytes, systemRandomness } from '../web/src/relay/crypto.js';
import { AgentHandshake } from '../web/src/relay/handshake.js';
import { agentIdFor } from '../web/src/relay/schedule.js';
import { MemoryKeyStore } from '../web/src/relay/keystore.js';
import { BrokerSubscriber } from '../web/src/remote/broker.js';

const { BrokerKind: K, BrokerScope: S, BrokerSubFlags: F, EnvelopeType: T } = C;
const agentId = new Uint8Array(32).fill(7), channelId = new Uint8Array(16).fill(9);
const topicId = new Uint8Array(16).fill(11), channelKey = new Uint8Array(32).fill(13);
const utf8 = (value) => new TextEncoder().encode(value);
const text = (bytes) => new TextDecoder().decode(bytes);
const hex = (bytes) => Buffer.from(bytes).toString('hex');
const grant = (changes = {}) => ({ type: 'channelKey', scope: S.OWNER, channelId, channelKey, keyEpoch: 1n, flags: 1, ...changes });
const sub = (changes = {}) => ({ sendBrokerSub(...args) { this.sent.push(args); }, sent: [], onChannelKey: null, onBrokerEnvelope: null, ...changes });
async function fixture(topic = 'board:sessions', changes = {}) {
  const client = sub();
  const events = [];
  const broker = new BrokerSubscriber({ agentId, client, onUpdate: (event) => events.push(event) });
  await broker.subscribe(topic);
  await client.onChannelKey(grant(changes));
  return { broker, client, events, topic };
}
async function packets(topic, json, seq = 1n, kind = K.SNAPSHOT, changes = {}) {
  const g = grant(changes);
  const tid = await B.topicIdFor(g.channelKey, topic);
  const blob = await B.sealBrokerBlob(g.channelKey, agentId, g.channelId, tid, g.keyEpoch, seq, kind, utf8(JSON.stringify(json)));
  return B.splitBrokerChunks(blob).map((chunk) => ({ type: T.CLIENT_BROKER_DATA, channelId: g.channelId, topicId: tid,
    seq, keyEpoch: g.keyEpoch, kind, ...chunk }));
}
async function deliver(f, json, seq = 1n, kind = K.SNAPSHOT, changes = {}) {
  for (const packet of await packets(f.topic, json, seq, kind, changes)) await f.client.onBrokerEnvelope(packet);
}
function assertProtocol(fn) { assert.throws(fn, (err) => err.code === C.ErrorCode.PROTOCOL_ERROR); }

test('v3 constants keep v1 envelope framing and v2 header contracts', () => {
  assert.deepEqual(C.SUPPORTED_VERSIONS, [3, 2, 1]);
  assert.equal(C.ENVELOPE_VERSION, 1);
  assert.equal(C.MuxType.CHANNEL_KEY, 6);
  assert.equal(C.MAX_BROKER_CHUNK_BYTES, 15360);
  assert.equal(C.MAX_BROKER_OBJECT_BYTES, 4194304);
  assert.deepEqual(C.requestHeadersFor(3), C.REQUEST_HEADERS_V2);
  assert.deepEqual(C.responseHeadersFor(3), C.RESPONSE_HEADERS_V2);
});

test('all broker envelopes round-trip, with big-endian u64 above JS safe integer', () => {
  const seq = 0xfedcba9876543210n, epoch = 0x0102030405060708n;
  const encoded = [
    E.encodeBrokerCap(1, 4194304, 16777216), E.encodeBrokerGrant(0x01020304, channelId, 1),
    E.encodeBrokerPub(channelId, topicId, seq, epoch, K.DELTA, 1, 2, utf8('cipher')),
    E.encodeBrokerPurge(channelId), E.encodeBrokerDemand(channelId, 23, [topicId, channelId]),
    E.encodeBrokerPull(channelId, topicId), E.encodeBrokerPullErr(channelId, topicId, 503),
    E.encodeClientBrokerSub(channelId, topicId, seq, F.SUBSCRIBE),
    E.encodeClientBrokerData(channelId, topicId, seq, epoch, K.SNAPSHOT, 0, 1, utf8('cipher')),
    E.encodeClientBrokerSync(channelId, topicId, seq, 200),
  ];
  assert.deepEqual(encoded.map((b) => E.parseEnvelope(b).type), [0x50, 0x51, 0x52, 0x53, 0x54, 0x55, 0x56, 0x58, 0x59, 0x5a]);
  const pub = E.parseEnvelope(encoded[2]);
  assert.equal(pub.seq, seq); assert.equal(pub.keyEpoch, epoch);
  assert.equal(hex(encoded[2].slice(34, 42)), 'fedcba9876543210');
  assert.equal(hex(encoded[2].slice(42, 55)), '01020304050607080200010002');
  assert.equal(hex(encoded[1].slice(2, 6)), '01020304');
  assert.equal(E.parseEnvelope(encoded[4]).subscriberCount, 23);
  assert.equal(E.parseEnvelope(encoded[4]).topicIds.length, 2);
  assert.deepEqual(E.parseEnvelope(encoded[3]).topicId, new Uint8Array(16));
  assert.equal(E.parseEnvelope(encoded[7]).sinceSeq, seq);
  assert.equal(E.parseEnvelope(encoded[9]).latestSeq, seq);
});

test('broker codecs reject truncated, trailing, wrong ids, flags, kinds and unsafe integers', () => {
  const cap = E.encodeBrokerCap(1, 4194304, 16777216);
  for (let i = 0; i < cap.length; i++) assertProtocol(() => E.parseEnvelope(cap.slice(0, i)));
  assertProtocol(() => E.parseEnvelope(concat(cap, Uint8Array.of(0))));
  assertProtocol(() => E.encodeBrokerPull(new Uint8Array(15), topicId));
  assertProtocol(() => E.encodeClientBrokerSub(channelId, topicId, Number.MAX_SAFE_INTEGER + 1));
  for (const flag of [0, 8, F.SUBSCRIBE | F.UNSUBSCRIBE]) assertProtocol(() => E.encodeClientBrokerSub(channelId, topicId, 0n, flag));
  assertProtocol(() => E.encodeBrokerPub(channelId, topicId, 1n, 1n, 4, 0, 1, utf8('x')));
  for (const [idx, cnt] of [[0, 0], [2, 2], [-1, 2]]) assertProtocol(() => E.encodeClientBrokerData(channelId, topicId, 1n, 1n, 1, idx, cnt, utf8('x')));
  const packet = E.encodeClientBrokerData(channelId, topicId, 1n, 1n, 1, 0, 1, utf8('x'));
  packet[50] = 4; assertProtocol(() => E.parseEnvelope(packet));
  assert.throws(() => E.encodeBrokerDemand(channelId, 1, Array(513).fill(topicId)));
  assert.throws(() => E.encodeBrokerPub(channelId, topicId, 1n, 1n, 1, 0, 1, new Uint8Array(C.MAX_BROKER_CHUNK_BYTES + 1)), (err) => err.code === C.ErrorCode.MESSAGE_TOO_LARGE);
});

test('CHANNEL_KEY exact layout, version and stream-zero validation', () => {
  const frame = M.encodeChannelKey(S.OWNER, channelId, 0x0102030405060708n, channelKey, 1);
  assert.equal(frame.length, 63);
  assert.equal(hex(frame.slice(0, 6)), '060000000001');
  assert.equal(hex(frame.slice(22, 30)), '0102030405060708');
  assert.equal(M.parseFrame(frame, 3).keyEpoch, 0x0102030405060708n);
  for (const v of [1, 2]) assertProtocol(() => M.parseFrame(frame, v));
  const invalid = frame.slice(); invalid[4] = 1;
  assertProtocol(() => M.parseFrame(invalid, 3));
  assertProtocol(() => M.encodeChannelKey(3, channelId, 1n, channelKey));
  assertProtocol(() => M.encodeChannelKey(1, channelId, 1n, channelKey, 8));
  assertProtocol(() => M.parseFrame(concat(frame, Uint8Array.of(0)), 3));
});

async function sessionPair(version = 3) {
  const keys = { a2d: { key: randomBytes(32), iv: randomBytes(12) }, d2a: { key: randomBytes(32), iv: randomBytes(12) } };
  const agent = await SecureSession.create('agent', structuredClone(keys), version, 1);
  const device = await SecureSession.create('device', structuredClone(keys), version, 1);
  agent.accept('Mac', 1000);
  for (const record of await agent.drain()) await device.receive(record, 1);
  return { agent, device };
}
test('secure sessions only deliver channel keys agent to device after ACCEPT', async () => {
  const { agent, device } = await sessionPair();
  agent.sendChannelKey(S.OWNER, channelId, 1n, channelKey, 1);
  const [record] = await agent.drain();
  const [event] = await device.receive(record, 1);
  assert.deepEqual(event, grant());
  assert.throws(() => device.sendChannelKey(S.OWNER, channelId, 1n, channelKey));
  const v2 = await sessionPair(2);
  assert.throws(() => v2.agent.sendChannelKey(S.OWNER, channelId, 1n, channelKey));
});

test('derived channel/topic identifiers match independent SHA/HMAC, no names transmitted', async () => {
  const digest = (value) => createHash('sha256').update(value).digest().subarray(0, 16);
  assert.equal(hex(await B.ownerChannelId(agentId)), hex(digest(Buffer.concat([Buffer.from('tatai-broker-v1:owner:'), agentId]))));
  assert.equal(hex(await B.shareChannelId(agentId, channelId)), hex(digest(Buffer.concat([Buffer.from('tatai-broker-v1:share:'), agentId, channelId]))));
  const topic = 'session:秘密:messages';
  assert.equal(hex(await B.topicIdFor(channelKey, topic)), hex(createHmac('sha256', channelKey).update('tatai-broker-v1:topic:' + topic).digest().subarray(0, 16)));
  assert.notDeepEqual(await B.topicIdFor(channelKey, topic), await B.topicIdFor(new Uint8Array(32).fill(14), topic));
  await assert.rejects(B.ownerChannelId(channelId));
});

test('AES-GCM blob matches independent cipher and exact authenticated big-endian metadata', async () => {
  const seq = 0xabcdef0123456789n, epoch = 0x1020304050607080n;
  const aad = Buffer.concat([Buffer.from('tatai-broker-v1\0'), agentId, channelId, topicId, u64(epoch), u64(seq), Uint8Array.of(1)]);
  assert.equal(hex(B.brokerAad(agentId, channelId, topicId, epoch, seq, 1)), hex(aad));
  const blob = await B.sealBrokerBlob(channelKey, agentId, channelId, topicId, epoch, seq, 1, utf8('秘密正文'));
  const cipher = createCipheriv('aes-256-gcm', channelKey, blob.slice(0, 12));
  cipher.setAAD(aad);
  const expected = Buffer.concat([cipher.update(concat(Uint8Array.of(0), utf8('秘密正文'))), cipher.final(), cipher.getAuthTag()]);
  assert.equal(hex(blob.slice(12)), hex(expected));
  assert.equal(text(await B.openBrokerBlob(channelKey, agentId, channelId, topicId, epoch, seq, 1, blob)), '秘密正文');
});

test('every AAD component, key and ciphertext is authenticated', async () => {
  const blob = await B.sealBrokerBlob(channelKey, agentId, channelId, topicId, 1n, 2n, 1, utf8('secret'));
  const args = [channelKey, agentId, channelId, topicId, 1n, 2n, 1, blob];
  for (let idx = 0; idx < args.length; idx++) {
    const changed = [...args];
    if (changed[idx] instanceof Uint8Array) { changed[idx] = changed[idx].slice(); changed[idx][0] ^= 1; }
    else changed[idx] += typeof changed[idx] === 'bigint' ? 1n : 1;
    await assert.rejects(B.openBrokerBlob(...changed), (err) => err.code === C.ErrorCode.DECRYPT_FAILED);
  }
});

test('gzip interoperates and decompression bombs/unknown flags are bounded', async () => {
  const body = utf8('compress me '.repeat(10000));
  const blob = await B.sealBrokerBlob(channelKey, agentId, channelId, topicId, 1n, 1n, 1, body, { compress: true });
  assert.ok(blob.length < 1000);
  assert.deepEqual(await B.openBrokerBlob(channelKey, agentId, channelId, topicId, 1n, 1n, 1, blob), body);
  const large = new Uint8Array(5 * 1024 * 1024).fill(120);
  const largeBlob = await B.sealBrokerBlob(channelKey, agentId, channelId, topicId, 1n, 1n, 1, large, { compress: true });
  assert.ok(largeBlob.length < 200 * 1024);
  assert.deepEqual(await B.openBrokerBlob(channelKey, agentId, channelId, topicId, 1n, 1n, 1, largeBlob), large);
  const rawSeal = (plain) => {
    const nonce = new Uint8Array(12).fill(21);
    const cipher = createCipheriv('aes-256-gcm', channelKey, nonce);
    cipher.setAAD(B.brokerAad(agentId, channelId, topicId, 1n, 1n, 1));
    return Buffer.concat([nonce, cipher.update(plain), cipher.final(), cipher.getAuthTag()]);
  };
  const bomb = rawSeal(Buffer.concat([Buffer.from([1]), gzipSync(Buffer.alloc(32 * 1024 * 1024 + 1))]));
  await assert.rejects(B.openBrokerBlob(channelKey, agentId, channelId, topicId, 1n, 1n, 1, bomb), (err) => err.code === C.ErrorCode.MESSAGE_TOO_LARGE);
  await assert.rejects(B.openBrokerBlob(channelKey, agentId, channelId, topicId, 1n, 1n, 1, rawSeal(Uint8Array.of(2, 4))));
  await assert.rejects(B.sealBrokerBlob(channelKey, agentId, channelId, topicId, 1n, 1n, 1, new Uint8Array(C.MAX_BROKER_OBJECT_BYTES + 1)));
});

test('chunks reassemble out of order and reject duplicate, mixed, missing and oversized objects', () => {
  const bytes = new Uint8Array(40000).map((_, i) => i % 251);
  const chunks = B.splitBrokerChunks(bytes);
  assert.equal(chunks.length, 3);
  assert.deepEqual(B.reassembleBrokerChunks([...chunks].reverse()), bytes);
  assert.throws(() => B.reassembleBrokerChunks(chunks.slice(1)));
  assert.throws(() => B.reassembleBrokerChunks([chunks[0], chunks[0], chunks[2]]));
  assert.throws(() => B.reassembleBrokerChunks(chunks.map((c, i) => ({ ...c, seq: BigInt(i) }))));
  assert.throws(() => B.splitBrokerChunks(new Uint8Array(C.MAX_BROKER_OBJECT_BYTES + 1)));
  assert.equal(B.splitBrokerChunks(new Uint8Array()).length, 1);
});

test('single oversized snapshot rejects pending fetch without eviction or resync', async () => {
  const client = sub(), events = [];
  const broker = new BrokerSubscriber({ agentId, client, maxMirrorBytes: 256, onUpdate: (event) => events.push(event) });
  await broker.subscribe('board:summary');
  await broker.subscribe('board:sessions');
  await client.onChannelKey(grant());
  for (const [topic, json] of [['board:summary', { count: 1 }], ['board:sessions', { sessions: [{ sid: 'a' }] }]]) {
    for (const packet of await packets(topic, json)) await client.onBrokerEnvelope(packet);
  }
  const summary = broker.getCachedJson('board:summary'), sessions = broker.getCachedJson('board:sessions');
  const topic = 'session:a:messages';
  await broker.subscribe(topic);
  const fetched = broker.fetchOnce(topic);
  const rejected = assert.rejects(fetched, /snapshot exceeds mirror budget/);
  const oversized = await packets(topic, { messages: ['x'.repeat(300)] });
  const sent = client.sent.length;
  for (const packet of oversized) await client.onBrokerEnvelope(packet);
  await rejected;
  const after = client.sent.length;
  for (const packet of oversized) await client.onBrokerEnvelope(packet);
  assert.ok(after <= sent + 1); // Only the initial FETCH_ONCE may have been queued.
  assert.equal(client.sent.length, after);
  assert.equal(broker.stats().resyncs, 0);
  assert.equal(broker.stats().pendingFetches, 0);
  assert.equal(broker.stats().applied, 2);
  assert.equal(broker.getCachedJson(topic), undefined);
  assert.equal(broker.getCachedJson('board:summary'), summary);
  assert.equal(broker.getCachedJson('board:sessions'), sessions);
  assert.equal(broker.isTopicLive('board:summary'), true);
  assert.equal(broker.isTopicLive('board:sessions'), true);
  assert.equal(events.filter((event) => event.topic === topic).length, 0);
  broker.close();
});

test('legal 17 MiB compressed snapshot fits default mirror alongside board state', async () => {
  const f = await fixture('board:summary');
  await deliver(f, { count: 1 });
  const summary = f.broker.getCachedJson('board:summary');
  const topic = 'session:a:messages', json = { messages: ['x'.repeat(17 * 1024 * 1024)] };
  const fetched = f.broker.fetchOnce(topic);
  const tid = await B.topicIdFor(channelKey, topic);
  const blob = await B.sealBrokerBlob(channelKey, agentId, channelId, tid, 1n, 1n, K.SNAPSHOT, utf8(JSON.stringify(json)), { compress: true });
  for (const chunk of B.splitBrokerChunks(blob)) await f.client.onBrokerEnvelope({ type: T.CLIENT_BROKER_DATA,
    channelId, topicId: tid, seq: 1n, keyEpoch: 1n, kind: K.SNAPSHOT, ...chunk });
  assert.deepEqual(await fetched, json);
  assert.equal(f.broker.getCachedJson('board:summary'), summary);
  assert.equal(f.broker.isTopicLive(topic), true);
  assert.equal(f.broker.stats().resyncs, 0);
  f.broker.close();
});

test('subscriber waits for authenticated key, merges sessions in place and reports changed IDs', async () => {
  const f = await fixture();
  assert.equal(f.client.sent.length, 1);
  await deliver(f, { sessions_rev: 10, board_seq: 1, sessions: [{ sid: 'a', title: 'A' }, { sid: 'b' }] });
  const cache = f.broker.getCachedJson(f.topic), rows = cache.sessions;
  await deliver(f, { delta: true, base_rev: 10, rev: 11, board_seq: 2, upserts: [{ sid: 'a', title: 'AA' }, { sid: 'c' }], removed: ['b'] }, 2n, K.DELTA);
  assert.equal(f.broker.getCachedJson(f.topic), cache); assert.equal(cache.sessions, rows);
  assert.deepEqual(rows.map((r) => r.sid), ['a', 'c']);
  assert.equal(cache.sessions_rev, 11); assert.equal(cache.rev, 11);
  assert.deepEqual(f.events[1].changedSids, ['a', 'c', 'b']);
  assert.equal(f.broker.isTopicLive(f.topic), true);
  assert.equal(f.broker.stats().applied, 2);
});

test('baseline mismatch requests a snapshot once and preserves prior cache until recovery', async () => {
  const f = await fixture();
  await deliver(f, { rev: 1, sessions: [{ sid: 'a' }] });
  await deliver(f, { delta: true, base_rev: 0, rev: 2, upserts: [], removed: [] }, 2n, K.DELTA);
  assert.equal(f.client.sent.length, 2); assert.equal(f.client.sent.at(-1)[2], 0n);
  assert.equal(f.broker.isTopicLive(f.topic), false);
  await deliver(f, { delta: true, base_rev: 0, rev: 3, upserts: [], removed: [] }, 3n, K.DELTA);
  assert.equal(f.client.sent.length, 2);
  await deliver(f, { rev: 3, sessions: [{ sid: 'fixed' }] }, 3n);
  assert.equal(f.broker.getCachedJson(f.topic).sessions[0].sid, 'fixed');
  assert.equal(f.broker.isTopicLive(f.topic), true);
});

test('delta without baseline and sequence gaps recover instead of corrupting message mirror', async () => {
  const f = await fixture('session:a:messages');
  await deliver(f, { append: ['lost'] }, 1n, K.DELTA);
  assert.equal(f.client.sent.at(-1)[2], 0n);
  await deliver(f, { messages: ['first'] }, 1n);
  await deliver(f, { append: ['third'] }, 3n, K.DELTA);
  assert.equal(f.broker.isTopicLive(f.topic), false);
  assert.deepEqual(f.broker.getCachedJson(f.topic).messages, ['first']);
  await deliver(f, { messages: ['first', 'second', 'third'] }, 3n);
  await deliver(f, { append: ['fourth'] }, 4n, K.DELTA);
  assert.deepEqual(f.broker.getCachedJson(f.topic).messages, ['first', 'second', 'third', 'fourth']);
  assert.deepEqual(f.events.at(-1).changedSids, ['a']);
});

test('summary/meta/approvals and share snapshots are mirrored in their own scope', async () => {
  for (const topic of ['board:summary', 'board:approvals', 'session:a:meta', 'share:session', 'share:messages', 'share:meta']) {
    const changes = topic.startsWith('share:') ? { scope: S.SHARE } : {};
    const f = await fixture(topic, changes);
    const json = topic.endsWith('messages') ? { messages: ['a'] } : { state: 'a' };
    await deliver(f, json, 1n, K.SNAPSHOT, changes);
    assert.deepEqual(f.broker.getCachedJson(topic), json);
    f.broker.close();
  }
});

test('share keys cannot authorize owner topics or arbitrary names', async () => {
  const client = sub(), broker = new BrokerSubscriber({ agentId, client });
  await broker.subscribe('board:summary'); await broker.subscribe('share:session');
  await client.onChannelKey(grant({ scope: S.SHARE }));
  assert.equal(client.sent.length, 1);
  for (const p of await packets('board:summary', { secret: 'owner' }, 1n)) await client.onBrokerEnvelope(p);
  assert.equal(broker.getCachedJson('board:summary'), undefined);
  assert.throws(() => broker.subscribe('unknown:data'));
});

test('reattach uses lastSeq only after new E2EE key and rejects old callback generation', async () => {
  const f = await fixture('board:summary');
  await deliver(f, { state: 'latest' }, 5n);
  const oldCallback = f.client.onBrokerEnvelope;
  const next = sub();
  f.broker.reattachClient(next);
  assert.equal(next.sent.length, 0); assert.equal(f.broker.isTopicLive(f.topic), false);
  for (const p of await packets(f.topic, { state: 'old socket' }, 6n)) await oldCallback(p);
  assert.equal(f.broker.getCachedJson(f.topic).state, 'latest');
  await next.onChannelKey(grant());
  assert.equal(next.sent[0][2], 5n);
  await next.onBrokerEnvelope({ type: T.CLIENT_BROKER_SYNC, channelId, topicId: await B.topicIdFor(channelKey, f.topic), latestSeq: 5n, status: 0 });
  assert.equal(f.broker.isTopicLive(f.topic), true);
});

test('key rotation clears mirror, subscribes zero and ignores old epoch data', async () => {
  const f = await fixture('board:summary');
  await deliver(f, { secret: 'old' }, 8n);
  const changes = { keyEpoch: 2n, channelKey: new Uint8Array(32).fill(22) };
  await f.client.onChannelKey(grant(changes));
  assert.equal(f.broker.getCachedJson(f.topic), undefined);
  assert.equal(f.client.sent.at(-2)[3], F.UNSUBSCRIBE);
  assert.deepEqual(f.client.sent.at(-2)[1], await B.topicIdFor(channelKey, f.topic));
  assert.notDeepEqual(f.client.sent.at(-1)[1], f.client.sent.at(-2)[1]);
  assert.equal(f.client.sent.at(-1)[2], 0n);
  await deliver(f, { secret: 'replay' }, 9n);
  assert.equal(f.broker.getCachedJson(f.topic), undefined);
  await f.client.onChannelKey(grant());
  assert.equal(f.client.sent.length, 3);
  await deliver(f, { secret: 'new' }, 1n, K.SNAPSHOT, changes);
  assert.equal(f.broker.getCachedJson(f.topic).secret, 'new');
  await assert.rejects(f.client.onChannelKey(grant({ ...changes, channelKey })));
});

test('revocation clears cached plaintext and pending fetches', async () => {
  const f = await fixture('board:summary');
  await deliver(f, { secret: 'private' });
  await f.client.onChannelKey(grant({ flags: 2 }));
  assert.equal(f.broker.getCachedJson(f.topic), undefined);
  const fetch = f.broker.fetchOnce('board:approvals');
  const rejected = assert.rejects(fetch, /revoked/);
  await f.client.onChannelKey(grant({ flags: 2 }));
  await rejected;
});

test('out of order chunks and identical duplicates apply exactly once', async () => {
  const f = await fixture('board:summary');
  const ps = await packets(f.topic, { long: 'x'.repeat(50000) });
  await f.client.onBrokerEnvelope(ps[2]); await f.client.onBrokerEnvelope(ps[2]);
  assert.equal(f.broker.stats().applied, 0);
  for (const p of [...ps].reverse()) await f.client.onBrokerEnvelope(p);
  for (const p of ps) await f.client.onBrokerEnvelope(p);
  assert.equal(f.broker.stats().applied, 1); assert.equal(f.events.length, 1);
  assert.equal(f.broker.stats().chunkBytes, 0);
});

test('corrupted ciphertext and wrong-channel frames never reach cache', async () => {
  const f = await fixture('board:summary');
  const [p] = await packets(f.topic, { secret: 'abc' });
  await f.client.onBrokerEnvelope({ ...p, channelId: new Uint8Array(16) });
  assert.equal(f.broker.getCachedJson(f.topic), undefined);
  p.payload[20] ^= 1;
  await assert.rejects(f.client.onBrokerEnvelope(p), (err) => err.code === C.ErrorCode.DECRYPT_FAILED);
  assert.equal(f.broker.getCachedJson(f.topic), undefined);
});

test('fetchOnce is single-flight, resolves on data, then cached live reads do not send', async () => {
  const client = sub(), broker = new BrokerSubscriber({ agentId, client });
  await client.onChannelKey(grant());
  const first = broker.fetchOnce('board:summary'), second = broker.fetchOnce('board:summary');
  assert.equal(first, second);
  for (const p of await packets('board:summary', { count: 1 })) await client.onBrokerEnvelope(p);
  assert.deepEqual(await first, { count: 1 }); assert.equal(client.sent.length, 1); assert.equal(client.sent[0][3], F.FETCH_ONCE);
  assert.deepEqual(await broker.fetchOnce('board:summary'), { count: 1 }); assert.equal(client.sent.length, 1);
});

test('fetchOnce rejects cloud miss, expires offline and supports unsubscribe', async () => {
  const f = await fixture('board:summary');
  f.broker.unsubscribe(f.topic);
  assert.equal(f.client.sent.at(-1)[3], F.UNSUBSCRIBE);
  const fetch = f.broker.fetchOnce(f.topic);
  const rejected = assert.rejects(fetch, { brokerStatus: C.BrokerStatus.MISS_TIMEOUT });
  await f.client.onBrokerEnvelope({ type: T.CLIENT_BROKER_SYNC, channelId, topicId: await B.topicIdFor(channelKey, f.topic), latestSeq: 0n, status: 503 });
  await rejected;
  const offline = new BrokerSubscriber({ agentId });
  await assert.rejects(offline.fetchOnce('board:summary', { timeoutMs: 5 }), { brokerCode: 'timeout' });
  assert.equal(offline.stats().pendingFetches, 0);
});

async function connectedClient(version = 3) {
  const identity = await generateIdentity(), aid = await agentIdFor(identity.publicRaw), deviceIdentity = await generateIdentity();
  const store = new MemoryKeyStore();
  const { b64urlEncode } = await import('../web/src/relay/bytes.js');
  await store.put({ agentId: b64urlEncode(aid), agentPublic: identity.publicRaw, devicePrivateKey: deviceIdentity.privateKey, devicePublic: deviceIdentity.publicRaw });
  const sent = [];
  let agentSession = null;
  const hs = new AgentHandshake(identity, systemRandomness, [version]);
  const client = new RelayClient({ link: { send(bytes) { sent.push(E.parseEnvelope(bytes)); }, close() {} }, store, versions: [version] });
  const opening = client.open(aid); client.receive(E.encodeClientOpened()); await opening;
  const connecting = client.connect(aid);
  const nextInner = async () => {
    // Wait on event-loop turns, not wall-clock sleeps; all transport is in-process.
    for (let i = 0; i < 1000; i++) {
      const idx = sent.findIndex((p) => p.type === T.CLIENT_DATA);
      if (idx >= 0) return sent.splice(idx, 1)[0].payload;
      await new Promise(setImmediate);
    }
    throw new Error('handshake frame not sent');
  };
  client.receive(E.encodeClientData(await hs.receiveHello(await nextInner())));
  const result = await hs.receiveAuth(await nextInner());
  agentSession = await SecureSession.create('agent', result.keys, version, 1);
  agentSession.accept('Mac', 1000);
  for (const p of await agentSession.drain()) client.receive(E.encodeClientData(p));
  await connecting;
  return { client, agentSession, sent, aid };
}

test('RelayClient authorizes broker sends only by E2EE CHANNEL_KEY and dispatches outer data', async () => {
  const { client, agentSession, sent } = await connectedClient();
  assert.throws(() => client.sendBrokerSub(channelId, topicId));
  let keySeen = null, received = null;
  const keyed = new Promise((resolve) => { client.onChannelKey = (event) => { keySeen = event; resolve(); }; });
  agentSession.sendChannelKey(S.OWNER, channelId, 1n, channelKey);
  for (const p of await agentSession.drain()) client.receive(E.encodeClientData(p));
  await keyed;
  assert.deepEqual(keySeen.channelKey, channelKey);
  client.sendBrokerSub(channelId, topicId, 99n, 1);
  assert.equal(sent.at(-1).sinceSeq, 99n);
  assert.throws(() => client.sendBrokerSub(new Uint8Array(16), topicId));
  const data = new Promise((resolve) => { client.onBrokerEnvelope = (event) => { received = event; resolve(); }; });
  client.receive(E.encodeClientBrokerData(channelId, topicId, 100n, 1n, 1, 0, 1, utf8('opaque')));
  await data; assert.equal(received.seq, 100n);
  const revoked = new Promise((resolve) => { client.onChannelKey = resolve; });
  agentSession.sendChannelKey(S.OWNER, channelId, 2n, channelKey, 2);
  for (const p of await agentSession.drain()) client.receive(E.encodeClientData(p));
  await revoked;
  assert.throws(() => client.sendBrokerSub(channelId, topicId));
  client.linkClosed();
});

test('RelayClient v2 remains usable without Broker and refuses Broker sends', async () => {
  const { client } = await connectedClient(2);
  assert.equal(client.version, 2);
  assert.throws(() => client.sendBrokerSub(channelId, topicId));
  client.linkClosed();
});


test('zero-sequence baseline is accepted and legacy sessions_rev deltas stay compatible', async () => {
  const f = await fixture();
  await deliver(f, { sessions_rev: 1, sessions: [{ session_id: 'a' }] }, 0n);
  assert.equal(f.broker.stats().applied, 1);
  await deliver(f, { delta: true, base_rev: 1, sessions_rev: 2, upserts: [{ session_id: 'b' }], removed: ['a'] }, 1n, K.DELTA);
  assert.equal(f.broker.getCachedJson(f.topic).sessions_rev, 2);
  assert.deepEqual(f.broker.getCachedJson(f.topic).sessions.map((r) => r.session_id), ['b']);
});

test('a revoked epoch cannot be restored by replaying its old READ grant', async () => {
  const f = await fixture('board:summary');
  await deliver(f, { secret: 'before revoke' });
  await f.client.onChannelKey(grant({ flags: 2 }));
  await f.client.onChannelKey(grant());
  await deliver(f, { secret: 'replayed' }, 2n);
  assert.equal(f.broker.getCachedJson(f.topic), undefined);
  assert.equal(f.client.sent.length, 1);
});

test('reattach during asynchronous decrypt discards the old in-flight object', async () => {
  const f = await fixture('board:summary');
  const [packet] = await packets(f.topic, { secret: 'old generation' });
  const receiving = f.client.onBrokerEnvelope(packet);
  // The decrypt work is queued; changing the generation invalidates both queued and in-flight frames.
  f.broker.reattachClient(sub());
  await receiving;
  assert.equal(f.broker.getCachedJson(f.topic), undefined);
});

test('grant codecs and subscriber reject zero, combined and unknown flags on encode and decode', async () => {
  for (const flag of [0, 3, 4, 7, 255]) {
    assertProtocol(() => E.encodeBrokerGrant(1, channelId, flag));
    assertProtocol(() => M.encodeChannelKey(S.OWNER, channelId, 1n, channelKey, flag));
    const outer = E.encodeBrokerGrant(1, channelId, 1); outer[22] = flag;
    assertProtocol(() => E.parseEnvelope(outer));
    const inner = M.encodeChannelKey(S.OWNER, channelId, 1n, channelKey, 1); inner[62] = flag;
    assertProtocol(() => M.parseFrame(inner, 3));
    const broker = new BrokerSubscriber({agentId});
    await assert.rejects(broker.handleChannelKey(grant({flags: flag})));
  }
});

test('sessions deltas reorder stable rows and update all top-level metadata', async () => {
  const f = await fixture();
  await deliver(f, {rev: 'a', sessions_rev: 'a', sessions: [{session_id: 'a'}, {session_id: 'b'}], archived_count: 1});
  const old = f.broker.getCachedJson(f.topic), rows = old.sessions;
  await deliver(f, {delta: true, base_rev: 'a', rev: 'b', sessions_rev: 'b', upserts: [{session_id: 'c'}],
    removed: [], order: ['c', 'b', 'a'], archived_count: 4, installed_hosts: ['claude']}, 2n, K.DELTA);
  assert.equal(f.broker.getCachedJson(f.topic), old);
  assert.equal(old.sessions, rows);
  assert.deepEqual(rows.map(row => row.session_id), ['c', 'b', 'a']);
  assert.equal(old.archived_count, 4);
  assert.deepEqual(old.installed_hosts, ['claude']);
  assert.equal(old.delta, undefined);
});

test('message append requires matching base_count and preserves metadata', async () => {
  const f = await fixture('session:a:messages');
  await deliver(f, {messages: [{text: 'one'}], revision: 1});
  await deliver(f, {delta: true, base_count: 1, append: [{text: 'two'}], revision: 2}, 2n, K.DELTA);
  assert.equal(f.broker.getCachedJson(f.topic).messages.length, 2);
  assert.equal(f.broker.getCachedJson(f.topic).revision, 2);
  await deliver(f, {delta: true, base_count: 1, append: [{text: 'wrong'}]}, 3n, K.DELTA);
  assert.equal(f.broker.isTopicLive(f.topic), false);
  assert.equal(f.broker.getCachedJson(f.topic).messages.length, 2);
  assert.equal(f.client.sent.at(-1)[2], 0n);
});

test('watchSession releases both old topics and listeners fan out independently', async () => {
  const f = await fixture('board:summary');
  assert.equal(f.broker.hasGrant(S.OWNER), true);
  assert.equal(f.broker.hasGrant(S.SHARE), false);
  const events = [], removed = [];
  f.broker.addUpdateListener(event => events.push(event));
  f.broker.addUpdateListener(() => { throw new Error('isolated listener'); });
  const off = f.broker.addUpdateListener(event => removed.push(event));
  await f.broker.watchSession('a');
  await f.broker.watchSession('b');
  const unsub = f.client.sent.filter(item => item[3] === F.UNSUBSCRIBE);
  assert.equal(unsub.length, 2);
  assert.deepEqual(unsub[0][1], await B.topicIdFor(channelKey, 'session:a:messages'));
  assert.deepEqual(unsub[1][1], await B.topicIdFor(channelKey, 'session:a:meta'));
  off(); await deliver(f, {total_count: 3});
  assert.equal(events.length, 1); assert.equal(removed.length, 0);
  f.broker.close(); assert.equal(f.broker.hasGrant(), false);
});

test('inactive topics are recycled across more than 35 sessions and old sessions can reopen', async t => {
  for (const mode of ['watchSession', 'fetchOnce']) {
    await t.test(mode, async t => {
      const f = await fixture('board:summary');
      t.after(() => f.broker.close());
      for (const topic of ['board:sessions', 'board:approvals']) await f.broker.subscribe(topic);
      for (const topic of ['board:summary', 'board:sessions', 'board:approvals']) {
        await deliver({ ...f, topic }, { state: topic });
      }
      const open = async (sid, reply) => {
        const topic = `session:${sid}:messages`, json = { messages: [reply] };
        let fetched;
        if (mode === 'watchSession') await f.broker.watchSession(sid);
        else fetched = f.broker.fetchOnce(topic);
        await deliver({ ...f, topic }, json);
        if (fetched) assert.deepEqual(await fetched, json);
        assert.deepEqual(f.broker.getCachedJson(topic), json);
        assert.equal(f.broker.isTopicLive(topic), true);
        assert.ok(f.broker.stats().topics <= C.MAX_BROKER_DEMAND_TOPICS);
      };
      for (let i = 0; i < Math.max(36, C.MAX_BROKER_DEMAND_TOPICS + 4); i++) {
        await open(`recycle-${i}`, `reply-${i}`);
        if (mode === 'fetchOnce' && i === C.MAX_BROKER_DEMAND_TOPICS - 4) {
          // A cache hit refreshes LRU order; the next insertion must evict session 1, not 0.
          assert.deepEqual(await f.broker.fetchOnce('session:recycle-0:messages'), { messages: ['reply-0'] });
        }
        if (mode === 'fetchOnce' && i === C.MAX_BROKER_DEMAND_TOPICS - 3) {
          assert.deepEqual(f.broker.getCachedJson('session:recycle-0:messages'), { messages: ['reply-0'] });
          assert.equal(f.broker.getCachedJson('session:recycle-1:messages'), undefined);
        }
      }
      assert.equal(f.broker.getCachedJson('session:recycle-1:messages'), undefined);
      assert.ok(f.broker.stats().resets > 0);
      assert.equal(f.broker.stats().topics, C.MAX_BROKER_DEMAND_TOPICS);
      for (const topic of ['board:summary', 'board:sessions', 'board:approvals']) {
        assert.deepEqual(f.broker.getCachedJson(topic), { state: topic });
        assert.equal(f.broker.isTopicLive(topic), true);
      }
      await open('recycle-1', 'reopened final reply');
      await open('recycle-new', 'new final reply');
    });
  }
});

test('topic limit still rejects a new subscription when every slot is wanted', async t => {
  const f = await fixture('board:summary');
  t.after(() => f.broker.close());
  for (let i = 1; i < C.MAX_BROKER_DEMAND_TOPICS; i++) await f.broker.subscribe(`session:active-${i}:messages`);
  assert.equal(f.broker.stats().topics, C.MAX_BROKER_DEMAND_TOPICS);
  assert.equal(f.broker.stats().subscriptions, C.MAX_BROKER_DEMAND_TOPICS);
  assert.throws(() => f.broker.subscribe('session:active-overflow:messages'), {
    name: 'RangeError', message: 'too many broker topics',
  });
  assert.equal(f.broker.stats().topics, C.MAX_BROKER_DEMAND_TOPICS);
  assert.equal(f.broker.stats().resets, 0);
  await deliver(f, { state: 'still subscribed' });
  assert.deepEqual(f.broker.getCachedJson(f.topic), { state: 'still subscribed' });
  const pendingTopic = 'session:active-1:messages';
  f.broker.unsubscribe(pendingTopic);
  const fetched = f.broker.fetchOnce(pendingTopic);
  assert.throws(() => f.broker.subscribe('session:active-overflow:messages'), {
    name: 'RangeError', message: 'too many broker topics',
  });
  await deliver({ ...f, topic: pendingTopic }, { messages: ['pending fetch protected'] });
  assert.deepEqual(await fetched, { messages: ['pending fetch protected'] });
  assert.equal(f.broker.stats().resets, 0);
});

test('sliding message tail trims before append, preserves identities and excludes delta controls', async t => {
  for (const topic of ['session:a:messages', 'share:messages']) {
    const f = await fixture(topic, topic.startsWith('share:') ? {scope: S.SHARE} : {});
    t.after(() => f.broker.close());
    await deliver(f, {messages: [{text: 'one'}, {text: 'two'}], window_start: 10, revision: 1});
    const old = f.broker.getCachedJson(topic), rows = old.messages;
    await deliver(f, {delta: true, base_count: 2, base_window_start: 10, trim_head: 1,
      append: [{text: 'three'}], window_start: 11, total: 13, revision: 2}, 2n, K.DELTA);
    assert.equal(f.broker.getCachedJson(topic), old);
    assert.equal(old.messages, rows);
    assert.deepEqual(rows.map(row => row.text), ['two', 'three']);
    assert.equal(old.window_start, 11); assert.equal(old.total, 13);
    assert.equal(old.base_window_start, undefined); assert.equal(old.trim_head, undefined);
  }
});

for (const controls of [{base_window_start: 9}, {base_count: 1}, {trim_head: -1}, {trim_head: 3}, {trim_head: 0.5}, {trim_head: '1'}, {trim_head: null}]) {
  test(`invalid sliding message baseline resyncs without modifying rows: ${JSON.stringify(controls)}`, async t => {
    const f = await fixture('session:a:messages'); t.after(() => f.broker.close());
    await deliver(f, {messages: [{text: 'one'}, {text: 'two'}], window_start: 10});
    await deliver(f, {delta: true, base_count: 2, base_window_start: 10, trim_head: 1,
      append: [{text: 'wrong'}], ...controls}, 2n, K.DELTA);
    assert.deepEqual(f.broker.getCachedJson(f.topic).messages.map(row => row.text), ['one', 'two']);
    assert.equal(f.broker.isTopicLive(f.topic), false);
    assert.equal(f.client.sent.at(-1)[2], 0n);
  });
}

test('sliding message tails accept zero/full trims and legacy start baselines', async t => {
  const f = await fixture('session:a:messages'); t.after(() => f.broker.close());
  await deliver(f, {messages: [1, 2], start: 5});
  await deliver(f, {base_count: 2, base_window_start: 5, trim_head: 0, append: [3]}, 2n, K.DELTA);
  assert.deepEqual(f.broker.getCachedJson(f.topic).messages, [1, 2, 3]);
  await deliver(f, {base_count: 3, base_window_start: 5, trim_head: 3, append: [4], start: 8}, 3n, K.DELTA);
  assert.deepEqual(f.broker.getCachedJson(f.topic).messages, [4]);
});
