import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import frontend from './harness/frontend.cjs';
import {createComputerPool} from '../web/src/remote/computer-pool.js';
import {BrokerSubscriber} from '../web/src/remote/broker.js';
import {RelayConnection} from '../web/src/remote/connection.js';
import {ShareRelayConnection} from '../web/src/remote/share-connection.js';
import {generateIdentity} from '../web/src/relay/crypto.js';
import {b64urlEncode} from '../web/src/relay/bytes.js';
import {relayFetch, createRelayTransport} from '../web/src/net/relay.js';
import {BrokerKind as K, BrokerStatus as BS, BrokerScope as S, BrokerSubFlags as F, EnvelopeType as T} from '../web/src/relay/constants.js';
import {sealBrokerBlob, splitBrokerChunks, topicIdFor} from '../web/src/relay/broker_crypto.js';

const agentId = new Uint8Array(32).fill(7), channelId = new Uint8Array(16).fill(9), channelKey = new Uint8Array(32).fill(13);
const turn = () => new Promise(setImmediate);
const utf8 = value => new TextEncoder().encode(JSON.stringify(value));
const grant = (scope = S.OWNER, extra = {}) => ({scope, channelId, channelKey, keyEpoch: 1n, flags: 1, ...extra});
function clientFixture() {
  const sent = [], requests = [];
  return {sent, requests, version: 3,
    sendBrokerSub(...args) { sent.push(args); },
    async request(request) {
      requests.push(request);
      return {status: 200, headers: new Map([['content-type', 'application/json']]),
        body: (async function* () { yield utf8({fallback: true}); })()};
    },
  };
}
async function fixture(scope = S.OWNER) {
  const client = clientFixture(), listeners = new Set();
  const broker = new BrokerSubscriber({agentId, client});
  await client.onChannelKey(grant(scope));
  const connection = {broker, client, agentId, status: {state: 'connected', protocolVersion: 3, maxStreams: 32, session: 1},
    whenConnected: async () => client,
    subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    set(status) { this.status = {...this.status, ...status}; for (const fn of listeners) fn(this.status); },
  };
  const deliver = async (topic, json, seq = 1n, kind = K.SNAPSHOT, extra = {}) => {
    const g = grant(scope, extra), tid = await topicIdFor(g.channelKey, topic);
    const blob = await sealBrokerBlob(g.channelKey, agentId, g.channelId, tid, g.keyEpoch, seq, kind, utf8(json));
    for (const chunk of splitBrokerChunks(blob)) await client.onBrokerEnvelope({type: T.CLIENT_BROKER_DATA,
      channelId: g.channelId, topicId: tid, seq, keyEpoch: g.keyEpoch, kind, ...chunk});
  };
  const cache = async (topic, json) => { await broker.subscribe(topic); await deliver(topic, json); };
  return {broker, client, connection, deliver, cache};
}

test('canonical owner reads and compatibility message cursors use the mirror without any E2EE request', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  const data = {
    'board:summary': {total_count: 3},
    'board:sessions': {sessions: [{session_id: 'a'}], sessions_rev: 'r1', include_archived: false},
    'board:approvals': {approvals: []},
    'session:a:messages': {messages: [{text: 'cached'}], revision: 1, stamp: 'new'},
    'session:a:meta': {session_id: 'a', questions: {questions: []}, followup: {followup: null, outbox: []}, confirmation: {enabled: false}, team: {enabled: true, status: 'running'}},
  };
  for (const [topic, value] of Object.entries(data)) await f.cache(topic, value);
  for (const [path, expected] of [
    ['/api/summary', data['board:summary']],
    ['/api/sessions?detail=slim&include_archived=0&since_rev=r0', data['board:sessions']],
    ['/api/approvals?state=pending', data['board:approvals']],
    ['/api/sessions/a/questions', data['session:a:meta'].questions],
    ['/api/sessions/a/followup', data['session:a:meta'].followup],
    ['/api/sessions/a/confirmation', data['session:a:meta'].confirmation],
    ['/api/sessions/a/team', data['session:a:meta'].team],
  ]) assert.deepEqual(await (await relayFetch(f.connection, path)).json(), expected);
  for (const path of ['/api/sessions/a/messages', '/api/sessions/a/messages?tail=40&pv=3',
    '/api/sessions/a/messages?since=1&ws=0&max_delta=80&tail_fallback=40&rev=1&stamp=old&pv=3']) {
    const response = await relayFetch(f.connection, path);
    const json = await response.json();
    assert.equal(response.status, 200); assert.equal(response.headers.get('content-type'), 'application/json;charset=utf-8');
    assert.equal(json.window_reset, true); assert.equal(json.unchanged, false);
    assert.deepEqual(json.messages, data['session:a:messages'].messages);
  }
  assert.equal(f.client.requests.length, 0);
});

test('two cold readers share one broker request and neither penetrates the source', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  const reads = [relayFetch(f.connection, '/api/sessions/a/messages'), relayFetch(f.connection, '/api/sessions/a/messages')];
  await turn();
  const tid = await topicIdFor(channelKey, 'session:a:messages');
  assert.equal(f.client.sent.filter(([, topic]) => Buffer.from(topic).equals(Buffer.from(tid))).length, 1);
  await f.deliver('session:a:messages', {messages: [{text: 'cold'}]});
  const results = await Promise.all(reads);
  assert.deepEqual(await results[0].json(), await results[1].json());
  assert.equal(f.client.requests.length, 0);
});

test('broker events fan out legacy delta and message pairs, never open /api/events, and detach on close', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  const transport = createRelayTransport({connection: f.connection, document: null, videoStore: null});
  t.after(() => transport.dispose());
  const source = transport.events('/api/events'), second = transport.events('/api/events');
  t.after(() => { source.close(); second.close(); });
  const seen = [], other = []; let opened = 0;
  source.onopen = () => opened++;
  source.addEventListener('delta', event => seen.push(['delta', JSON.parse(event.data)]));
  source.onmessage = event => seen.push(['message', event.data]);
  second.onmessage = event => other.push(event.data);
  await f.cache('board:sessions', {sessions: [{session_id: 'a'}], rev: 'r1'});
  await turn();
  assert.equal(opened, 1); assert.equal(source.readyState, 1);
  assert.deepEqual(seen[0], ['delta', {seq: 1, sids: ['a']}]);
  assert.equal(seen[1][1], 'broker.1.1'); assert.deepEqual(other, ['broker.1.1']);
  source.close();
  await f.deliver('board:sessions', {delta: true, base_rev: 'r1', rev: 'r2', upserts: [], removed: ['a'], order: []}, 2n, K.DELTA);
  assert.equal(seen.length, 2); assert.equal(other.length, 2); assert.equal(f.client.requests.length, 0);
});

test('late CHANNEL_KEY activates events before any source stream and revoke clears event readiness', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  f.broker.reattachClient(f.client);
  const transport = createRelayTransport({connection: f.connection, document: null, videoStore: null}); t.after(() => transport.dispose());
  const source = transport.events('/api/events'); t.after(() => source.close());
  assert.equal(source.readyState, 0);
  await f.client.onChannelKey(grant()); await turn();
  assert.equal(source.readyState, 1); assert.equal(f.client.requests.length, 0);
  await f.client.onChannelKey(grant(S.OWNER, {flags: 2}));
  assert.equal(source.readyState, 0);
});

test('independent share mirror serves only its session, never owner data or another session', async t => {
  const f = await fixture(S.SHARE); t.after(() => f.broker.close());
  await f.cache('share:session', {session: {session_id: 'shared'}});
  await f.cache('share:messages', {messages: [{text: 'shared secret'}]});
  await f.cache('share:meta', {session_id: 'shared', questions: {questions: ['q']}, followup: {followup: null}, confirmation: {enabled: false}});
  for (const path of ['/api/share/session', '/api/share/messages', '/api/sessions/shared/messages', '/api/sessions/shared/questions', '/api/share/confirmation']) {
    const json = await (await relayFetch(f.connection, path)).json(); assert.equal(json.fallback, undefined);
  }
  assert.equal(f.client.requests.length, 0);
  for (const path of ['/api/summary', '/api/sessions', '/api/approvals', '/api/sessions/other/messages', '/api/sessions/other/questions', '/api/sessions/shared/team', '/api/share/team'])
    assert.equal((await (await relayFetch(f.connection, path)).json()).fallback, true);
  assert.equal(f.client.requests.length, 7);
  assert.equal(f.broker.hasGrant(S.OWNER), false);
});

test('writes, search, archive, media and historical windows retain E2EE, as do v2/v1 clients', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  await f.cache('board:sessions', {sessions: []});
  for (const [path, init] of [
    ['/api/sessions', {method: 'POST', body: '{}'}], ['/api/sessions/a/followup', {method: 'POST', body: '{}'}],
    ['/api/sessions/search?q=word'], ['/api/sessions?q=word'], ['/api/sessions?include_archived=1'],
    ['/api/sessions?detail=full'], ['/api/sessions/a/messages?before=40&limit=40&pv=3'],
    ['/api/sessions/a/messages?search=word'], ['/api/sessions/a/images/x'], ['/api/sessions/a/file-raw?path=x'],
    ['/api/approvals?state=all'], ['/api/summary', {method: 'HEAD'}],
  ]) assert.equal((await relayFetch(f.connection, path, init)).status, 200);
  assert.equal(f.client.requests.length, 12);
  for (const version of [2, 1]) {
    f.broker.reattachClient(null); f.client.version = version; f.connection.status.protocolVersion = version;
    assert.equal((await (await relayFetch(f.connection, '/api/sessions')).json()).fallback, true);
  }
  assert.equal(f.client.requests.length, 14);
});

test('cold broker 503 and aborted readers never open an E2EE stream', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  const read = relayFetch(f.connection, '/api/summary');
  const rejected = assert.rejects(read, err => err instanceof TypeError && err.cause?.brokerStatus === BS.MISS_TIMEOUT); await turn();
  await f.client.onBrokerEnvelope({type: T.CLIENT_BROKER_SYNC, channelId, topicId: await topicIdFor(channelKey, 'board:summary'), status: 503, latestSeq: 0n});
  await rejected;
  const controller = new AbortController();
  const aborted = relayFetch(f.connection, '/api/sessions/a/messages', {signal: controller.signal});
  await turn(); controller.abort(); await assert.rejects(aborted, {name: 'AbortError'});
  assert.equal(f.client.requests.length, 0);
});

test('legacy remote message quiet window is device/stamp specific and explicit full reload bypasses it', async () => {
  let now = 100000;
  const context = vm.createContext({Date: {now: () => now}, Tatai: {net: {isRelay: true}},
    selected: 'a', selectionGeneration: 1, tasks: [{session_id: 'a', content_stamp: 'same', status: 'running'}],
    fullReload: false, syncFailed: false, serverMessages: [{text: 'already'}], shownStamp: 'same', shownRevision: 1,
    AbortController, currentComputerEpoch: () => 'mac1', activeConversationCacheScope: () => 'mac1:', findInflightPrefetch: () => null,
    inflightPrefetches: new Map(), prefetchSessionKey: id => id,
    showSync() {}, clearTimeout() {}, setTimeout() {},
  });
  vm.runInContext(frontend.legacy('live-updates.js', 'sync.js'), context);
  vm.runInContext("recentRemoteMessageRead={id:'a',stamp:'same',epoch:'mac1',generation:1,at:100000}; showSync=()=>{}", context);
  // No fetcher is provided: reaching a fetch is observable as syncFailed. A recent read returns cleanly.
  await context.loadMessages(); assert.equal(context.syncFailed, false);
  assert.equal(vm.runInContext("remoteMessageReadIsRecent(recentRemoteMessageRead,'a','changed','mac1',1)", context), false);
  assert.equal(vm.runInContext("remoteMessageReadIsRecent(recentRemoteMessageRead,'a','same','mac2',1)", context), false);
  now += 1500;
  assert.equal(vm.runInContext("remoteMessageReadIsRecent(recentRemoteMessageRead,'a','same','mac1',1)", context), false);
  // Source-level check pins fullReload bypass without requiring unrelated rendering fixtures.
  assert.match(fs.readFileSync(new URL('../web/src/legacy/sync.js', import.meta.url), 'utf8'), /!reloading&&!syncFailed&&isRemoteBoardTransport\(\)&&quiet/);
});

// Real connection lifecycle with fake socket/client; no system browser or local Tower is touched.
for (const Connection of [RelayConnection, ShareRelayConnection]) {
  test(`${Connection.name} attaches before handshake, subscribes fixed topics and clears keys on stop`, async () => {
    const clients = [], sockets = [];
    class Socket { constructor() { sockets.push(this); } close() {} }
    const identity = await generateIdentity();
    const store = {get: async () => ({agentId: b64urlEncode(agentId), agentPublic: identity.publicRaw, devicePublic: identity.publicRaw, devicePrivateKey: identity.privateKey}), delete: async () => {}};
    const timers = {setInterval: () => 1, clearInterval() {}, setTimeout: () => 1, clearTimeout() {}};
    const makeClient = () => {
      const client = {...clientFixture(), tick: async () => {}, close: async () => {},
        async connect() { await this.onChannelKey(grant()); return {agentName: 'Mac', maxStreams: 32}; },
        async connectShare() { await this.onChannelKey(grant(S.SHARE)); return {agentName: 'Mac', maxStreams: 32}; }};
      clients.push(client); return client;
    };
    const connection = new Connection({url: 'wss://test.invalid/v1/client', link: {agentId}, store, timers, makeClient, WebSocket: Socket});
    connection.start(agentId); await turn();
    sockets[0].onopen();
    for (let i=0; i<100 && connection.status.state === 'connecting'; i++) await turn();
    const topics = Connection === RelayConnection ? ['board:summary', 'board:sessions', 'board:approvals'] : ['share:session', 'share:messages', 'share:meta'];
    assert.equal(connection.status.state, 'connected');
    assert.equal(clients[0].sent.length, 3);
    for (let i = 0; i < topics.length; i++) assert.deepEqual(clients[0].sent[i][1], await topicIdFor(channelKey, topics[i]));
    connection.stop(); assert.equal(connection.broker.hasGrant(), false);
    assert.equal(clients[0].sent.filter(item => item[3] === F.UNSUBSCRIBE).length, 3);
  });
}

test('share fragment strings also create a broker before the share handshake', () => {
  const link = `v=1&a=${b64urlEncode(agentId)}&s=${b64urlEncode(new Uint8Array(16).fill(4))}`;
  const connection = new ShareRelayConnection({url: 'wss://test.invalid/v1/client', link});
  assert.ok(connection.broker instanceof BrokerSubscriber);
  connection.stop();
});

test('reattached mirror cannot serve stale data, then resumes from the last sequence without HTTP', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  await f.cache('board:summary', {total_count: 3});
  const next = clientFixture(); f.broker.reattachClient(next); f.connection.client = next;
  f.connection.whenConnected = async () => next;
  await next.onChannelKey(grant());
  const read = relayFetch(f.connection, '/api/summary'); await turn();
  assert.equal(f.broker.isTopicLive('board:summary'), false);
  const tid = await topicIdFor(channelKey, 'board:summary');
  assert.equal(next.sent[0][2], 1n);
  await next.onBrokerEnvelope({type: T.CLIENT_BROKER_SYNC, channelId, topicId: tid, latestSeq: 1n, status: 0});
  assert.deepEqual(await (await read).json(), {total_count: 3});
  assert.equal(next.requests.length, 0); assert.equal(f.client.requests.length, 0);
});

test('background computer badges read the broker mirror without summary or list probes', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  await f.cache('board:summary', {total_count: 9, active_running_count: 2, unread_count: 1, pending_count: 3, attention_count: 4});
  const identity = await generateIdentity();
  const record = id => ({agentId: id, agentName: id, slug: id,
    agentPublic: identity.publicRaw, devicePublic: identity.publicRaw, devicePrivateKey: identity.privateKey});
  const listeners = new Set(), active = {status: {state: 'connected'}, start() {}, stop() {}, subscribe: () => () => {}};
  f.connection.start = () => {}; f.connection.stop = () => {};
  const requested = [], transport = {request: async path => {requested.push(path); return {status: 200, ok: true, json: async () => ({})}; }, dispose() {}};
  const pool = createComputerPool({endpoint: 'wss://test.invalid/v1/client', keys: {}, doc: {visibilityState: 'visible', querySelector: () => null},
    win: {setInterval: () => 1, clearInterval() {}}, primaryConnection: active, primaryTransport: transport,
    tabRelay: {createManagedRelay: () => ({connection: f.connection, transport})}, net: {use() {}},
  });
  t.after(() => pool.dispose());
  pool.subscribe(value => listeners.add(value));
  pool.init(record('active'), [record('active'), record('background')]);
  await turn(); requested.length = 0;
  await pool.syncBackgroundMetrics('background');
  const badge = pool.list().find(item => item.id === 'background');
  assert.deepEqual([badge.totalCount, badge.runningCount, badge.unreadCount, badge.pendingCount, badge.attentionCount], [9, 2, 1, 3, 4]);
  assert.deepEqual(requested, []);
});

test('summary changes carry unknown-session hints rather than falsely excluding the selected session', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  const transport = createRelayTransport({connection: f.connection, document: null, videoStore: null}); t.after(() => transport.dispose());
  const source = transport.events('/api/events'); t.after(() => source.close());
  let hint;
  source.addEventListener('delta', event => { hint = JSON.parse(event.data); });
  await f.cache('board:summary', {total_count: 4});
  assert.equal(hint.sids, null); assert.equal(f.client.requests.length, 0);
});

test('broker read replies serialize immediately so subsequent mirror mutation cannot change an unread body', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  await f.cache('board:sessions', {sessions: [{session_id: 'a'}], rev: 'r1'});
  const response = await relayFetch(f.connection, '/api/sessions');
  await f.deliver('board:sessions', {delta: true, base_rev: 'r1', rev: 'r2', upserts: [{session_id: 'b'}], removed: ['a'], order: ['b']}, 2n, K.DELTA);
  assert.deepEqual((await response.json()).sessions, [{session_id: 'a'}]);
});


test('followup mirror preserves idle and inflight wrappers including queued messages and outbox', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  const queued_messages = [{text: 'queued'}], outbox = [{id: 'pending'}];
  for (const [index, followup] of [null, {status: 'running', prompt: 'continue'}].entries()) {
    const wrapped = {followup, queued_messages, outbox};
    if (index === 0) await f.broker.subscribe('session:a:meta');
    await f.deliver('session:a:meta', {session_id: 'a', followup: wrapped}, BigInt(index + 1));
    const response = await relayFetch(f.connection, '/api/sessions/a/followup');
    assert.equal(response.status, 200);
    const data = await response.json();
    assert.deepEqual(data, wrapped);
    assert.deepEqual(data.queued_messages, queued_messages);
    assert.deepEqual(data.outbox, outbox);
    assert.equal(f.client.requests.length, 0);
  }
});

test('null optional metadata falls back to E2EE instead of returning an HTTP 200 null', async t => {
  for (const scope of [S.OWNER, S.SHARE]) {
    const f = await fixture(scope); t.after(() => f.broker.close());
    const topic = scope === S.OWNER ? 'session:a:meta' : 'share:meta';
    await f.cache(topic, {session_id: 'a', confirmation: null, followup: null});
    for (const suffix of ['confirmation', 'followup']) {
      const path = scope === S.OWNER ? `/api/sessions/a/${suffix}` : `/api/share/${suffix}`;
      const response = await relayFetch(f.connection, path);
      assert.deepEqual(await response.json(), {fallback: true});
    }
    assert.equal(f.client.requests.length, 2);
  }
});

test('background and hover reads never switch the watched session or unsubscribe its topics', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  await f.broker.watchSession('active');
  let watched = 0;
  const watch = f.broker.watchSession.bind(f.broker);
  f.broker.watchSession = (...args) => { watched++; return watch(...args); };
  for (const init of [{brokerWatch: false}, {background: true}, {priority: 'low'}, {brokerWatch: false, priority: 'high'}]) {
    const read = relayFetch(f.connection, '/api/sessions/prefetch/messages?tail=40&pv=3', init);
    await turn();
    await f.deliver('session:prefetch:messages', {messages: ['tail']});
    assert.deepEqual((await (await read).json()).messages, ['tail']);
  }
  assert.equal(watched, 0);
  assert.equal(f.client.sent.filter(row => row[3] === F.UNSUBSCRIBE).length, 0);
  const meta = await topicIdFor(channelKey, 'session:prefetch:meta');
  assert.equal(f.client.sent.some(row => Buffer.from(row[1]).equals(Buffer.from(meta))), false);
  assert.equal(f.client.requests.length, 0);
});

test('explicit metadata, history and final-only messages bypass owner and share mirrors', async t => {
  for (const scope of [S.OWNER, S.SHARE]) {
    const f = await fixture(scope); t.after(() => f.broker.close());
    const prefix = scope === S.OWNER ? '/api/sessions/a' : '/api/share';
    await f.cache(scope === S.OWNER ? 'session:a:messages' : 'share:messages', {messages: ['tail']});
    for (const query of ['include_meta=1', 'before=40', 'final_only=1']) {
      assert.equal((await (await relayFetch(f.connection, `${prefix}/messages?${query}`)).json()).fallback, true);
    }
    assert.equal((await (await relayFetch(f.connection, `${prefix}/messages?include_meta=0`)).json()).fallback, undefined);
    assert.equal(f.client.requests.length, 3);
  }
});

test('older loaded windows stay unchanged for matching version and splice overlapping updates', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  const cached = {messages: ['a', 'b'], window_start: 10, total: 12, stamp: 'same', revision: 3};
  await f.cache('session:a:messages', cached);
  const query = '/api/sessions/a/messages?ws=2&since=12&stamp=same&rev=3&pv=3';
  assert.deepEqual(await (await relayFetch(f.connection, query)).json(), {...cached, messages: [], start: 12,
    window_start: 2, has_more: true, delta: false, unchanged: true, window_reset: false});
  for (const path of [query.replace('stamp=same', 'stamp=old'), query.replace('rev=3', 'rev=2'), query.replace('since=12', 'since=11')]) {
    const json = await (await relayFetch(f.connection, path)).json();
    assert.equal(json.broker_tail_splice, true); assert.equal(json.start, 10); assert.equal(json.window_start, 2);
    assert.equal(json.window_reset, false); assert.deepEqual(json.messages, cached.messages);
  }
  const sameWindow = await (await relayFetch(f.connection, query.replace('ws=2', 'ws=10'))).json();
  assert.equal(sameWindow.window_reset, true); assert.deepEqual(sameWindow.messages, cached.messages);
  assert.equal(f.client.requests.length, 0);
  assert.deepEqual(f.broker.getCachedJson('session:a:messages'), cached);
});

test('history guard supports legacy start and inferred totals in the share mirror', async t => {
  const f = await fixture(S.SHARE); t.after(() => f.broker.close());
  await f.cache('share:messages', {messages: ['tail'], start: 8, stamp: 'same', revision: 2});
  const json = await (await relayFetch(f.connection, '/api/share/messages?ws=0&since=9&stamp=same&rev=2')).json();
  assert.equal(json.unchanged, true); assert.equal(json.window_reset, false);
  assert.equal(json.total, 9); assert.equal(json.has_more, false);
  assert.deepEqual(json.messages, []); assert.equal(f.client.requests.length, 0);
});

test('broker timeout budgets align all reads at 9000ms, retain overrides and never penetrate', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  const budgets = [];
  f.broker.fetchOnce = async (topic, options) => { budgets.push(options.timeoutMs); throw Object.assign(new Error('broker fetch timeout'), {brokerCode: 'timeout'}); };
  for (const init of [{}, {priority: 'low'}, {background: true}, {brokerWatch: false}, {brokerTimeoutMs: 7}])
    await assert.rejects(relayFetch(f.connection, '/api/sessions/a/messages', init), err => err.cause?.brokerCode === 'timeout');
  assert.deepEqual(budgets, [9000, 9000, 9000, 9000, 7]);
  assert.equal(f.client.requests.length, 0);
});

test('real cold fetch deadline rejects without E2EE fallback', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  await assert.rejects(relayFetch(f.connection, '/api/sessions/a/messages', {brokerTimeoutMs: 5}), err => err.cause?.brokerCode === 'timeout');
  assert.equal(f.broker.stats().pendingFetches, 0);
  assert.equal(f.client.requests.length, 0);
});

for(const source of ['live','fetch']){
  test(`expected stamp mismatch accepts ${source} broker snapshots without penetration`,async t=>{
    const f=await fixture();t.after(()=>f.broker.close());
    const topic='session:a:messages';
    if(source==='live')await f.cache(topic,{stamp:'old',revision:1,messages:[{text:'old'}]});
    else f.broker.fetchOnce=async()=>{await f.cache(topic,{stamp:'old',revision:1,messages:[{text:'old'}]});return f.broker.getCachedJson(topic);};
    const response=await relayFetch(f.connection,'/api/sessions/a/messages?tail=40&pv=3',
      {expectedStamp:'new',brokerWatch:false});
    assert.deepEqual((await response.json()).messages,[{text:'old'}]);
    assert.equal(f.client.requests.length,0);
  });
}
test('matching expected stamp retains broker history-page protection',async t=>{
  const f=await fixture();t.after(()=>f.broker.close());
  await f.cache('session:a:messages',{stamp:'new',revision:2,messages:[{text:'tail'}],window_start:80,total:81});
  const response=await relayFetch(f.connection,'/api/sessions/a/messages?since=81&ws=0&rev=2&stamp=new&pv=3',
    {expectedStamp:'new',brokerWatch:false});
  const data=await response.json();
  assert.equal(data.unchanged,true);assert.equal(data.window_reset,false);assert.equal(data.window_start,0);
  assert.equal(f.client.requests.length,0);
});
test('expectedQuestionIds rejects stale empty broker meta cache and falls back to live E2EE',async t=>{
  const f=await fixture();t.after(()=>f.broker.close());
  await f.cache('session:a:meta',{session_id:'a',questions:{connected:true,pending:[]}});
  const staleRes=await relayFetch(f.connection,'/api/sessions/a/questions',{expectedQuestionIds:['q-1']});
  assert.deepEqual(await staleRes.json(),{fallback:true});
  assert.equal(f.client.requests.length,1);

  await f.deliver('session:a:meta',{session_id:'a',questions:{connected:true,pending:[{id:'q-1',questions:[]}]}},2n);
  const freshRes=await relayFetch(f.connection,'/api/sessions/a/questions',{expectedQuestionIds:['q-1']});
  const freshJson=await freshRes.json();
  assert.equal(freshJson.connected,true);
  assert.equal(freshJson.pending.length,1);
  assert.equal(freshJson.pending[0].id,'q-1');
  assert.equal(f.client.requests.length,1);
});


test('explicit cloud refusal or mirror budget failure retains E2EE, other live failures do not', async t => {
  for (const status of [BS.NOT_FOUND, BS.FORBIDDEN, BS.MISS_TIMEOUT, 500]) {
    const f = await fixture(); t.after(() => f.broker.close());
    const read = relayFetch(f.connection, '/api/summary');
    const outcome = status === BS.NOT_FOUND || status === BS.FORBIDDEN
      ? read.then(async response => assert.deepEqual(await response.json(), {fallback: true}))
      : assert.rejects(read, err => err instanceof TypeError && err.cause?.brokerStatus === status);
    await turn();
    await f.client.onBrokerEnvelope({type: T.CLIENT_BROKER_SYNC, channelId,
      topicId: await topicIdFor(channelKey, 'board:summary'), status, latestSeq: 0n});
    await outcome;
    assert.equal(f.client.requests.length, status === BS.NOT_FOUND || status === BS.FORBIDDEN ? 1 : 0);
  }
  const f = await fixture(); t.after(() => f.broker.close());
  f.broker.fetchOnce = async () => { throw new RangeError('mirror budget exceeded'); };
  assert.deepEqual(await (await relayFetch(f.connection, '/api/summary')).json(), {fallback: true});
  f.broker.fetchOnce = async () => { await f.client.onChannelKey(grant(S.OWNER, {flags: 2})); throw new Error('revoked'); };
  assert.deepEqual(await (await relayFetch(f.connection, '/api/summary')).json(), {fallback: true});
  assert.equal(f.client.requests.length, 2);
});

test('tail splice removes incompatible prefix signatures and only a real gap uses E2EE', async t => {
  for (const scope of [S.OWNER, S.SHARE]) {
    const f = await fixture(scope); t.after(() => f.broker.close());
    const topic = scope === S.OWNER ? 'session:a:messages' : 'share:messages';
    const path = scope === S.OWNER ? '/api/sessions/a/messages' : '/api/share/messages';
    const cached = {messages: [{text: 'anchor'}, {text: 'streaming updated'}], window_start: 10,
      total: 12, stamp: 'new', revision: 2, window_sig: 'tail', prefix_sig_v2: 'tail', prefix_sig: 'tail'};
    await f.cache(topic, cached);
    const json = await (await relayFetch(f.connection, `${path}?ws=2&since=12&stamp=old&rev=1`)).json();
    assert.equal(json.broker_tail_splice, true); assert.equal(json.start, 10); assert.equal(json.window_start, 2);
    for (const key of ['window_sig', 'prefix_sig_v2', 'prefix_sig']) assert.equal(Object.hasOwn(json, key), false);
    assert.equal(f.client.requests.length, 0);
    for (const since of [10, 9])
      assert.deepEqual(await (await relayFetch(f.connection, `${path}?ws=2&since=${since}&stamp=old&rev=1`)).json(), {fallback: true});
    assert.equal(f.client.requests.length, 2);
    assert.deepEqual(f.broker.getCachedJson(topic), cached);
  }
});

for (const source of ['live', 'fetch']) {
  for (const [label, expectedQuestionIds, pending, matches] of [
    ['empty expectation rejects old question', [], [{id: 'q-1'}], false],
    ['empty expectation matches closed questions', [], [], true],
    ['extra old id is rejected', ['q-2'], [{id: 'q-1'}, {id: 'q-2'}], false],
    ['invalid id is rejected', [], [{id: ''}], false],
    ['missing pending array is rejected', [], undefined, false],
    ['exact set ignores order', ['q-2', 'q-1'], [{id: 'q-1'}, {id: 'q-2'}], true],
  ]) {
    test(`questions ${source} mirror: ${label}`, async t => {
      const f = await fixture(); t.after(() => f.broker.close());
      const topic = 'session:a:meta', meta = {session_id: 'a', questions: {connected: true, pending}};
      if (source === 'live') await f.cache(topic, meta);
      else f.broker.fetchOnce = async () => { await f.cache(topic, meta); return f.broker.getCachedJson(topic); };
      const data = await (await relayFetch(f.connection, '/api/sessions/a/questions', {expectedQuestionIds})).json();
      assert.equal(data.fallback, matches ? undefined : true);
      assert.equal(f.client.requests.length, matches ? 0 : 1);
    });
  }
}

test('bypassBroker skips even a matching questions mirror without reading broker', async t => {
  const f = await fixture(); t.after(() => f.broker.close());
  await f.cache('session:a:meta', {session_id: 'a', questions: {connected: true, pending: []}});
  f.broker.getCachedJson = () => { throw new Error('must not read broker'); };
  f.broker.fetchOnce = () => { throw new Error('must not fetch broker'); };
  assert.deepEqual(await (await relayFetch(f.connection, '/api/sessions/a/questions',
    {bypassBroker: true, expectedQuestionIds: []})).json(), {fallback: true});
  assert.equal(f.client.requests.length, 1);
});
