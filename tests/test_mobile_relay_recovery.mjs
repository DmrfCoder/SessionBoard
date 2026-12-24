import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import frontend from './harness/frontend.cjs';
import { ErrorCode } from '../web/src/relay/constants.js';
import { generateIdentity } from '../web/src/relay/crypto.js';
import {createComputerPool} from '../web/src/remote/computer-pool.js';
import { RelayConnection } from '../web/src/remote/connection.js';
import { CLOCK_JUMP_WAKE_MS, listenForWake, RECOVERY_GRACE_MS } from '../web/src/remote/recovery.js';
import { ShareRelayConnection } from '../web/src/remote/share-connection.js';
import { connectionIndicator, describeStatus, isRecoveryBuffered } from '../web/src/remote/status.js';
import { formatTabTitle } from '../web/src/tab-badge.js';

const turn = () => new Promise(setImmediate);

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return {promise, resolve};
}

function fakeTimers() {
  const timeouts = new Set();
  const intervals = new Set();
  return {
    setTimeout(fn, ms) {
      const handle = {fn, ms};
      timeouts.add(handle);
      return handle;
    },
    clearTimeout: (handle) => timeouts.delete(handle),
    runTimeout(ms) {
      const next = [...timeouts].find((handle) => handle.ms === ms);
      assert.ok(next, `expected timeout at ${ms} ms`);
      timeouts.delete(next);
      next.fn();
    },
    hasTimeout: (ms) => [...timeouts].some((handle) => handle.ms === ms),
    setInterval(fn) { intervals.add(fn); return fn; },
    clearInterval: (fn) => intervals.delete(fn),
    tick: () => { for (const fn of intervals) fn(); },
  };
}

async function fixture(Connection, options = {}) {
  const identity = await generateIdentity();
  const store = {
    get: async () => ({agentId: 'agent', agentPublic: identity.publicRaw, devicePublic: identity.publicRaw, devicePrivateKey: identity.privateKey}),
    delete: async () => {},
  };
  const timers = fakeTimers();
  const sockets = [];
  const clients = [];
  class Socket {
    constructor() { sockets.push(this); }
    open() { this.onopen(); }
    fail() { this.onclose({code: 1006}); }
    close() {
      this.closed = true;
      this.onclose?.({code: 1000});
    }
  }
  const makeClient = () => {
    const handshake = deferred();
    const probe = deferred();
    const connect = () => handshake.promise;
    const client = {
      connect, connectShare: connect, phase: 'open', ticks: 0, probes: 0, probeResult: probe,
      accept: () => handshake.resolve({agentName: 'Mac', maxStreams: 16}),
      probe: () => { client.probes++; return probe.promise; },
      tick: async () => { client.ticks++; },
      close: async () => { client.phase = 'closed'; },
    };
    clients.push(client);
    return client;
  };
  const connection = new Connection({
    url: 'wss://test.invalid/v1/client?token=diagnostic-secret', link: 'share-secret',
    passcode: 'passcode-secret', nickname: 'nickname-secret',
    store, WebSocket: Socket, timers, makeClient, random: () => 0.5, ...options,
  });
  const accept = async () => {
    sockets.at(-1).open();
    await turn();
    clients.at(-1).accept();
    await turn();
  };
  connection.start('agent');
  await turn();
  return {connection, timers, sockets, clients, accept};
}

for (const Connection of [RelayConnection, ShareRelayConnection]) {
  test(`${Connection.name}: a hidden tab ticks through 60 seconds of timer throttling`, async (t) => {
    let now = 100000;
    t.mock.method(Date, 'now', () => now);
    const {connection, timers, sockets, clients, accept} = await fixture(Connection, {isHidden: () => true});
    t.after(() => connection.stop());
    await accept();
    now += 60000;
    timers.tick();
    await turn();
    assert.equal(clients[0].ticks, 1);
    assert.equal(clients[0].probes, 0);
    assert.equal(connection.status.recovering, false);
    assert.equal(sockets.length, 1);
    assert.equal(sockets[0].closed, undefined);
  });

  test(`${Connection.name}: a short foreground stall ticks while a 15-second clock jump probes`, async (t) => {
    let now = 100000;
    t.mock.method(Date, 'now', () => now);
    const {connection, timers, sockets, clients, accept} = await fixture(Connection, {isHidden: () => false});
    t.after(() => connection.stop());
    await accept();
    now += 5000;
    timers.tick();
    await turn();
    assert.equal(clients[0].ticks, 1);
    assert.equal(clients[0].probes, 0);
    assert.equal(connection.status.recovering, false);
    assert.equal(sockets[0].closed, undefined);

    now += CLOCK_JUMP_WAKE_MS;
    timers.tick();
    await turn();
    assert.equal(clients[0].ticks, 1);
    assert.equal(clients[0].probes, 1);
    clients[0].probeResult.resolve(true);
    await turn();
    assert.equal(connection.status.recovering, false);
    assert.equal(sockets.length, 1);
  });

  test(`${Connection.name}: a thawed heartbeat probes before ticking and replaces a silent socket immediately`, async (t) => {
    let now = 100000;
    t.mock.method(Date, 'now', () => now);
    const {connection, timers, sockets, clients, accept} = await fixture(Connection);
    t.after(() => connection.stop());
    await accept();
    now += 65000;
    timers.tick();
    await turn();
    assert.equal(clients[0].probes, 1);
    assert.equal(clients[0].ticks, 0);
    assert.equal(connection.status.recovering, true);
    const resume = connection.resume({hiddenMs: 65000});
    timers.tick();
    assert.equal(clients[0].ticks, 0);
    const request = connection.whenConnected();
    clients[0].probeResult.resolve(false);
    await turn();
    assert.equal(sockets[0].closed, true);
    assert.equal(sockets.length, 2);
    assert.equal(connection.status.attempt, 1);
    await accept();
    assert.equal(await resume, true);
    assert.equal(await request, clients[1]);
    assert.equal(connection.status.session, 2);
    assert.equal(connection.status.recovering, false);
    assert.deepEqual(connection.diagnostics.map(({event, session}) => [event, session]), [
      ['connected', 1], ['probe-failed', 1], ['closed', 1], ['connected', 2],
    ]);
  });

  test(`${Connection.name}: a stale link after a short hide probes and replaces the dead connection`, async (t) => {
    const {connection, sockets, clients, accept} = await fixture(Connection);
    t.after(() => connection.stop());
    await accept();
    const wake = connection.resume({hiddenMs: 1000, staleLink: true});
    await turn();
    assert.equal(clients[0].probes, 1);
    clients[0].probeResult.resolve(false);
    await turn();
    assert.equal(sockets[0].closed, true);
    assert.equal(sockets.length, 2);
    await accept();
    assert.equal(await wake, true);
  });

  test(`${Connection.name}: diagnostics retain 20 frozen records with verified close metadata`, async (t) => {
    const {connection, timers, clients, accept} = await fixture(Connection);
    t.after(() => connection.stop());
    await accept();
    for (let i = 0; i < 11; i++) {
      clients.at(-1).onclose(ErrorCode.REKEY, {authenticated: true, path: '/private', token: 'private-token'});
      timers.runTimeout(0);
      await turn();
      await accept();
    }
    const records = connection.diagnostics;
    assert.equal(records.length, 20);
    assert.deepEqual([records[0].event, records[0].session], ['closed', 2]);
    assert.ok(Object.isFrozen(records));
    assert.deepEqual(records.slice(-2), [
      {at: records.at(-2).at, event: 'closed', state: 'connected', session: 11,
        code: ErrorCode.REKEY, reason: 'rekey', authenticated: true, opened: true},
      {at: records.at(-1).at, event: 'connected', state: 'connected', session: 12,
        code: null, reason: null, authenticated: true, opened: true},
    ]);
    for (const record of records) {
      assert.ok(Object.isFrozen(record));
      assert.deepEqual(Object.keys(record).sort(),
        ['at', 'authenticated', 'code', 'event', 'opened', 'reason', 'session', 'state']);
    }
    const serialized = JSON.stringify(records);
    assert.doesNotMatch(serialized, /secret|private|test\.invalid|\/v1\/client/);
  });

  test(`${Connection.name}: wake replaces hung handshakes and ignores completion of the old generation`, async (t) => {
    let now = 100000;
    t.mock.method(Date, 'now', () => now);
    const {connection, sockets, clients, accept} = await fixture(Connection);
    t.after(() => connection.stop());
    sockets[0].open();
    await turn();
    now += 10001;
    const resume = connection.resume();
    await turn();
    assert.equal(sockets[0].closed, true);
    assert.equal(sockets.length, 2);
    clients[0].accept();
    await turn();
    assert.equal(connection.status.state, 'connecting');
    assert.equal(connection.status.session, 0);
    await accept();
    assert.equal(await resume, true);
    assert.equal(connection.status.session, 1);
  });

  test(`${Connection.name}: wake clears backoff and keeps requests waiting through two short retries`, async (t) => {
    const {connection, timers, sockets, clients, accept} = await fixture(Connection);
    t.after(() => connection.stop());
    sockets[0].fail();
    await turn();
    timers.runTimeout(2000);
    await turn();
    sockets[1].fail();
    await turn();
    assert.equal(timers.hasTimeout(4000), true);
    await assert.rejects(connection.whenConnected(), /unreachable/);

    const resume = connection.resume({hiddenMs: 5000});
    await turn();
    assert.equal(connection.status.attempt, 1);
    assert.equal(timers.hasTimeout(4000), false);
    const request = connection.whenConnected();
    sockets[2].fail();
    await turn();
    assert.equal(connection.status.recovering, true);
    const requestWhileWaiting = connection.whenConnected();
    timers.runTimeout(600);
    await turn();
    sockets[3].open();
    await turn();
    clients[3].onclose(ErrorCode.SHUTDOWN, {authenticated: false});
    assert.equal(connection.status.reason, 'interrupted');
    assert.equal(connection.status.recovering, true);
    timers.runTimeout(1200);
    await turn();
    await accept();
    assert.deepEqual(await Promise.all([resume, request, requestWhileWaiting]), [true, clients[4], clients[4]]);
  });

  test(`${Connection.name}: explicit offline ends recovery immediately`, async (t) => {
    const {connection, sockets, clients} = await fixture(Connection);
    t.after(() => connection.stop());
    sockets[0].fail();
    await turn();
    const resume = connection.resume();
    await turn();
    const request = connection.whenConnected();
    sockets[1].open();
    await turn();
    clients[1].onclose(ErrorCode.AGENT_OFFLINE, {authenticated: false});
    await assert.rejects(request, /offline/);
    assert.equal(await resume, false);
    assert.equal(connection.status.recovering, false);
    assert.equal(connectionIndicator(connection.status), 'error');
  });
}

test('a WebSocket that never opens closes at the deadline and schedules a retry', async (t) => {
  const {connection, timers, sockets, accept} = await fixture(RelayConnection);
  t.after(() => connection.stop());
  assert.equal(connection.status.state, 'connecting');
  const stalled = sockets[0];
  stalled.close = () => { stalled.closed = true; };

  timers.runTimeout(15000);
  await turn();
  assert.equal(stalled.closed, true);
  assert.equal(connection.status.state, 'waiting');
  assert.equal(connection.status.reason, 'unreachable');
  assert.equal(timers.hasTimeout(2000), true);

  timers.runTimeout(2000);
  await turn();
  assert.equal(sockets.length, 2);
  stalled.open();
  await accept();
  assert.equal(connection.status.state, 'connected');
  assert.equal(connection.status.session, 1);
  assert.equal(timers.hasTimeout(15000), false);
});

test('nudge restarts stalled initial connects and respects the recovery grace period', async (t) => {
  let now = 100000;
  t.mock.method(Date, 'now', () => now);
  const {connection, timers, sockets, accept} = await fixture(RelayConnection);
  t.after(() => connection.stop());

  now += 1999;
  connection.nudge();
  await turn();
  assert.equal(sockets.length, 1);
  now += 1;
  connection.nudge();
  await turn();
  assert.equal(sockets[0].closed, true);
  assert.equal(sockets.length, 2);
  assert.equal(connection.status.state, 'connecting');
  assert.equal(connection.status.attempt, 1);
  assert.equal(connection.status.recoveryUntil, now + RECOVERY_GRACE_MS);

  now += RECOVERY_GRACE_MS - 1;
  connection.nudge();
  await turn();
  assert.equal(sockets.length, 2);
  now += 1;
  connection.nudge();
  await turn();
  assert.equal(sockets[1].closed, true);
  assert.equal(sockets.length, 3);
  await accept();
  assert.equal(connection.status.state, 'connected');
  assert.equal(connection.status.recovering, false);
  assert.equal(timers.hasTimeout(15000), false);
});

test('pagehide and hidden changes share a clock and four wake events coalesce', (t) => {
  let now = 100000;
  t.mock.method(Date, 'now', () => now);
  const doc = new EventTarget();
  doc.visibilityState = 'visible';
  const win = new EventTarget();
  const wakes = [];
  listenForWake(doc, win, (options) => wakes.push(options));
  doc.visibilityState = 'hidden';
  doc.dispatchEvent(new Event('visibilitychange'));
  now += 200;
  win.dispatchEvent(new Event('pagehide'));
  win.dispatchEvent(new Event('online'));
  now += 5000;
  doc.visibilityState = 'visible';
  doc.dispatchEvent(new Event('visibilitychange'));
  for (const event of ['pageshow', 'focus', 'online']) win.dispatchEvent(new Event(event));
  assert.deepEqual(wakes, [{hiddenMs: 5200, forceProbe: false}]);
  now += 1000;
  win.dispatchEvent(new Event('online'));
  assert.deepEqual(wakes.at(-1), {hiddenMs: 0, forceProbe: true});
});

test('the optional hide callback fires once per hidden cycle, including pagehide', () => {
  const doc = Object.assign(new EventTarget(), {visibilityState: 'visible'});
  const win = new EventTarget();
  const calls = [];
  listenForWake(doc, win, () => calls.push('wake'), () => calls.push('hide'));
  doc.visibilityState = 'hidden';
  doc.dispatchEvent(new Event('visibilitychange'));
  win.dispatchEvent(new Event('pagehide'));
  doc.visibilityState = 'visible';
  doc.dispatchEvent(new Event('visibilitychange'));
  win.dispatchEvent(new Event('pagehide'));
  win.dispatchEvent(new Event('pageshow'));
  assert.deepEqual(calls, ['hide', 'wake', 'hide', 'wake']);
});

function legacyFixture(relay) {
  const timers = fakeTimers();
  const calls = [];
  const nodes = new Map();
  const tasks = [{session_id: 's1'}];
  const messages = [{text: 'cached'}];
  const document = {visibilityState: 'visible', title: 'Session'};
  const scope = vm.createContext({
    Tatai: {
      relay,
      net: {canStream: () => true, events: (path) => {
        calls.push(path);
        return {close() {}};
      }},
      tabBadge: {setConnectionStatus: (state) => {
        calls.push(state);
        document.title = formatTabTitle(0, 'Tower', 'Session', {compact: true, connectionStatus: state, showConnectionInSession: true});
      }},
    },
    Date, document, selected: 's1', draft: null, tasks, serverMessages: messages,
    liveEvents: false, eventSource: null, refreshBusy: null, refreshAgain: false,
    pollTimer: null, kickTimer: null,
    uiText: (_key, fallback) => fallback,
    $: (id) => {
      if (!nodes.has(id)) nodes.set(id, {});
      return nodes.get(id);
    },
    setTimeout: timers.setTimeout, clearTimeout: timers.clearTimeout,
    fetchBoardJson: async () => { throw new Error('network lost'); },
  });
  vm.runInContext(frontend.legacy('live-updates.js', 'refresh.js'), scope);
  return {scope, timers, calls, nodes, tasks, messages, document};
}

test('foreground refresh waits for the relay, then reopens events before fetching board data', async () => {
  const probe = deferred();
  const relay = {connection: {}, resume: () => probe.promise};
  const {scope, timers, calls} = legacyFixture(relay);
  scope.refresh = () => calls.push('list');
  scope.refreshMessages = () => calls.push('messages');
  scope.refreshFollowup = () => calls.push('followup');
  const wake = scope.resume({hiddenMs: 8000});
  assert.equal(scope.resume(), wake);
  await turn();
  assert.deepEqual(calls, []);
  probe.resolve(true);
  await wake;
  assert.deepEqual(calls, ['/api/events', 'list', 'messages', 'followup']);

  relay.resume = () => new Promise(() => {});
  const timeout = scope.resume({hiddenMs: 5000});
  await turn();
  timers.runTimeout(3500);
  await timeout;
  assert.equal(calls.length, 4, 'a timed out wake leaves the cached board alone');
  await scope.resume({reconnectEvents: true, relayReady: true});
  assert.deepEqual(calls.slice(4), ['/api/events', 'list', 'messages', 'followup']);
});

test('refresh preserves cached content and stays yellow through the grace window', async (t) => {
  let now = 100000;
  t.mock.method(Date, 'now', () => now);
  const status = {state: 'waiting', reason: 'unreachable', recovering: true, recoveryUntil: now + RECOVERY_GRACE_MS};
  const relay = {connection: {status}, isRecovering: () => isRecoveryBuffered(status)};
  const {scope, nodes, document, tasks, messages} = legacyFixture(relay);
  await scope.refreshOnce();
  assert.equal(nodes.get('connection').textContent, '重连中…');
  assert.equal(document.title, '🟡 Tower');
  assert.match(describeStatus(status).line, /重连中/);
  now += 3499;
  await scope.refreshOnce();
  assert.equal(document.title, '🟡 Tower');
  now++;
  await scope.refreshOnce();
  assert.equal(nodes.get('connection').className, 'connection error');
  assert.equal(document.title, '🔴 Tower · 离线');
  assert.equal(describeStatus(status).retry, true);
  assert.equal(scope.tasks, tasks);
  assert.equal(scope.serverMessages, messages);

  status.recoveryUntil = now + RECOVERY_GRACE_MS;
  status.agentOnline = false;
  status.reason = 'offline';
  await scope.refreshOnce();
  assert.equal(document.title, '🔴 Tower · 离线');
});

test('active computer SSE tracks open, ping and message liveness and rebuilds only its own stream', (t) => {
  let now = 100000;
  t.mock.method(Date, 'now', () => now);
  const timers = fakeTimers();
  const streams = [];
  const connection = {
    status: {state: 'connected'},
    subscribe: () => () => {}, start() {}, stop() {},
  };
  const pool = createComputerPool({
    endpoint: 'wss://test.invalid/v1/client', keys: {},
    doc: {visibilityState: 'visible'}, win: timers,
    primaryConnection: connection,
    primaryTransport: {events() {
      const listeners = new Map();
      const source = {readyState: 0,
        addEventListener: (type, fn) => listeners.set(type, fn),
        ping: () => listeners.get('ping')?.(),
        close() { this.readyState = 2; },
      };
      streams.push(source);
      return source;
    }},
  });
  t.after(() => pool.dispose());
  pool.init({agentId: 'active'});
  assert.equal(pool.activeEventsStale(), true);
  streams[0].onopen();
  assert.equal(pool.activeEventsStale(), false);
  now += 20001;
  assert.equal(pool.activeEventsStale(), true);
  streams[0].ping();
  assert.equal(pool.activeEventsStale(), false);
  now += 20001;
  streams[0].onmessage({data: 'boot.1'});
  assert.equal(pool.activeEventsStale(), false);
  now += 20001;
  const relay = {connection, resume: async () => true};
  const {scope, calls} = legacyFixture(relay);
  scope.Tatai.computers = pool;
  scope.refresh = () => calls.push('list');
  scope.refreshMessages = () => calls.push('messages');
  scope.connectEvents();
  return scope.resume({hiddenMs: 1000}).then(() => {
    assert.equal(streams[0].readyState, 2);
    assert.equal(streams.length, 2);
    assert.equal(pool.activeEventsStale(), true);
    // Late events from the replaced source cannot resurrect its liveness.
    streams[0].ping();
    assert.equal(pool.activeEventsStale(), true);
    streams[1].onopen();
    assert.equal(pool.activeEventsStale(), false);
    pool.ensureActiveEvents();
    assert.equal(streams.length, 2);
    assert.deepEqual(calls, ['list', 'messages']);
  });
});
