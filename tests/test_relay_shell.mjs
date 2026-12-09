// Logic of the relay web shell, without DOM or network: the pairing fragment, device names, outcome
// messages, the status line, the connection's classification and waiting rules, the event-stream parser,
// the response headers, the stream limiter and the image cache. The end-to-end behaviour over the real
// protocol core and the Python agent is in tests/test_net_relay.mjs.

import test from 'node:test';
import assert from 'node:assert/strict';
import * as R from '../web/src/relay/index.js';
import { ImageCache } from '../web/src/net/images.js';
import { RelayHeaders } from '../web/src/net/response.js';
import { EventStreamParser } from '../web/src/net/sse.js';
import { StreamLimiter } from '../web/src/net/streams.js';
import { COPY } from '../web/src/remote/copy.js';
import { createComputerPool } from '../web/src/remote/computer-pool.js';
import { BACKOFF, RelayConnection, backoffDelay, classifyClose } from '../web/src/remote/connection.js';
import { LinkUnreachable, relayEndpoint } from '../web/src/remote/link.js';
import {
  PairingFlow, cleanDeviceName, defaultDeviceName, formatRemaining, outcomeKey, pairingOutcome, parsePairingFragment,
} from '../web/src/remote/pairing.js';
import { chooseActive, listRecords, recordProblem } from '../web/src/remote/records.js';
import { describeStatus } from '../web/src/remote/status.js';

const { ErrorCode } = R;
const A = R.b64urlEncode(new Uint8Array(32).fill(7));
const S = R.b64urlEncode(new Uint8Array(16).fill(9));

test('relay computer pool coalesces summary reads and pauses hidden probes', async (t) => {
  let now = 100000;
  t.mock.method(Date, 'now', () => now);
  const doc = {visibilityState: 'visible'};
  const win = {
    setInterval(fn, ms) { assert.equal(ms, 60000); return (this.probe = fn); },
    clearInterval(fn) { assert.equal(fn, this.probe); this.probe = null; },
  };
  const requests = [];
  let finish;
  const primaryTransport = {
    request(path, options) {
      if (options.method === 'POST') return Promise.resolve({ok: true});
      requests.push({path, signal: options.signal});
      return new Promise((resolve) => { finish = resolve; });
    },
    dispose() {},
  };
  const pool = createComputerPool({
    doc, win, endpoint: 'wss://test.invalid/v1/client',
    primaryConnection: {status: {state: 'connected'}, start() {}, stop() {}, subscribe() {}},
    primaryTransport, net: {use() {}}, keys: {get: async () => null},
  });
  t.after(() => pool.dispose());
  const {privateKey} = await crypto.subtle.generateKey({name: 'ECDSA', namedCurve: 'P-256'}, false, ['sign', 'verify']);
  const publicKey = Uint8Array.of(4, ...new Uint8Array(64));
  const record = (id) => ({agentId: id, slug: id, agentPublic: publicKey, devicePublic: publicKey, devicePrivateKey: privateKey});
  const a = record('alpha'), b = record('beta');
  pool.init(a, [a, b]);
  await pool.switchTo(b.agentId);
  win.probe();
  const pending = pool.syncBackgroundMetrics(a.agentId);
  assert.deepEqual(requests.map(({path}) => path), ['/api/summary']);
  finish({ok: true, json: async () => ({
    total_count: 8, active_running_count: 2, running_count: 4, unread_count: 3,
    pending_count: 1, needs_action_count: 2, attention_count: 3,
  })});
  await pending;
  const alpha = pool.list().find(({id}) => id === a.agentId);
  assert.deepEqual([alpha.totalCount, alpha.runningCount, alpha.unreadCount, alpha.pendingCount, alpha.attentionCount],
    [8, 2, 3, 1, 3]);
  now += 54999;
  win.probe();
  assert.equal(requests.length, 1);

  now += 1;
  doc.visibilityState = 'hidden';
  win.probe();
  assert.equal(requests.length, 1);
  pool.pauseBackgroundProbes();
  assert.equal(win.probe, null);
  doc.visibilityState = 'visible';
  pool.resumeBackgroundProbes();
  win.probe();
  assert.equal(requests.length, 2);
  pool.pauseBackgroundProbes();
  assert.equal(requests.at(-1).signal.aborted, true);
  finish({ok: false, status: 404});
  await new Promise(setImmediate);
  assert.equal(requests.length, 2, 'an interrupted summary cannot start a fallback list request');
});

test('relay pool discards paused and removed probes without AbortController and restarts the empty pool timer on bind', async (t) => {
  const abortDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'AbortController');
  Object.defineProperty(globalThis, 'AbortController', {configurable: true, value: undefined});
  t.after(() => Object.defineProperty(globalThis, 'AbortController', abortDescriptor));

  const {privateKey} = await crypto.subtle.generateKey({name: 'ECDSA', namedCurve: 'P-256'}, false, ['sign', 'verify']);
  const publicKey = Uint8Array.of(4, ...new Uint8Array(64));
  const record = (id) => ({agentId: id, slug: id, agentPublic: publicKey, devicePublic: publicKey, devicePrivateKey: privateKey});
  const a = record('alpha'), b = record('beta');
  const requests = [];
  const win = {
    probe: null,
    setInterval(fn, ms) { assert.equal(ms, 60000); return (this.probe = fn); },
    clearInterval(fn) { assert.equal(fn, this.probe); this.probe = null; },
  };
  const pool = createComputerPool({
    win, doc: {visibilityState: 'visible'}, endpoint: 'wss://test.invalid/v1/client',
    primaryConnection: {status: {state: 'connected'}, start() {}, stop() {}, subscribe() {}},
    primaryTransport: {
      request(path, options) {
        if (options.method === 'POST') return Promise.resolve({ok: true});
        assert.equal('signal' in options, false);
        return new Promise((finish) => requests.push({path, finish}));
      },
      dispose() {},
    },
    net: {use() {}}, keys: {get: async () => null, delete: async () => {}},
    unlock: async ({slug}) => record(slug),
  });
  t.after(() => pool.dispose());
  pool.init(a, [a, b]);
  await pool.switchTo(b.agentId);

  win.probe();
  const paused = pool.syncBackgroundMetrics(a.agentId);
  pool.pauseBackgroundProbes();
  pool.resumeBackgroundProbes();
  win.probe();
  const removed = pool.syncBackgroundMetrics(a.agentId);
  requests[0].finish({ok: false, status: 404});
  await paused;
  assert.deepEqual(requests.map(({path}) => path), ['/api/summary', '/api/summary']);
  assert.strictEqual(pool.syncBackgroundMetrics(a.agentId), removed, 'the old probe cannot clear a replacement probe');

  await pool.remove(a.agentId);
  requests[1].finish({ok: false, status: 403});
  await removed;
  assert.equal(requests.length, 2, 'a removed peer cannot start a fallback read');
  assert.ok(win.probe);
  await pool.remove(b.agentId);
  assert.equal(win.probe, null, 'no timer remains after the last peer is removed');
  await pool.bind({slug: 'gamma', pin: '123456'});
  assert.ok(win.probe, 'binding into an empty, unpaused pool restores the timer');
  pool.pauseBackgroundProbes();
  await pool.remove('gamma');
  await pool.bind({slug: 'delta', pin: '123456'});
  assert.equal(win.probe, null, 'binding preserves the paused state');
});

// ----- pairing page logic --------------------------------------------------------------------------------

test('the pairing fragment follows the strict rules of specification 5.1', () => {
  const good = parsePairingFragment(`#v=1&a=${A}&s=${S}`);
  assert.equal(good.ok, true);
  assert.equal(good.fragment, `v=1&a=${A}&s=${S}`);
  assert.deepEqual([...good.agentId], [...new Uint8Array(32).fill(7)]);
  assert.equal(parsePairingFragment(`#s=${S}&v=1&a=${A}`).ok, true, 'any order');
  assert.equal(parsePairingFragment(`#v=1&a=${A}&s=${S}&x=future`).ok, true, 'unknown keys are ignored');
  for (const [hash, problem] of [
    ['', 'missing'], ['#', 'missing'], [undefined, 'missing'],
    [`#v=1&a=${A}`, 'malformed'], [`#v=1&s=${S}`, 'malformed'], [`#a=${A}&s=${S}`, 'malformed'],
    [`#v=1&v=1&a=${A}&s=${S}`, 'malformed'], [`#v=1&a=${A}&a=${A}&s=${S}`, 'malformed'],
    [`#v=1&a=${A}=&s=${S}`, 'malformed'], [`#v=1&a=${A.slice(0, -1)}&s=${S}`, 'malformed'],
    [`#v=1&a=${A}&s=${S}A`, 'malformed'], [`#v=1&a=${A}&s=${S.slice(0, -1)}B`, 'malformed'],
    [`#v=x&a=${A}&s=${S}`, 'malformed'], [`#v=1&a=${A}&s=${S}&`, 'malformed'], ['#garbage', 'malformed'],
    [`#v=2&a=${A}&s=${S}`, 'version'],
  ]) {
    assert.deepEqual(parsePairingFragment(hash), { ok: false, problem }, String(hash));
  }
});

test('the default device name is "机型 · 浏览器"', () => {
  const ua = {
    iphoneSafari: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1',
    iphoneWeChat: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.50(0x18003237) NetType/WIFI Language/zh_CN',
    androidChrome: 'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
    androidLark: 'Mozilla/5.0 (Linux; Android 14; V2309A) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36 Lark/7.30.0 LarkLocale/zh_CN',
    iosChrome: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0 Mobile/15E148 Safari/604.1',
    ipadOS: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15',
  };
  assert.equal(defaultDeviceName(ua.iphoneSafari), 'iPhone · Safari');
  assert.equal(defaultDeviceName(ua.iphoneWeChat), 'iPhone · 微信');
  assert.equal(defaultDeviceName(ua.androidChrome), 'Android 手机 · Chrome');
  assert.equal(defaultDeviceName(ua.androidLark), 'Android 手机 · 飞书');
  assert.equal(defaultDeviceName(ua.iosChrome), 'iPhone · Chrome');
  assert.equal(defaultDeviceName(ua.ipadOS), 'Mac · Safari');
  assert.equal(defaultDeviceName(ua.ipadOS, { touch: true }), 'iPad · Safari');
  assert.equal(defaultDeviceName(''), '浏览器');
  for (const name of Object.values(ua).map((u) => defaultDeviceName(u))) assert.equal(cleanDeviceName(name), name, 'always a valid name');
});

test('device names are cleaned and checked against the protocol rules', () => {
  assert.equal(cleanDeviceName('  张三的   iPhone '), '张三的 iPhone');
  assert.equal(cleanDeviceName('一'.repeat(32)), '一'.repeat(32), '96 bytes');
  assert.equal(cleanDeviceName('一'.repeat(33)), null);
  for (const bad of ['', '   ', 'a\u0000b', 'a\u0085b', '\ud800', null, 42]) assert.equal(cleanDeviceName(bad), null, JSON.stringify(bad));
  assert.equal(formatRemaining(120), '2:00');
  assert.equal(formatRemaining(61.2), '1:02');
  assert.equal(formatRemaining(0.4), '0:01');
  assert.equal(formatRemaining(-3), '0:00');
});

test('every outcome has its message and says whether the same QR code is worth retrying', () => {
  const err = (code, authenticated = true) => Object.assign(new R.RelayProtocolError(code), { authenticated });
  const cases = [
    [err(ErrorCode.PAIRING_REJECTED), 'pairing_rejected', true],
    [err(ErrorCode.PAIRING_UNCONFIRMED), 'pairing_unconfirmed', true],
    [err(ErrorCode.PAIRING_INVALID, false), 'pairing_invalid', false],
    [err(ErrorCode.PAIRING_SUPERSEDED), 'pairing_superseded', false],
    [err(ErrorCode.DEVICE_LIMIT, false), 'device_limit', false],
    [err(ErrorCode.AGENT_OFFLINE, false), 'agent_offline', true],
    [err(ErrorCode.RATE_LIMITED, false), 'busy', true],
    [err(ErrorCode.TOO_MANY_CLIENTS, false), 'busy', true],
    [err(ErrorCode.QUOTA_EXCEEDED, false), 'quota', false],
    [err(ErrorCode.UNSUPPORTED_VERSION, false), 'unsupported_version', false],
    [err(ErrorCode.PAIRING_FAILED, false), 'tampered', true],
    [err(ErrorCode.DECRYPT_FAILED), 'tampered', true],
    [err(ErrorCode.TIMEOUT, false), 'timeout', true],
    [err(ErrorCode.CANCELLED), 'cancelled', true],
    [err(ErrorCode.SHUTDOWN, false), 'failed', true],
    [new LinkUnreachable(1006), 'unreachable', true],
    [Object.assign(new Error('QuotaExceededError'), { storageFailure: true }), 'storage', false],
    [new TypeError('boom'), 'failed', true],
  ];
  const keys = new Set();
  for (const [error, key, retry] of cases) {
    const outcome = pairingOutcome(error);
    assert.deepEqual([outcome.key, outcome.retry], [key, retry], key);
    assert.deepEqual([outcome.title, outcome.body], COPY.outcome[key]);
    assert.equal(outcomeKey(error), key);
    keys.add(key);
  }
  assert.deepEqual([...keys].sort(), Object.keys(COPY.outcome).sort(), 'every message is reachable');
  // The wording the specification suggests (section 12).
  assert.equal(COPY.outcome.pairing_invalid[0], '二维码已失效，请在电脑上刷新');
  assert.equal(COPY.outcome.pairing_rejected[0], '电脑端拒绝了这次配对');
  assert.equal(COPY.outcome.pairing_unconfirmed[0], '未在电脑上确认');
  assert.equal(COPY.outcome.pairing_superseded[0], '这个二维码已被另一台设备使用，请在电脑上刷新');
  assert.equal(COPY.outcome.agent_offline[0], '电脑不在线');
  assert.equal(COPY.reason.revoked, '该设备已被电脑移除，请重新扫码配对');
});

test('the pairing flow reports a store that cannot save as a storage problem, and refuses bad names', async () => {
  const fakeClient = {
    closed: [],
    async pair(fragment, name, { onConfirmationRequired }) {
      onConfirmationRequired({ code: 42917, display: '042 917', timeoutSeconds: 120 });
      await this.store.put({ agentId: 'x' });
      return {};
    },
    async close(code) { this.closed.push(code); },
    async tick() {},
  };
  const failing = { put: async () => { throw new DOMException('full', 'QuotaExceededError'); }, get: async () => null, list: async () => [], delete: async () => true };
  let now = 1000;
  const flow = new PairingFlow({
    fragment: `v=1&a=${A}&s=${S}`, store: failing, now: () => now, persist: async () => true,
    openLink: async ({ store }) => { fakeClient.store = store; return { client: fakeClient }; },
  });
  const seen = [];
  flow.subscribe((state, view) => { seen.push(state); if (state === 'confirm') { now += 30000; assert.equal(Math.round(flow.remaining()), 90); assert.equal(view.display, '042 917'); } });
  await assert.rejects(flow.start(''), TypeError);
  assert.equal(flow.state, 'ready');
  await flow.start('我的手机');
  assert.deepEqual(seen, ['connecting', 'confirm', 'failed']);
  assert.equal(flow.view.outcome.key, 'storage');
  assert.equal(flow.remaining(), null);
  assert.deepEqual(fakeClient.closed, [ErrorCode.SHUTDOWN]);
});

// ----- status and connection rules -----------------------------------------------------------------------

test('close codes map to the reasons the page shows, with backoff per reason', () => {
  assert.equal(classifyClose(ErrorCode.REVOKED, { authenticated: true }), 'revoked');
  assert.equal(classifyClose(ErrorCode.DEVICE_NOT_RECOGNIZED, { authenticated: true }), 'revoked');
  assert.equal(classifyClose(ErrorCode.REVOKED, { authenticated: false }), 'interrupted', 'an unauthenticated claim changes nothing (T18)');
  assert.equal(classifyClose(ErrorCode.DEVICE_NOT_RECOGNIZED, { authenticated: false }), 'interrupted');
  assert.equal(classifyClose(ErrorCode.REKEY), 'rekey');
  assert.equal(classifyClose(ErrorCode.REPLACED), 'rekey');
  assert.equal(classifyClose(ErrorCode.AGENT_OFFLINE), 'offline');
  assert.equal(classifyClose(ErrorCode.QUOTA_EXCEEDED), 'quota');
  assert.equal(classifyClose(ErrorCode.RATE_LIMITED), 'busy');
  assert.equal(classifyClose(ErrorCode.TOO_MANY_CLIENTS), 'busy');
  for (const code of [ErrorCode.DECRYPT_FAILED, ErrorCode.REPLAY_OR_REORDER, ErrorCode.HANDSHAKE_FAILED, ErrorCode.BAD_KEY]) {
    assert.equal(classifyClose(code), 'tampered');
  }
  assert.equal(classifyClose(ErrorCode.UNSUPPORTED_VERSION), 'outdated');
  assert.equal(classifyClose(ErrorCode.SHUTDOWN, { opened: false }), 'unreachable');
  assert.equal(classifyClose(ErrorCode.TIMEOUT), 'interrupted');
  assert.equal(backoffDelay('rekey', 1), 0, 'rekey reconnects at once');
  assert.ok(backoffDelay('rekey', 2, () => 0.5) > 0, 'but not in a tight loop');
  assert.equal(backoffDelay('interrupted', 1, () => 0.5), 1);
  assert.equal(backoffDelay('interrupted', 4, () => 0.5), 8);
  assert.equal(backoffDelay('interrupted', 20, () => 0.5), 30, 'capped');
  assert.equal(backoffDelay('offline', 1, () => 0.5), 5);
  assert.ok(Math.abs(backoffDelay('offline', 1, () => 0) - 4) < 1e-9 && Math.abs(backoffDelay('offline', 1, () => 1) - 6) < 1e-9, '±20 % jitter');
  assert.equal(backoffDelay('quota', 3, () => 0.5), 900);
  for (const reason of Object.keys(BACKOFF)) assert.ok(COPY.reason[reason], `a message for ${reason}`);
});

test('the status line says relay, computer and state; the banner explains problems', () => {
  const base = { state: 'connected', reason: null, agentOnline: true, agentName: 'Mac mini', retryAt: null };
  assert.deepEqual(describeStatus(base), { tone: 'ok', line: '经中继连接 · Mac mini · 已连接', agent: '电脑在线', detail: null, retry: false });
  const offline = describeStatus({ ...base, state: 'waiting', reason: 'offline', agentOnline: false, retryAt: 10000 }, { now: 3000 });
  assert.equal(offline.tone, 'error');
  assert.equal(offline.agent, '电脑不在线');
  assert.equal(offline.detail, `${COPY.reason.offline}（7 秒后重试）`);
  assert.equal(offline.retry, true);
  assert.equal(offline.line, '经中继连接 · Mac mini · 电脑不在线');
  const rekey = describeStatus({ ...base, state: 'waiting', reason: 'rekey', agentName: null }, { agentName: '书房的 Mac' });
  assert.deepEqual([rekey.tone, rekey.retry, rekey.line], ['busy', false, '经中继连接 · 书房的 Mac · 已断开，正在重试']);
  const revoked = describeStatus({ ...base, state: 'stopped', reason: 'revoked', agentOnline: null });
  assert.deepEqual([revoked.tone, revoked.detail, revoked.agent], ['error', '该设备已被电脑移除，请重新扫码配对', '电脑状态未知']);
  assert.equal(describeStatus({ state: 'idle', reason: null, agentOnline: null }).line, '经中继连接 · 我的电脑 · 准备连接…');
});

test('whenConnected: waits while connecting, times out, aborts, and fails at once when it cannot help', async () => {
  const timers = { setTimeout, clearTimeout, setInterval, clearInterval };
  const connection = new RelayConnection({ url: 'wss://x/v1/client', store: new R.MemoryKeyStore(), WebSocket: class {}, timers });
  await assert.rejects(connection.whenConnected({ timeoutMs: 20 }), /timed out/);
  const controller = new AbortController();
  const waiting = connection.whenConnected({ signal: controller.signal, wait: true });
  controller.abort();
  await assert.rejects(waiting, (err) => err.name === 'AbortError');
  const forever = connection.whenConnected({ wait: true });
  connection.stop('unpaired');
  await assert.rejects(forever, /stopped: unpaired/);
  await assert.rejects(connection.whenConnected(), /stopped/);
  assert.equal(connection.status.terminal, true);
  connection.start('ignored');
  assert.equal(connection.status.reason, 'unpaired', 'a stopped connection stays stopped');
  const noCrypto = new RelayConnection({ url: 'wss://x/v1/client', store: new R.MemoryKeyStore(), cryptoAvailable: () => false });
  noCrypto.start(A);
  assert.deepEqual([noCrypto.status.state, noCrypto.status.reason], ['stopped', 'crypto']);
  assert.equal(relayEndpoint({ protocol: 'https:', host: 'relay.example.cn' }), 'wss://relay.example.cn/v1/client');
  assert.equal(relayEndpoint({ protocol: 'https:', host: 'jofun.net', pathname: '/tower/' }), 'wss://jofun.net/tower/v1/client');
  assert.equal(relayEndpoint({ protocol: 'https:', host: 'jofun.net', pathname: '/tower/pair' }), 'wss://jofun.net/tower/v1/client');
  assert.equal(relayEndpoint({ protocol: 'http:', host: '127.0.0.1:8080' }), 'ws://127.0.0.1:8080/v1/client');
});

test('pairing records: usable or not, and which computer to show', async () => {
  const identity = await R.generateIdentity();
  const point = new Uint8Array(65); point[0] = 4;
  const record = (agentId, pairedAt) => ({ agentId, agentPublic: point, devicePublic: identity.publicRaw, devicePrivateKey: identity.privateKey, pairedAt, agentName: agentId });
  assert.equal(recordProblem(record('a', 1)), null);
  assert.equal(recordProblem(null), 'unpaired');
  assert.equal(recordProblem({ ...record('a', 1), devicePrivateKey: null }), 'keyLost');
  assert.equal(recordProblem({ ...record('a', 1), devicePrivateKey: {} }), 'keyLost');
  assert.equal(recordProblem({ ...record('a', 1), agentPublic: new Uint8Array(33) }), 'keyLost');
  const publicOnly = (await crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, true, ['sign', 'verify'])).publicKey;
  assert.equal(recordProblem({ ...record('a', 1), devicePrivateKey: publicOnly }), 'keyLost');
  const store = new R.MemoryKeyStore();
  for (const r of [record('old', 1), record('new', 3), record('mid', 2)]) await store.put(r);
  const records = await listRecords(store);
  assert.deepEqual(records.map((r) => r.agentId), ['new', 'mid', 'old']);
  const storage = (value) => ({ getItem: () => value, setItem() {}, removeItem() {} });
  assert.equal(chooseActive(records, storage('mid')).agentId, 'mid');
  assert.equal(chooseActive(records, storage('gone')).agentId, 'new', 'falls back to the most recently paired');
  assert.equal(chooseActive(records, { getItem() { throw new Error('private mode'); } }).agentId, 'new');
  assert.equal(chooseActive([], storage(null)), null);
});

// ----- transport pieces ----------------------------------------------------------------------------------

test('text/event-stream parsing follows the HTML standard', () => {
  const events = [], retries = [];
  const parser = new EventStreamParser({ onEvent: (e) => events.push(e), onRetry: (ms) => retries.push(ms) });
  parser.push('﻿data: a\r');
  parser.push('\ndata:b\n\n');                       // CRLF split across pieces; no space after the colon
  parser.push(': comment\nid: 9\nevent: tick\ndata\ndata:  x\n\n');
  parser.push('retry: 1500\nretry: 2x\nid: a\u0000b\ndata: y\r\r');
  parser.push('event: only\n\n');                    // no data: nothing dispatched
  parser.push('data: tail');
  parser.end();                                      // unterminated: dropped
  assert.deepEqual(events, [
    { type: 'message', data: 'a\nb', lastEventId: '' },
    { type: 'tick', data: '\n x', lastEventId: '9' },
    { type: 'message', data: 'y', lastEventId: '9' },
  ]);
  assert.deepEqual(retries, [1500]);
  assert.equal(parser.lastEventId, '9');
  const empty = [];
  const second = new EventStreamParser({ onEvent: (e) => empty.push(e), lastEventId: '4' });
  second.push('data:\n\n');
  assert.deepEqual(empty, [{ type: 'message', data: '', lastEventId: '4' }], 'an empty data field still dispatches');
});

test('response headers are case-insensitive and iterate like Headers', () => {
  const headers = new RelayHeaders([['content-type', 'application/json'], ['cache-control', 'no-store']]);
  assert.equal(headers.get('Content-Type'), 'application/json');
  assert.equal(headers.get('CONTENT-TYPE'), 'application/json');
  assert.equal(headers.get('x-missing'), null);
  assert.equal(headers.has('Cache-Control'), true);
  assert.deepEqual([...headers], [['cache-control', 'no-store'], ['content-type', 'application/json']]);
  assert.deepEqual([...headers.keys()], ['cache-control', 'content-type']);
  assert.deepEqual([...headers.values()], ['no-store', 'application/json']);
  const seen = [];
  headers.forEach((value, name) => seen.push(`${name}=${value}`));
  assert.deepEqual(seen, ['cache-control=no-store', 'content-type=application/json']);
});

test('the stream limiter is FIFO, honours abort and never exceeds its limit', async () => {
  const limiter = new StreamLimiter(2);
  const a = await limiter.acquire(), b = await limiter.acquire();
  const order = [];
  const c = limiter.acquire().then((release) => { order.push('c'); return release; });
  const controller = new AbortController();
  const d = limiter.acquire(controller.signal);
  const e = limiter.acquire().then((release) => { order.push('e'); return release; });
  assert.deepEqual([limiter.active, limiter.waiting], [2, 3]);
  controller.abort();
  await assert.rejects(d, (err) => err.name === 'AbortError');
  a();
  a();                                            // releasing twice frees one slot only
  const releaseC = await c;
  assert.deepEqual(order, ['c']);
  b();
  const releaseE = await e;
  assert.deepEqual(order, ['c', 'e']);
  releaseC(); releaseE();
  assert.equal(limiter.active, 0);
});

function fakeImages({ fail = new Set(), ...options } = {}) {
  const made = [], revoked = [], fetched = [], shown = new Set();
  let now = 0, n = 0;
  const timers = { setTimeout: () => 1, clearTimeout() {} };
  const document = {
    querySelectorAll: () => [...shown].map((url) => ({ getAttribute: (name) => (name === 'src' ? url : null) })),
  };
  const cache = new ImageCache({
    URL: { createObjectURL: (blob) => { const url = `blob:test/${++n}`; made.push([url, blob.size]); return url; }, revokeObjectURL: (url) => revoked.push(url) },
    fetchImage: async (path) => {
      fetched.push(path);
      if (fail.has(path)) return { ok: false, status: 404 };
      return { ok: true, blob: async () => new Blob([new Uint8Array(path.length)]) };
    },
    now: () => now, document, timers, observe: false, ...options,
  });
  return { cache, made, revoked, fetched, shown, advance: (ms) => { now += ms; } };
}

test('images: fetched once, cached addresses are synchronous, non-board addresses are never fetched', async () => {
  const { cache, fetched } = fakeImages({ fail: new Set(['/api/missing.png']) });
  const first = cache.get('/api/a.png');
  assert.ok(first instanceof Promise);
  const shared = cache.get('/api/a.png');
  assert.equal(shared, first, 'a fetch in flight is shared');
  const url = await first;
  assert.equal(cache.get('/api/a.png'), url, 'then the address itself, synchronously');
  assert.deepEqual(fetched, ['/api/a.png']);
  assert.equal(await cache.get('/api/missing.png'), cache.broken());
  await cache.get('/api/missing.png');
  assert.deepEqual(fetched, ['/api/a.png', '/api/missing.png', '/api/missing.png'], 'failures are not cached');
  for (const other of ['https://example.com/x.png', 'api/a.png', '/assets/x.png', '//evil.example/x', null]) {
    assert.equal(cache.get(other), cache.broken(), String(other));
  }
  assert.equal(cache.get('data:image/png;base64,AA'), 'data:image/png;base64,AA');
  assert.equal(cache.get('blob:https://x/1'), 'blob:https://x/1');
  assert.equal(fetched.length, 3);
});

test('images: unreferenced addresses are revoked over the limits or after a while, shown ones never', async () => {
  const { cache, revoked, shown, advance } = fakeImages({ maxEntries: 2, maxBytes: 1e9, idleMs: 60000 });
  const a = await cache.get('/api/a'), b = await cache.get('/api/bb'), c = await cache.get('/api/ccc');
  shown.add(a);                                    // a is on screen; b and c are not
  cache.sweep();
  assert.deepEqual(revoked, [b], 'over the entry limit: the least recently used unreferenced one goes');
  assert.equal(cache.size, 2);
  advance(59000);
  cache.sweep();
  assert.deepEqual(revoked, [b]);
  advance(2000);
  cache.sweep();
  assert.deepEqual(revoked, [b, c], 'unreferenced for longer than idleMs');
  assert.equal(cache.get('/api/a'), a, 'the shown one stays');
  const again = cache.get('/api/ccc');
  assert.ok(again instanceof Promise, 'a revoked one is fetched again when needed');
  await again;
  const bytes = fakeImages({ maxEntries: 100, maxBytes: 10 });
  await bytes.cache.get('/api/aaaaaa');           // 11 bytes
  bytes.cache.sweep();
  assert.equal(bytes.revoked.length, 1, 'over the byte limit');
  const all = fakeImages();
  const x = await all.cache.get('/api/x');
  const broken = all.cache.broken();
  all.shown.add(x);
  all.cache.dispose();
  assert.deepEqual(all.revoked, [x, broken], 'leaving the page revokes everything');
});
