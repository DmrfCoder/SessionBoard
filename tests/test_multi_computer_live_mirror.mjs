import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';

import {createLocalComputerManager} from '../web/src/computers/local-manager.js';
import {createComputerPool} from '../web/src/remote/computer-pool.js';
import frontend from './harness/frontend.cjs';

function fakeTimers() {
  let nextId = 0;
  const intervals = new Map();
  const timeouts = new Map();
  return {
    intervals,
    timeouts,
    setInterval(fn, ms) { intervals.set(++nextId, {fn, ms}); return nextId; },
    clearInterval(id) { intervals.delete(id); },
    setTimeout(fn, ms) { timeouts.set(++nextId, {fn, ms}); return nextId; },
    clearTimeout(id) { timeouts.delete(id); },
  };
}

function fakeSource() {
  const listeners = new Map();
  return {
    readyState: 0,
    addEventListener(type, fn) { listeners.set(type, fn); },
    close() { this.readyState = 2; },
    emit(type, data) {
      if (type === 'open') this.readyState = 1;
      if (type === 'error') this.readyState = 0;
      const event = {data};
      this['on' + type]?.(event);
      listeners.get(type)?.(event);
    },
  };
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}

async function checkSwitch(manager, target) {
  const slow = deferred();
  const calls = [];
  const unsubscribeSlow = manager.subscribeSwitch(async () => {
    calls.push('slow');
    await slow.promise;
  });
  const unsubscribeThrow = manager.subscribeSwitch(() => { throw new Error('listener failed'); });
  const unsubscribeFast = manager.subscribeSwitch(({id}) => calls.push(id));
  try {
    const switched = manager.switchTo(target);
    assert.deepEqual(calls, ['slow', target]);
    const pending = Symbol('pending');
    const next = await Promise.race([switched, Promise.resolve(pending)]);
    assert.notEqual(next, pending, 'switch resolves while the first listener is pending');
    assert.equal(next.id, target);
    slow.reject(new Error('background request failed'));
  } finally {
    slow.resolve();
    unsubscribeSlow();
    unsubscribeFast();
    unsubscribeThrow();
  }
}

test('local computer switching and peer events share one manager stream', async (t) => {
  const timers = fakeTimers();
  const sources = [];
  const peers = ['one', 'two'].map((id) => ({id, state: 'connected', totalCount: 0}));
  const response = {ok: true, json: async () => ({peers})};
  let pendingFetch;
  let fetchCount = 0;
  const manager = createLocalComputerManager({
    directFetch: async () => { fetchCount++; return pendingFetch?.promise ?? response; },
    net: {use() {}},
    localTransport: {
      events(path) {
        assert.equal(path, '/api/events');
        const source = fakeSource();
        sources.push(source);
        return source;
      },
    },
    setIntervalFn: timers.setInterval,
    clearIntervalFn: timers.clearInterval,
  });
  t.after(() => manager.dispose());

  manager.start();
  manager.start();
  await manager.whenReady();
  await checkSwitch(manager, 'one');
  assert.equal(sources.length, 1);
  assert.equal(fetchCount, 1);
  assert.equal([...timers.intervals.values()][0].ms, 15000);

  const events = [];
  const unsubscribe = manager.subscribeEvents((detail) => events.push(detail));
  const source = sources[0];
  pendingFetch = deferred();
  const refresh = manager.refreshPeers();
  source.emit('open');
  source.emit('message', 'boot.1');
  source.emit('message', 'boot.1');
  source.emit('peer', '{invalid');
  const updated = [];
  manager.subscribe((computers) => updated.push(computers.find(({id}) => id === 'two').runningCount));
  const metrics = {totalCount: 7, runningCount: 3, unreadCount: 2, pendingCount: 4, attentionCount: 5};
  source.emit('peer', JSON.stringify({id: 'two', state: 'connected', reason: null, mirrorRev: 12, mirrorLive: true, eventToken: 'boot.3', ...metrics}));
  source.emit('peer', JSON.stringify({id: 'one', state: 'waiting', reason: 'retry', mirrorRev: 8, mirrorLive: false}));
  assert.equal(updated[0], 3);
  assert.deepEqual(events, [
    {id: 'local', source: 'status', live: true, connected: true},
    ...peers.map(({id}) => ({id, source: 'status', live: false, connected: true})),
    {id: 'local', token: 'boot.1', source: 'sse', connected: true, initial: true},
    {id: 'two', source: 'status', live: true, connected: true},
    {id: 'two', token: '12', eventToken: 'boot.3', mirrorRev: 12, mirrorLive: true, state: 'connected', source: 'peer-sse', connected: true, initial: true},
    {id: 'one', token: '8', eventToken: null, mirrorRev: 8, mirrorLive: false, state: 'waiting', source: 'peer-sse', connected: false, initial: true},
  ]);
  pendingFetch.resolve(response);
  await refresh;
  const two = manager.list().find(({id}) => id === 'two');
  for (const [key, value] of Object.entries(metrics)) assert.equal(two[key], value);
  assert.equal(manager.active().reason, 'retry');
  assert.equal(manager.isEventsLive('local'), true);
  assert.equal(manager.isEventsLive('two'), true);
  assert.equal(manager.isEventsLive('one'), false);
  assert.equal([...timers.intervals.values()][0].ms, 60000);

  source.emit('error');
  assert.equal(manager.isEventsLive('two'), false);
  assert.equal([...timers.intervals.values()][0].ms, 15000);
  assert.deepEqual(events.slice(-2), [
    {id: 'local', source: 'status', live: false, connected: true},
    {id: 'two', source: 'status', live: false, connected: true},
  ]);
  source.emit('message', 'boot.2');
  assert.deepEqual(events.at(-1), {id: 'local', token: 'boot.2', source: 'sse', connected: true, initial: false});
  const received = events.length;
  unsubscribe();
  source.emit('message', 'boot.3');
  assert.equal(events.length, received);
  const removal = pendingFetch = deferred();
  const beforeRemoval = fetchCount;
  source.emit('peer', JSON.stringify({id: 'two', state: 'removed'}));
  assert.equal(fetchCount, beforeRemoval + 1);
  removal.resolve({ok: true, json: async () => ({peers: peers.slice(0, 1)})});
  await new Promise(setImmediate);
  assert.equal(manager.list().some(({id}) => id === 'two'), false);
  manager.dispose();
  assert.equal(source.readyState, 2);
  assert.equal(timers.intervals.size, 0);
});

test('cloud pool keeps eight warm streams, falls back per device and reconciles on resume', async (t) => {
  const timers = fakeTimers();
  const sources = [];
  const requests = [];
  const connections = new Map();
  function managedRelay() {
    const subscribers = new Set();
    const connection = {
      status: {state: 'idle'},
      start(id) { this.id = id; connections.set(id, this); this.setStatus('connected'); },
      stop() { this.setStatus('stopped'); },
      resume() {},
      setStatus(state) {
        this.status = {state};
        for (const fn of subscribers) fn(this.status);
      },
      subscribe(fn) { subscribers.add(fn); return () => subscribers.delete(fn); },
    };
    const transport = {
      events(path) {
        assert.equal(path, '/api/events');
        const source = Object.assign(fakeSource(), {id: connection.id});
        sources.push(source);
        return source;
      },
      async request(path) {
        requests.push({id: connection.id, path});
        return {ok: true, json: async () => ({total_count: 6})};
      },
      dispose() {},
    };
    return {connection, transport};
  }

  const {privateKey} = await crypto.subtle.generateKey({name: 'ECDSA', namedCurve: 'P-256'}, false, ['sign', 'verify']);
  const publicKey = new Uint8Array(65);
  publicKey[0] = 4;
  const records = Array.from({length: 9}, (_, i) => ({
    agentId: 'agent-' + i, slug: 'computer-' + i,
    devicePrivateKey: privateKey, agentPublic: publicKey, devicePublic: publicKey,
  }));
  const pool = createComputerPool({
    endpoint: 'wss://example.test/v1/client',
    keys: {delete: async () => {}},
    win: timers,
    net: {use() {}},
    tabRelay: {createManagedRelay: managedRelay},
  });
  t.after(() => pool.dispose());

  const events = [];
  const unsubscribe = pool.subscribeEvents((detail) => events.push(detail));
  pool.init(records[0], records);
  assert.equal(sources.length, 8);
  assert.equal(connections.size, 8);
  assert.equal(new Set(sources.map(({id}) => id)).size, 8);
  for (const source of sources) {
    source.emit('open');
    source.emit('message', 'boot.1');
    source.emit('message', 'boot.1');
    assert.equal(pool.isEventsLive(source.id), true);
  }
  assert.deepEqual(events.filter(({source}) => source === 'sse'),
    sources.map(({id}) => ({id, token: 'boot.1', source: 'sse', connected: true, initial: true})));
  assert.deepEqual(events.filter(({source}) => source === 'status'),
    sources.map(({id}) => ({id, source: 'status', live: true, connected: true})));
  const poll = [...timers.intervals.values()][0];
  assert.equal(poll.ms, 60000);
  const summaryRequests = () => requests.filter(({path}) => path === '/api/summary');
  poll.fn();
  assert.deepEqual(summaryRequests(), []);

  const failed = sources[1];
  failed.emit('error');
  assert.equal(pool.isEventsLive(failed.id), true);
  assert.equal([...timers.timeouts.values()][0].ms, 5000);
  failed.emit('ping');
  assert.equal(timers.timeouts.size, 0);
  failed.emit('error');
  const [[timer, grace]] = timers.timeouts;
  timers.timeouts.delete(timer);
  grace.fn();
  assert.equal(pool.isEventsLive(failed.id), false);
  assert.deepEqual(events.at(-1), {id: failed.id, source: 'status', live: false, connected: true});
  poll.fn();
  assert.deepEqual(summaryRequests(), [{id: failed.id, path: '/api/summary'}]);
  const releaseMirror = pool.subscribeEvents(() => {}, {mirrorsSessions: true});
  poll.fn();
  assert.equal(summaryRequests().length, 1, 'the list mirror owns fallback while mounted');
  releaseMirror();
  failed.emit('open');
  assert.equal(pool.isEventsLive(failed.id), true);
  failed.emit('message', 'boot.2');
  assert.deepEqual(events.at(-1), {id: failed.id, token: 'boot.2', source: 'sse', connected: true, initial: false});

  pool.pauseBackgroundProbes();
  events.length = 0;
  pool.resumeBackgroundProbes();
  assert.deepEqual(events, sources.map(({id}) => ({id, source: 'resume', connected: true})));
  events.length = 0;
  pool.resumeAll();
  assert.equal(events.length, 8);

  const cold = records.find(({agentId}) => !connections.has(agentId)).agentId;
  await checkSwitch(pool, cold);
  assert.equal(sources.length, 9);
  assert.equal(sources.filter(({readyState}) => readyState !== 2).length, 8);
  assert.equal([...connections.values()].filter(({status}) => status.state === 'connected').length, 8);

  const activeSource = sources.at(-1);
  connections.get(cold).setStatus('waiting');
  assert.equal(activeSource.readyState, 2);
  connections.get(cold).setStatus('connected');
  assert.equal(sources.length, 10);
  await pool.remove(cold);
  assert.equal(sources[9].readyState, 2);

  unsubscribe();
  const dispatched = events.length;
  pool.resumeAll();
  assert.equal(events.length, dispatched);
  pool.dispose();
  assert.ok(sources.every(({readyState}) => readyState === 2));
  assert.equal(timers.intervals.size, 0);
});

test('foreground uses the raw peer event while clean round trips retain the list mirror', async () => {
  const ids = ['first', 'second'];
  const computers = ids.map(id => ({id, state: 'connected', mirrorRev: 2}));
  const switches = new Set(), listeners = new Set();
  const timers = fakeTimers();
  const requests = [];
  let active = 'first';
  let notify;
  const transports = new Map(ids.map(id => [id, {async request(path) {
    requests.push([id, path]);
    return {ok: true, json: async () => ({sessions: [{session_id: id, status: 'completed'}]})};
  }}]));
  const context = vm.createContext({
    Tatai: {computers: {
      mode: 'local', list: () => computers, activeId: () => active, isEventsLive: () => true,
      transportFor: id => transports.get(id), subscribe(fn) { notify = fn; },
      subscribeSwitch(fn) { switches.add(fn); },
      subscribeEvents(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    }, net: {events() { assert.fail('duplicate event stream'); }}},
    document: {visibilityState: 'visible', addEventListener() {}},
    setTimeout: timers.setTimeout.bind(timers), clearTimeout: timers.clearTimeout.bind(timers),
    tasks: [{session_id: 'first', status: 'completed'}], selected: 'first',
    initialTasksLoaded: true, tasksHydratedFromCache: false,
    messageNodes: new Map(), confirmationBySession: new Map(), optimisticBySession: new Map(),
    modelCatalog: [], antigravityStatus: null, eventSource: null,
    selectionGeneration: 0, kickTimer: null, pollTimer: null, liveEvents: false,
    refreshBusy: null, refreshAgain: false, messagesAbort: null, messagesBusy: null,
    messagesAgain: false, syncFailed: false, staleSince: 0, shownStamp: null,
    lastSelectedRunning: null, hostFilter: 'all', statusFilter: 'all', showArchived: false,
    taskSearchQuery: '', listSignature: '', list: {scrollTop: 0}, promptDrafts: {save() {}},
    $: () => null, matchMedia: () => ({matches: true}),
    select(id) { context.selected = id; }, renderList() {},
    refresh() { requests.push([active, 'foreground']); },
    loadModels() {}, loadUsageLimits() {}, loadClaudeUsage() {}, loadAntigravityUsage() {},
  });
  vm.runInContext(frontend.legacy('message-cache.js', 'live-updates.js', 'computer-switch.js'), context);
  await new Promise(setImmediate);
  requests.length = 0;
  context.connectEvents();
  const emit = (id, eventToken, mirrorRev = 2, initial = false) => {
    for (const fn of listeners) fn({id, eventToken, mirrorRev, token: String(mirrorRev),
      source: 'peer-sse', connected: true, mirrorLive: true, initial});
  };
  const switchTo = id => {
    const prevId = active;
    active = id;
    notify(computers, active);
    for (const fn of switches) fn({id, prevId});
  };
  emit('first', 'boot.1', 2, true);
  emit('second', 'boot.1', 2, true);
  emit('second', 'boot.2');
  assert.ok([...timers.timeouts.values()].every(timer => timer.ms === 60000));
  switchTo('second');
  assert.equal(context.selected, 'second');
  assert.equal(vm.runInContext("computerSnapshots.get('first').mirrorToken", context), '2');
  switchTo('first');
  assert.equal(context.selected, 'first');
  await new Promise(setImmediate);
  assert.deepEqual(requests, []);

  emit('first', 'boot.2');
  const [[handle, kick]] = [...timers.timeouts].filter(([, timer]) => timer.ms === 120);
  timers.timeouts.delete(handle);
  kick.fn();
  assert.deepEqual(requests, [['first', 'foreground']]);
  emit('first', 'boot.2');
  assert.ok(![...timers.timeouts.values()].some(timer => timer.ms === 120));
  emit('first', 'boot.2', 3);
  assert.ok([...timers.timeouts.values()].some(timer => timer.ms === 120));
  emit('second', 'boot.3', 3);
  const [[backgroundHandle, background]] = [...timers.timeouts].filter(([, timer]) => timer.ms === 150);
  timers.timeouts.delete(backgroundHandle);
  background.fn();
  await new Promise(setImmediate);
  assert.deepEqual(requests, [['first', 'foreground'], ['second', '/api/sessions']]);

  vm.runInContext("for (let i=0;i<10;i++) saveComputerSnapshot('extra-'+i, {})", context);
  assert.equal(vm.runInContext('computerSnapshots.size', context), 9);
  assert.equal(vm.runInContext("computerSnapshots.has('first')", context), true);
});
