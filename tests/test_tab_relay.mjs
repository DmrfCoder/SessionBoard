import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {setImmediate as turn} from 'node:timers/promises';
import test from 'node:test';
import {createComputerPool} from '../web/src/remote/computer-pool.js';
import {createNet} from '../web/src/net/transport.js';
import {loadRelayVideo} from '../web/src/net/relay.js';
import {createTabRelay} from '../web/src/remote/tab-relay.js';

const encoder = new TextEncoder();
const endpoint = 'wss://relay.example/tower/v1/client';
const eventPath = '/api/events';

class FakeBroadcastChannel {
  constructor(name, bus, owner) {
    Object.assign(this, {name, bus, owner, closed: false, onmessage: null});
    bus.add(this);
  }

  postMessage(message) {
    if (this.closed || this.paused) return;
    for (const peer of this.bus) {
      if (peer === this || peer.name !== this.name) continue;
      const data = structuredClone(message);
      queueMicrotask(() => { if (!peer.closed && !peer.paused) peer.onmessage?.({data}); });
    }
  }

  close() {
    this.closed = true;
    this.bus.delete(this);
  }
}

class FakeLocks {
  #owners = new Map();
  #waiters = new Map();

  forTab(owner) {
    return {
      request: (name, options, callback) => {
        if (typeof options === 'function') [callback, options] = [options, {}];
        const {ifAvailable, signal} = options;
        return new Promise((resolve, reject) => {
          const acquire = () => {
            const lease = {owner};
            this.#owners.set(name, lease);
            signal?.removeEventListener('abort', abort);
            Promise.resolve().then(() => callback({name})).then(resolve, reject).finally(() => {
              if (this.#owners.get(name) === lease) this.#release(name);
            });
          };
          const abort = () => {
            this.#waiters.get(name)?.delete(acquire);
            reject(signal.reason);
          };
          if (!this.#owners.has(name)) acquire();
          else if (ifAvailable) Promise.resolve().then(() => callback(null)).then(resolve, reject);
          else {
            if (!this.#waiters.has(name)) this.#waiters.set(name, new Set());
            this.#waiters.get(name).add(acquire);
            signal?.addEventListener('abort', abort, {once: true});
          }
        });
      },
    };
  }

  #release(name) {
    this.#owners.delete(name);
    const waiters = this.#waiters.get(name);
    if (!waiters?.size) return;
    const next = waiters.values().next().value;
    waiters.delete(next);
    next();
  }

  crash(owner) {
    for (const [name, lease] of [...this.#owners]) {
      if (lease.owner === owner) this.#release(name);
    }
  }

  names() { return [...this.#owners.keys()]; }
}

function fakeTimers() {
  const pending = new Map();
  let time = 0;
  let id = 0;
  return {
    now: () => time,
    setTimeout(fn, delay) { pending.set(++id, {fn, at: time + delay}); return id; },
    clearTimeout(timer) { pending.delete(timer); },
    async advance(ms) {
      const end = time + ms;
      for (;;) {
        const next = [...pending].sort(([, a], [, b]) => a.at - b.at)[0];
        if (!next || next[1].at > end) break;
        const [timer, {at, fn}] = next;
        pending.delete(timer);
        time = at;
        fn();
        await turn();
      }
      time = end;
    },
  };
}

function makeFixture(t, rpcTimeoutMs = 30000) {
  const bus = new Set();
  const locks = new FakeLocks();
  const opened = [];
  const requests = [];
  const events = [];
  const timers = fakeTimers();
  const frozen = new Set();

  function makeConnection(owner) {
    const listeners = new Set();
    const physical = {
      owner, status: {state: 'idle', session: 0, terminal: false}, agentId: null,
      client: {
        version: 2,
        async request({path, method, headers, body, signal}) {
          const request = {owner, agentId: physical.agentId, path, method, headers: new Map(headers), body, signal};
          requests.push(request);
          if (path === '/api/video-413') return {status: 413, headers: new Map(), body: []};
          if (path === '/api/video-too-large') throw new Error('MESSAGE_TOO_LARGE: body too large');
          if (path === '/api/slow-body') {
            const chunks = new TransformStream();
            const writer = chunks.writable.getWriter();
            signal.addEventListener('abort', () => {
              request.aborted = true;
              writer.abort(signal.reason).catch(() => {});
            }, {once: true});
            return {status: 200, headers: new Map(), body: chunks.readable};
          }
          if (path.startsWith('/api/hang')) {
            return new Promise((_resolve, reject) => {
              const cancel = () => { request.aborted = true; reject(signal.reason); };
              if (signal.aborted) cancel();
              else signal.addEventListener('abort', cancel, {once: true});
            });
          }
          if (path === eventPath) {
            const stream = new TransformStream();
            const writer = stream.writable.getWriter();
            const event = {owner, request, closed: false, async push(text) { await writer.write(encoder.encode(text)); }};
            events.push(event);
            function cancel() {
              event.closed = true;
              writer.abort().catch(() => {});
            }
            signal.addEventListener('abort', cancel, {once: true});
            event.finish = () => writer.close();
            return {status: 200, headers: new Map([['content-type', 'text/event-stream']]), body: stream.readable, cancel};
          }
          const cached = request.headers.get('if-none-match') === '"v1"';
          const bytes = body ?? encoder.encode(JSON.stringify({agentId: physical.agentId}));
          return {
            status: cached ? 304 : method === 'POST' ? 201 : 200,
            headers: new Map([['content-type', request.headers.get('content-type') ?? 'application/json'], ['etag', '"v1"']]),
            body: cached ? [] : [bytes],
          };
        },
      },
      emit(status) {
        this.status = {...this.status, ...status};
        for (const fn of listeners) fn(this.status);
      },
      subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
      start(agentId) {
        this.agentId = agentId;
        opened.push(this);
        this.emit({state: 'connected', session: 1, maxStreams: 16, protocolVersion: 2});
      },
      stop(reason) { this.emit({state: 'stopped', terminal: true, reason}); },
      nudge() { this.nudged = true; },
      async resume(options) { this.resumed = options; return true; },
      async whenConnected() { return this.client; },
    };
    return physical;
  }

  function tab(owner, keys, {navigatorLocks = locks.forTab(owner), ...options} = {}) {
    const win = new EventTarget();
    const doc = new EventTarget();
    Object.assign(win, {
      navigator: {locks: navigatorLocks},
      AbortController,
      BroadcastChannel: class extends FakeBroadcastChannel {
        constructor(name) { super(name, bus, owner); }
      },
    });
    const tabTimers = {
      ...timers,
      setTimeout: (fn, delay) => timers.setTimeout(() => { if (!frozen.has(owner)) fn(); }, delay),
    };
    const relay = createTabRelay({
      endpoint, keys, win, doc, timers: tabTimers, rpcTimeoutMs, createConnection: () => makeConnection(owner), ...options,
    });
    t.after(() => relay.dispose());
    return {relay, win, doc, ...relay.createManagedRelay()};
  }

  function freeze(owner) {
    frozen.add(owner);
    for (const channel of bus) if (channel.owner === owner) channel.paused = true;
  }

  function crash(owner) {
    freeze(owner);
    for (const channel of bus) if (channel.owner === owner) channel.close();
    locks.crash(owner);
  }

  return {tab, crash, freeze, opened, requests, events, bus, locks, timers};
}

async function until(predicate, description) {
  for (let attempt = 0; attempt < 20; attempt++) {
    if (predicate()) return;
    await turn();
  }
  assert.fail(description);
}

test('two tabs share one real connection, ETag cache, request and binary upload', async (t) => {
  const {tab, opened, requests, bus, locks} = makeFixture(t);
  const a = tab('A');
  const b = tab('B');
  a.connection.start('one');
  b.connection.start('one');
  await until(() => b.connection.status.state === 'connected', 'follower did not receive connection status');

  assert.deepEqual(opened.map(({owner, agentId}) => [owner, agentId]), [['A', 'one']]);
  assert.ok(a.connection.client);
  assert.equal(b.connection.client, null);
  assert.equal(await b.connection.whenConnected(), null);
  assert.ok(Object.isFrozen(b.connection.status));
  assert.notEqual(a.transport.images, b.transport.images);
  assert.deepEqual([...bus].map((channel) => channel.name), Array(2).fill(`tatai.relay-bus.v1:${endpoint}`));
  assert.deepEqual(locks.names(), [`tatai.relay-leader.v1:${endpoint}`]);

  const response = await a.transport.request('/api/sessions');
  assert.deepEqual(await response.json(), {agentId: 'one'});
  const validated = await b.transport.request('/api/sessions');
  assert.equal(requests.at(-1).headers.get('if-none-match'), '"v1"');
  assert.equal(validated.url, '/api/sessions');
  assert.equal(validated.status, 200);
  assert.equal(validated.headers.get('etag'), '"v1"');
  assert.deepEqual(await validated.json(), {agentId: 'one'});

  const original = new Uint8Array([0, 255, 1, 128]);
  const uploaded = await b.transport.upload('/api/upload', new Blob([original]), 'application/octet-stream');
  assert.equal(uploaded.status, 201);
  assert.equal(uploaded.headers.get('Content-Type'), 'application/octet-stream');
  assert.deepEqual(new Uint8Array(await uploaded.arrayBuffer()), original);
  assert.deepEqual(requests.at(-1).body, original);
  const posted = await b.transport.request('/api/post', {method: 'POST', body: original.subarray(1, 3)});
  assert.deepEqual(new Uint8Array(await posted.arrayBuffer()), original.slice(1, 3));
  assert.equal(await b.connection.resume({forceProbe: true}), true);
  assert.deepEqual(opened[0].resumed, {forceProbe: true});
  b.connection.nudge();
  await until(() => opened[0].nudged, 'follower did not forward nudge');

  const abort = new AbortController();
  const stopped = assert.rejects(b.transport.request('/api/hang', {signal: abort.signal}), {name: 'AbortError'});
  await until(() => requests.at(-1).path === '/api/hang', 'RPC was never sent to the leader');
  abort.abort();
  await stopped;
  await until(() => requests.at(-1).aborted, 'leader never canceled the request');

  const bodyAbort = new AbortController();
  const partial = await b.transport.request('/api/slow-body', {signal: bodyAbort.signal});
  assert.equal(partial.status, 200);
  const reading = assert.rejects(partial.arrayBuffer(), {name: 'AbortError'});
  bodyAbort.abort();
  await reading;
  await until(() => requests.at(-1).aborted, 'leader never canceled the body after returning the head');
});

test('same path uses one real SSE and fans out lifecycle, message, ping and named events', async (t) => {
  const {tab, events, timers} = makeFixture(t);
  const a = tab('A');
  const b = tab('B');
  a.connection.start('one');
  b.connection.start('one');
  const received = [[], []];
  function listen(source, index) {
    source.onopen = () => received[index].push(['open']);
    source.onmessage = (event) => received[index].push([event.type, event.data, event.lastEventId]);
    for (const type of ['ping', 'board-changed']) {
      source.addEventListener(type, {handleEvent(event) {
        received[index].push([event.type, event.data, event.lastEventId]);
      }});
    }
  }
  const as = a.transport.events(eventPath);
  listen(as, 0);
  await until(() => as.readyState === as.OPEN, 'leader stream did not open');
  const bs = b.transport.events(eventPath);
  listen(bs, 1);
  await until(() => bs.readyState === bs.OPEN, 'late subscriber did not get open');
  assert.equal(events.length, 1);
  await events[0].push('id: 20\ndata: hello\n\nevent: ping\ndata: keepalive\n\nevent: board-changed\ndata: refresh\n\n');
  await until(() => received[1].length === 4, 'follower did not receive every event');
  assert.deepEqual(received, Array(2).fill([
    ['open'], ['message', 'hello', '20'], ['ping', 'keepalive', '20'], ['board-changed', 'refresh', '20'],
  ]));
  let errors = 0;
  bs.onerror = () => { errors++; };
  await events[0].finish();
  await until(() => bs.readyState === bs.CONNECTING, 'disconnect did not reach follower');
  await timers.advance(3000);
  await until(() => bs.readyState === bs.OPEN && as.readyState === as.OPEN, 'reconnect did not reach both subscribers');
  assert.equal(errors, 1);
  assert.equal(events.length, 2);
  assert.equal(events[1].request.headers.get('last-event-id'), '20');
  as.close();
  assert.equal(events[1].closed, false);
  bs.close();
  await until(() => events[1].closed, 'last subscriber did not close the real stream');
});

test('a follower can switch to an agent the owner never opened and clean up on exit', async (t) => {
  const {tab, opened, events} = makeFixture(t);
  const a = tab('A');
  const b = tab('B');
  a.connection.start('one');
  b.connection.start('one');
  await until(() => b.connection.status.state === 'connected', 'follower did not connect');
  b.connection.start('two');
  const remote = b.transport.events(eventPath);
  const res = await b.transport.request('/api/sessions');
  assert.deepEqual(await res.json(), {agentId: 'two'});
  await until(() => remote.readyState === remote.OPEN, 'new computer stream did not open');
  assert.deepEqual(opened.map(({owner, agentId}) => [owner, agentId]), [['A', 'one'], ['A', 'two']]);
  b.win.dispatchEvent(new Event('beforeunload'));
  await until(() => opened[1].status.terminal && events[0].closed, 'follower exit did not release remote resources');
  assert.equal(opened[0].status.state, 'connected');
});

test('crashed owner releases the lock, in-flight RPC fails and two tabs recover their SSE', async (t) => {
  const {tab, crash, opened, requests, events} = makeFixture(t);
  const a = tab('A');
  const b = tab('B');
  const c = tab('C');
  for (const item of [a, b, c]) item.connection.start('one');
  const bs = b.transport.events(eventPath);
  const cs = c.transport.events(eventPath);
  let bErrors = 0;
  let cErrors = 0;
  bs.onerror = () => { bErrors++; };
  cs.onerror = () => { cErrors++; };
  await until(() => bs.readyState === bs.OPEN && cs.readyState === cs.OPEN, 'initial follower streams did not open');
  await events[0].push('id: 42\ndata: hello\n\n');
  await until(() => cs.lastEventId === '42' && bs.lastEventId === '42', 'initial event ID did not arrive');

  const losses = [b, c].map((item) => assert.rejects(item.transport.request('/api/hang'), /Failed to fetch/));
  await until(() => requests.filter(({path}) => path === '/api/hang').length === 2, 'requests never reached old leader');
  crash('A');
  await Promise.all(losses);
  await until(() => b.connection.client && bs.readyState === bs.OPEN && cs.readyState === cs.OPEN && events.length === 2,
    'followers did not recover');
  assert.deepEqual(opened.map(({owner}) => owner), ['A', 'B']);
  assert.equal(c.connection.client, null);
  assert.equal(c.connection.status.session, 2);
  assert.deepEqual([bErrors, cErrors], [1, 1]);
  assert.equal(events[1].request.headers.get('last-event-id'), '42');
  const message = new Promise((resolve) => { cs.onmessage = ({data}) => resolve(data); });
  await events[1].push('data: recovered\n\n');
  assert.equal(await message, 'recovered');
  assert.deepEqual(await (await c.transport.request('/api/sessions')).json(), {agentId: 'one'});
});

test('pagehide hands off leadership and a restored tab joins as follower', async (t) => {
  const {tab, opened} = makeFixture(t);
  const a = tab('A');
  const b = tab('B');
  for (const item of [a, b]) item.connection.start('one');
  await until(() => b.connection.status.state === 'connected', 'follower never connected');
  const lifecycle = (type) => Object.assign(new Event(type), {persisted: true});
  a.win.dispatchEvent(lifecycle('pagehide'));
  await until(() => b.connection.client, 'pending follower did not acquire released lock');
  assert.equal(opened[0].status.terminal, true);
  a.win.dispatchEvent(lifecycle('pageshow'));
  await until(() => a.connection.status.state === 'connected', 'restored tab never rejoined');
  assert.equal(a.connection.client, null);
  assert.equal(opened.length, 2);
});

test('a zombie lock cannot prevent a new tab from opening a direct connection', async (t) => {
  const {tab, freeze, opened, locks, timers} = makeFixture(t);
  const a = tab('A');
  a.connection.start('one');
  await until(() => a.connection.client, 'initial lock owner did not connect');
  freeze('A');
  const b = tab('B');
  b.connection.start('one');
  const response = b.transport.request('/api/sessions');
  await turn();
  await timers.advance(2499);
  assert.equal(b.connection.status.state, 'connecting');
  assert.equal(opened.length, 1);
  await timers.advance(1);
  assert.equal(b.connection.status.state, 'connected');
  assert.deepEqual(opened.map(({owner}) => owner), ['A', 'B']);
  assert.deepEqual(await (await response).json(), {agentId: 'one'});
  assert.equal(locks.names().length, 1);
});

test('the election watchdog works even when locks.request never calls back', async (t) => {
  const {tab, bus, opened, timers} = makeFixture(t);
  let lateGrant;
  const navigatorLocks = {
    request(_name, _options, callback) {
      lateGrant = callback;
      return new Promise(() => {});
    },
  };
  const a = tab('A', undefined, {navigatorLocks, leaderWaitMs: 10});
  a.connection.start('one');
  await timers.advance(9);
  assert.equal(opened.length, 0);
  await timers.advance(1);
  assert.equal(a.connection.status.state, 'connected');
  assert.equal(bus.size, 0);
  await lateGrant({});
  assert.equal(opened.length, 1);
});

test('a follower reconnects directly when its leader stops sending heartbeats and keeps the lock', async (t) => {
  const {tab, freeze, opened, timers} = makeFixture(t);
  const a = tab('A');
  const b = tab('B');
  for (const item of [a, b]) item.connection.start('one');
  await until(() => b.connection.status.state === 'connected', 'initial leader did not connect');

  freeze('A');
  await timers.advance(44999);
  assert.equal(b.connection.status.state, 'connected');
  await timers.advance(251);
  assert.equal(b.connection.status.state, 'connecting');
  await timers.advance(2499);
  assert.equal(opened.length, 1);
  await timers.advance(1);
  assert.equal(b.connection.status.state, 'connected');
  assert.deepEqual(opened.map(({owner}) => owner), ['A', 'B']);
});

test('leader-bye starts a fresh election watchdog if the queued lock never arrives', async (t) => {
  const {tab, locks, timers, opened} = makeFixture(t);
  const a = tab('A');
  const b = tab('B', undefined, {navigatorLocks: {
    request(name, options, callback) {
      if (options.ifAvailable) return locks.forTab('B').request(name, options, callback);
      return new Promise(() => {});
    },
  }});
  for (const item of [a, b]) item.connection.start('one');
  await until(() => b.connection.status.state === 'connected', 'initial leader did not connect');
  await timers.advance(2000);
  a.doc.dispatchEvent(new Event('freeze'));
  await turn();
  assert.equal(b.connection.status.state, 'connecting');
  await timers.advance(2499);
  assert.equal(opened.length, 1);
  await timers.advance(1);
  assert.equal(b.connection.status.state, 'connected');
  assert.deepEqual(opened.map(({owner}) => owner), ['A', 'B']);
});

for (const [action, timeoutMs] of [['nudge', 2500], ['resume', 4000]]) {
  test(`${action} bypasses a frozen leader before the heartbeat deadline`, async (t) => {
    const {tab, freeze, opened, timers} = makeFixture(t);
    const a = tab('A');
    const b = tab('B');
    for (const item of [a, b]) item.connection.start('one');
    await until(() => b.connection.status.state === 'connected', 'initial leader did not connect');
    const options = {hiddenMs: 5000};

    // A healthy leader responds even when the test clock has not advanced.
    const alive = b.connection[action](options);
    if (action === 'resume') assert.equal(await alive, true);
    else await until(() => opened[0].nudged, 'nudge did not reach the owner');
    await timers.advance(timeoutMs);
    assert.equal(opened.length, 1);

    freeze('A');
    const recovered = b.connection[action](options);
    await timers.advance(timeoutMs - 1);
    assert.equal(opened.length, 1);
    await timers.advance(1);
    assert.equal(b.connection.status.state, 'connected');
    assert.deepEqual(opened.map(({owner}) => owner), ['A', 'B']);
    if (action === 'resume') {
      assert.equal(await recovered, true);
      assert.equal(opened[1].resumed, options);
    }
  });

  test(`${action} opens a direct connection immediately while the election is stalled`, async (t) => {
    const {tab, opened, timers} = makeFixture(t);
    const navigatorLocks = {request: () => new Promise(() => {})};
    const a = tab('A', undefined, {navigatorLocks});
    a.connection.start('one');
    const options = {hiddenMs: 5000};
    const recovered = a.connection[action](options);
    assert.equal(opened.length, 1);
    assert.equal(a.connection.status.state, 'connected');
    if (action === 'resume') {
      assert.equal(await recovered, true);
      assert.equal(opened[0].resumed, options);
    }
    await timers.advance(2500);
    assert.equal(opened.length, 1);
  });
}

test('freeze releases the Web Lock and resume rejoins the shared connection', async (t) => {
  const {tab, opened, locks, bus, timers} = makeFixture(t);
  const a = tab('A');
  a.connection.start('one');
  await until(() => a.connection.client, 'initial owner did not connect');
  a.doc.dispatchEvent(new Event('freeze'));
  await until(() => !locks.names().length, 'freeze did not release the lock');
  assert.equal(bus.size, 0);
  assert.equal(opened[0].status.terminal, true);

  const b = tab('B');
  b.connection.start('one');
  await until(() => b.connection.client, 'another tab did not acquire the released lock');
  a.doc.dispatchEvent(new Event('resume'));
  await until(() => a.connection.status.state === 'connected', 'resumed tab did not rejoin');
  await timers.advance(2500);
  assert.equal(a.connection.client, null);
  assert.deepEqual(opened.map(({owner}) => owner), ['A', 'B']);
  a.relay.dispose();
  a.doc.dispatchEvent(new Event('resume'));
  assert.equal(bus.size, 1);
});

test('a live leader can acknowledge a resume without completing it before the short timeout', async (t) => {
  const {tab, opened, timers} = makeFixture(t);
  const a = tab('A');
  const b = tab('B');
  for (const item of [a, b]) item.connection.start('one');
  await until(() => b.connection.status.state === 'connected', 'initial leader did not connect');
  opened[0].resume = () => new Promise(() => {});
  const result = b.connection.resume({hiddenMs: 5000});
  await turn();
  await timers.advance(4000);
  assert.equal(await result, false);
  assert.equal(b.connection.status.state, 'connected');
  assert.equal(b.connection.client, null);
  assert.equal(opened.length, 1);
});

test('RPC timeout, relay interruption, strong stop and follower expiry release work', async (t) => {
  const {tab, crash, opened, requests, timers} = makeFixture(t, 1000);
  const a = tab('A');
  const b = tab('B');
  const c = tab('C');
  a.connection.start('one');
  b.connection.start('one');
  c.connection.start('two');
  await until(() => c.connection.status.state === 'connected', 'follower-owned agent never connected');

  const timedOut = assert.rejects(b.transport.request('/api/hang-timeout'), (error) => /timed out/i.test(error.cause?.message));
  await until(() => requests.at(-1)?.path === '/api/hang-timeout', 'timed request never ran');
  await timers.advance(1001);
  await timedOut;
  assert.equal(requests.at(-1).aborted, true);
  const interrupted = assert.rejects(b.transport.request('/api/hang-disconnect'), (error) => /disconnected/i.test(error.cause?.message));
  await until(() => requests.at(-1).path === '/api/hang-disconnect', 'interrupted request never ran');
  opened[0].emit({state: 'waiting', reason: 'interrupted'});
  await interrupted;
  await until(() => requests.at(-1).aborted, 'disconnect did not abort the leader work');
  b.connection.stop('removed');
  await until(() => a.connection.status.reason === 'removed', 'global strong stop did not reach owner');
  assert.equal(opened[0].status.terminal, true);

  crash('C');
  await timers.advance(135000);
  assert.equal(opened[1].status.terminal, true);
  assert.equal(opened.length, 2);
});

test('follower rebind keeps the replacement connected and releases the other follower references', async (t) => {
  const {tab, opened} = makeFixture(t);
  const a = tab('A');
  const b = tab('B');
  const c = tab('C');
  a.connection.start('owner');
  b.connection.start('one');
  c.connection.start('one');
  await until(() => b.connection.status.state === 'connected' && c.connection.status.state === 'connected',
    'both followers should hold the original connection');
  const original = opened.find(conn => conn.agentId === 'one');
  const next = b.relay.createManagedRelay();
  const states = [];
  next.connection.subscribe(status => states.push(status));
  b.connection.stop('replaced', 'one');
  b.transport.dispose();
  next.connection.start('one');

  await until(() => next.connection.status.state === 'connected' && c.connection.status.terminal,
    'the replacement should connect while the bystander receives the stop');
  assert.equal(original.status.reason, 'replaced');
  assert.equal(c.connection.status.reason, 'replaced');
  assert.equal(states.some(status => status.terminal), false);
  assert.deepEqual(await (await next.transport.request('/api/sessions')).json(), {agentId: 'one'});
  await assert.rejects(c.transport.request('/api/sessions'), /Failed to fetch/);
  const connections = opened.filter(conn => conn.agentId === 'one');
  assert.equal(connections.length, 2);
  next.transport.dispose();
  await until(() => connections[1].status.terminal, 'the bystander must not keep the replacement alive');
  assert.equal(c.connection.status.reason, 'replaced');
  assert.equal(a.connection.status.state, 'connected');
});

test('unsupported browser features fall back and the share shell stays direct under CSP', () => {
  assert.equal(createTabRelay({endpoint, win: {navigator: {locks: {request() {}}}}}), null);
  assert.equal(createTabRelay({endpoint, win: {navigator: {}, BroadcastChannel: FakeBroadcastChannel}}), null);
  assert.equal(createTabRelay({endpoint, win: {
    navigator: {locks: {request() {}}},
    BroadcastChannel: class { constructor() { throw new Error('unavailable'); } },
  }}), null);
  assert.equal(createTabRelay({endpoint, win: {
    navigator: {locks: {request() { throw new Error('unavailable'); }}},
    BroadcastChannel: class { close() {} },
  }}), null);
  const read = (path) => readFileSync(new URL(`../web/src/${path}`, import.meta.url), 'utf8');
  const shell = read('shell.js');
  assert.match(shell, /!isShareRoute\s*\?\s*createTabRelay\(/);
  assert.match(shell, /\(isShareRoute\s*\?\s*new ShareRelayConnection\(/);
  for (const path of ['shell.js', 'net/events.js', 'remote/computer-pool.js', 'remote/tab-relay.js']) {
    assert.doesNotMatch(read(path), /\bSharedWorker\b|\beval\s*\(|\bnew\s+(?:Function|Worker)\s*\(/);
  }
});

test('memory-only pairings connect in their own tabs and release election resources', async (t) => {
  const {tab, opened, bus, locks} = makeFixture(t);
  const a = tab('A', {ready: async () => {}, persistent: false});
  const b = tab('B', {ready: async () => {}, persistent: false});
  for (const item of [a, b]) item.connection.start('one');
  await until(() => a.connection.client && b.connection.client && !locks.names().length,
    'memory-only tabs did not fall back to their own connections');
  assert.deepEqual(opened.map(({owner}) => owner), ['A', 'B']);
  assert.equal(bus.size, 0);
});

test('the computer pool creates managed secondary connections and removes them globally', async (t) => {
  const {tab, opened} = makeFixture(t);
  const a = tab('A');
  const b = tab('B');
  a.connection.start('two');
  const pair = await crypto.subtle.generateKey({name: 'ECDSA', namedCurve: 'P-256'}, false, ['sign', 'verify']);
  const pub = new Uint8Array(65);
  pub[0] = 4;
  const record = (agentId) => ({
    agentId, agentName: agentId, slug: agentId,
    agentPublic: pub, devicePublic: pub, devicePrivateKey: pair.privateKey,
  });
  const [one, two] = ['one', 'two'].map(record);
  const removed = [];
  const net = {use(transport) { this.transport = transport; }};
  const pool = createComputerPool({
    endpoint, keys: {async delete(id) { removed.push(id); }},
    win: b.win, doc: {}, net, tabRelay: b.relay,
    primaryConnection: b.connection, primaryTransport: b.transport,
  });
  t.after(() => pool.dispose());
  pool.init(one, [one, two]);
  await pool.switchTo('two');
  const response = await net.transport.request('/api/sessions');
  assert.deepEqual(await response.json(), {agentId: 'two'});
  assert.equal(opened.filter((conn) => conn.agentId === 'two').length, 1);
  await pool.remove('two');
  await until(() => a.connection.status.reason === 'removed', 'pool removal did not reach the owner');
  assert.deepEqual(removed, ['two']);
  assert.equal(net.transport, b.transport);
});

test('leader and follower video facade owns independent LRU caches and revokes URLs', async (t) => {
  const {tab, requests} = makeFixture(t);
  const a = tab('A'), b = tab('B');
  a.connection.start('one'); b.connection.start('one');
  await until(() => b.connection.status.state === 'connected', 'follower not connected');
  assert.notEqual(a.transport.videos, b.transport.videos);
  for (const page of [a, b]) {
    const net = createNet(page.transport);
    const first = await net.loadVideo('/api/video-1');
    assert.match(first, /^blob:/);
    const count = requests.length;
    assert.equal(await net.loadVideo('/api/video-1'), first);
    assert.equal(requests.length, count);
    for (const n of [2, 3]) await net.loadVideo('/api/video-' + n);
    assert.equal(net.peekVideo('/api/video-1'), first); // Refresh its LRU position.
    await net.loadVideo('/api/video-4');
    assert.equal(net.peekVideo('/api/video-2'), null);
    assert.equal(net.peekVideo('/api/video-1'), first);
    const revoked = [];
    const revoke = URL.revokeObjectURL;
    URL.revokeObjectURL = url => { revoked.push(url); revoke(url); };
    try { page.transport.dispose(); } finally { URL.revokeObjectURL = revoke; }
    assert.equal(revoked.length, 3);
    assert.ok(revoked.includes(first));
    assert.equal(net.peekVideo('/api/video-1'), null);
  }
});

test('both tabs surface video rejection and cancel downloads and uploads', async (t) => {
  const {tab, requests} = makeFixture(t);
  const a = tab('A'), b = tab('B');
  a.connection.start('one'); b.connection.start('one');
  await until(() => b.connection.status.state === 'connected', 'follower not connected');
  for (const page of [a, b]) {
    const net = createNet(page.transport);
    await assert.rejects(net.loadVideo('/api/video-413'), /升级.*413/);
    await assert.rejects(net.loadVideo('/api/video-too-large'), /升级电脑端/);
    const canceled = new AbortController(); canceled.abort();
    const count = requests.length;
    await assert.rejects(net.loadVideo('/api/video', {signal: canceled.signal}), {name: 'AbortError'});
    await assert.rejects(net.upload('/api/upload', new Blob(['v']), 'video/mp4', {signal: canceled.signal}), {name: 'AbortError'});
    assert.equal(requests.length, count);
    for (const upload of [false, true]) {
      const controller = new AbortController();
      const path = '/api/hang-' + (page === a ? 'leader' : 'follower') + '-' + upload;
      const pending = upload
        ? net.upload(path, new Blob(['v']), 'video/mp4', {signal: controller.signal})
        : net.loadVideo(path, {signal: controller.signal});
      const rejected = assert.rejects(pending, {name: 'AbortError'});
      await until(() => requests.at(-1).path === path, 'operation did not reach owner');
      const request = requests.at(-1);
      controller.abort(); await rejected;
      await until(() => request.aborted, 'owner did not cancel operation');
    }
  }
});

test('leader upload passes progress and signal unchanged to underlying transport', async (t) => {
  const {tab} = makeFixture(t);
  let received;
  const page = tab('A', undefined, {createTransport: () => ({
    request() {}, dispose() {},
    upload(...args) { received = args; args[3].onProgress({loaded: 1, total: 1}); return Promise.resolve(new Response()); },
  })});
  page.connection.start('one');
  await until(() => page.connection.client, 'leader not connected');
  const signal = new AbortController().signal, progress = [];
  const opts = {signal, onProgress: value => progress.push(value)};
  const body = new Blob(['v']);
  await createNet(page.transport).upload('/api/upload', body, 'video/mp4', opts);
  assert.deepEqual(received.slice(0, 3), ['/api/upload', body, 'video/mp4']);
  assert.equal(received[3], opts);
  assert.deepEqual(progress, [{loaded: 1, total: 1}]);
});

test('shared video loader checks 64 MiB, body errors, late abort and disposed cache', async () => {
  const videos = {peek: () => null, seed: () => { assert.fail('must not cache invalid video'); }};
  await assert.rejects(loadRelayVideo({videos, path: '/api/v', request: async () => ({
    ok: true, blob: async () => ({size: 64 * 1024 * 1024 + 1}),
  })}), /64 MB/);
  await assert.rejects(loadRelayVideo({videos, path: '/api/v', request: async () => ({
    ok: true, blob: async () => { throw new Error('size limit'); },
  })}), /升级电脑端/);
  const controller = new AbortController();
  await assert.rejects(loadRelayVideo({videos, path: '/api/v', opts: {signal: controller.signal}, request: async () => ({
    ok: true, blob: async () => { controller.abort(); return new Blob(['v']); },
  })}), {name: 'AbortError'});
  await assert.rejects(loadRelayVideo({videos: {peek: () => null, seed: () => null}, path: '/api/v',
    request: async () => new Response('v')}), /缓存已释放/);
});

test('media RPC extends production timeout but keeps explicit short timeouts', async (t) => {
  for (const timeout of [30000, 50]) {
    const {tab, requests, timers} = makeFixture(t, timeout);
    const a = tab('A'), b = tab('B');
    a.connection.start('one'); b.connection.start('one');
    await until(() => b.connection.status.state === 'connected', 'follower not connected');
    const controller = new AbortController();
    const pending = createNet(b.transport).loadVideo('/api/hang-video', {signal: controller.signal});
    let settled = false;
    pending.catch(() => { settled = true; });
    const rejected = assert.rejects(pending);
    await until(() => requests.at(-1)?.path === '/api/hang-video', 'video not requested');
    await timers.advance(timeout);
    assert.equal(settled, timeout < 30000);
    controller.abort(); await rejected;
  }
});

class FakeVideoIndexedDB {
  constructor() { this.stores=new Map();this.scans=[];this.reads=[];this.writes=[];this.failWrites=0; }
  open() {
    const req={};setImmediate(()=>{
      if(this.disabled){req.error=Error('disabled');req.onerror?.();return}
      req.result={objectStoreNames:{contains:n=>this.stores.has(n)},createObjectStore:n=>this.stores.set(n,new Map()),close(){},
        transaction:(names,mode)=>this.transaction(names,mode)};
      req.onupgradeneeded?.();req.onsuccess?.();
    });return req;
  }
  transaction(names,mode) {
    const namesList=Array.isArray(names)?names:[names];
    const data=new Map(namesList.map(n=>[n,new Map(this.stores.get(n))]));
    const tx={pending:0,ended:false,objectStore:n=>{
      assert.ok(data.has(n));const records=data.get(n);
      const request=work=>{
        const req={};tx.pending++;setImmediate(()=>{
          if(tx.ended)return;
          try{req.result=work();req.onsuccess?.()}catch(error){req.error=tx.error=error;tx.ended=true;req.onerror?.();tx.onerror?.();tx.onabort?.();return}
          tx.pending--;finish();
        });return req;
      };
      return {get:key=>request(()=>{this.reads.push(n);return structuredClone(records.get(key))}),
        put:(value,key)=>request(()=>{
          this.writes.push(n);
          if(this.failWrites>0){this.failWrites--;throw Object.assign(Error('quota'),{name:'QuotaExceededError'})}
          records.set(key,structuredClone(value));return key;
        }),delete:key=>request(()=>records.delete(key)),
        openCursor:()=>{
          this.scans.push(n);let items;const req={};let i=0;
          const step=()=>{tx.pending++;setImmediate(()=>{
            if(tx.ended)return;
            items??=[...records];const item=items[i++];req.result=item?{key:item[0],value:structuredClone(item[1]),continue:step}:null;
            req.onsuccess?.();tx.pending--;finish();
          })};step();return req;
        }};
    },abort(){tx.ended=true;tx.onabort?.()}};
    const finish=()=>{setImmediate(()=>{
      if(tx.ended||tx.pending)return;tx.ended=true;
      if(mode==='readwrite')for(const [n,records]of data)this.stores.set(n,records);
      tx.oncomplete?.();
    })};finish();return tx;
  }
}


test('leader and follower hit persistent video bytes locally, without RPC or remote fetch', async (t) => {
  const old=globalThis.indexedDB;
  const idb=new FakeVideoIndexedDB();globalThis.indexedDB=idb;
  t.after(()=>{globalThis.indexedDB=old});
  const {createIdbVideoStore}=await import('../web/src/net/videos.js');
  const path='/api/sessions/12345678-1234-1234-1234-123456789abc/uploads/abcdefghijklmnopqrstuvwx.mp4';
  await createIdbVideoStore({indexedDB:idb}).put(path,new Blob(['local'],{type:'video/mp4'}));
  const {tab,requests}=makeFixture(t);
  const a=tab('A'),b=tab('B');a.connection.start('one');b.connection.start('one');
  await until(()=>b.connection.status.state==='connected','follower not connected');
  let rpc=0;
  for(const page of [a,b]){
    const send=page.win.BroadcastChannel.prototype.postMessage;
    page.win.BroadcastChannel.prototype.postMessage=function(message){if(message.type==='rpc')rpc++;return send.call(this,message)};
  }
  const count=requests.length;
  for(const page of [a,b]){
    const net=createNet(page.transport);
    assert.match(await net.loadVideo(path),/^blob:/);
    assert.ok(net.peekVideo(path));
    page.transport.dispose();
  }
  assert.equal(requests.length,count);assert.equal(rpc,0);
  assert.equal(idb.stores.get('blobs').has(path),true);
  const source=readFileSync('web/src/remote/tab-relay.js','utf8');
  assert.match(source,/createTransport\(\{connection, videoStore: null/);
});
