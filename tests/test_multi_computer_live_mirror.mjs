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
    directFetch: async (path) => { if(path.endsWith('/viewer'))return {ok:true}; fetchCount++; return pendingFetch?.promise ?? response; },
    net: {use() {}},
    localTransport: {
      events(path) {
        assert.match(path, /^\/api\/events\?viewer=1&vid=[A-Za-z0-9_-]{8,64}&visible=1$/);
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
    doc: (t.viewerDoc = {visibilityState:'visible'}),
    hiddenSseGraceMs: 42,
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

  t.viewerDoc.visibilityState = 'hidden';
  pool.pauseBackgroundProbes();
  assert.equal(sources.filter(source=>source.readyState!==2).length,8);
  const [hiddenHandle,hiddenTimer]=[...timers.timeouts].find(([,timer])=>timer.ms===42);
  timers.timeouts.delete(hiddenHandle);hiddenTimer.fn();
  assert.equal(sources.filter(source=>source.readyState!==2).length,1);
  assert.equal(sources.find(source=>source.id===pool.activeId()).readyState,1);
  t.viewerDoc.visibilityState = 'visible';
  const oldSourceCount=sources.length;
  events.length = 0;
  pool.resumeBackgroundProbes();
  assert.equal(sources.length,oldSourceCount+7);
  assert.equal(events.filter(event=>event.source==='resume').length,8);
  events.length = 0;
  pool.resumeAll();
  assert.equal(events.length, 8);

  const cold = records.find(({agentId}) => !connections.has(agentId)).agentId;
  await checkSwitch(pool, cold);
  assert.equal(sources.length, oldSourceCount+8);
  assert.equal(sources.filter(({readyState}) => readyState !== 2).length, 8);
  assert.equal([...connections.values()].filter(({status}) => status.state === 'connected').length, 8);

  const activeSource = sources.at(-1);
  connections.get(cold).setStatus('waiting');
  assert.equal(activeSource.readyState, 2);
  connections.get(cold).setStatus('connected');
  assert.equal(sources.length, oldSourceCount+9);
  await pool.remove(cold);
  assert.ok(sources.filter(source=>source.id===cold).every(source=>source.readyState===2));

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
  const renderList = context.renderList;
  vm.runInContext(frontend.legacy('message-cache.js', 'live-updates.js', 'task-list.js', 'computer-switch.js'), context);
  context.renderList = renderList;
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
  const [[backgroundHandle, background]] = [...timers.timeouts].filter(([, timer]) => timer.ms === 20);
  timers.timeouts.delete(backgroundHandle);
  background.fn();
  await new Promise(setImmediate);
  assert.deepEqual(requests, [['first', 'foreground'], ['second', '/api/sessions']]);

  vm.runInContext("for (let i=0;i<10;i++) saveComputerSnapshot('extra-'+i, {})", context);
  assert.equal(vm.runInContext('computerSnapshots.size', context), 9);
  assert.equal(vm.runInContext("computerSnapshots.has('first')", context), true);
});

test('recently finished trackers retain each computer through switches, background completion and local clearing', () => {
  let active = 'local';
  const context = vm.createContext({
    tasks: [], tasksOwnerComputerId: 'local', initialTasksLoaded: true,
    currentActiveComputerId: () => active,
    localStorage: {getItem: () => null},
    isTaskPending: () => false, statusFilter: 'running', hostFilter: 'all',
    taskSearchQuery: '', listSignature: '', markRead() {},
    promptTime: () => 0, activityTime: task => task.last_activity_at || 0,
  });
  vm.runInContext(frontend.legacy('task-list.js', 'message-cache.js'), context);
  vm.runInContext("statusFilter='running';renderList=()=>{};renderListPreservingTitleInput=()=>{}", context);
  const initial = context.getRunningTracker('local');
  const row = (session_id, status) => ({session_id, status});
  const switchTo = (id, rows, loaded = true) => {
    active = id;
    context.activateRunningTracker(id);
    context.tasksOwnerComputerId = id;
    context.initialTasksLoaded = loaded;
    context.tasks = rows;
    context.syncRunningRecentFinished();
  };
  const recent = id => [...context.getRunningTracker(id).recent.keys()].sort();
  const aRunning = [row('shared', 'running'), row('a-later', 'running')];
  switchTo('local', aRunning);
  const aPartial = [row('shared', 'completed'), row('a-later', 'running')];
  switchTo('local', aPartial);
  assert.deepEqual(recent('local'), ['shared']);
  switchTo('B', [row('shared', 'running')]);
  assert.deepEqual(recent('B'), [], 'B does not inherit A completed rows');
  switchTo('local', aPartial);
  assert.deepEqual(recent('local'), ['shared'], 'A survives B rendering');
  assert.equal(context.getRunningTracker('local'), initial, 'initial single-device references remain valid');
  switchTo('B', [row('shared', 'completed')]);
  context.syncRunningRecentFinishedFor('local', [row('shared', 'completed'), row('a-later', 'completed')]);
  assert.deepEqual(recent('local'), ['a-later', 'shared'], 'background completion preserves prior rows');
  assert.deepEqual(recent('B'), ['shared'], 'background update does not activate A');
  switchTo('local', [row('shared', 'completed'), row('a-later', 'completed')]);
  assert.equal(context.visibleRunningRecentFinished().length, 2);
  context.syncRunningRecentFinishedFor('C', [row('c-old', 'running')]);
  context.syncRunningRecentFinishedFor('C', [row('c-old', 'completed')]);
  switchTo('C', [], false);
  assert.deepEqual(recent('C'), ['c-old'], 'cold first-packet gap does not clear C');
  assert.deepEqual(recent('local'), ['a-later', 'shared']);
  context.initialTasksLoaded = true;
  context.tasksOwnerComputerId = 'B';
  context.syncRunningRecentFinished();
  assert.deepEqual(recent('C'), ['c-old'], 'wrong-owner list does not clear C');
  switchTo('B', [row('shared', 'completed')]);
  context.dismissRunningRecentFinished('shared');
  assert.deepEqual(recent('B'), []);
  assert.deepEqual(recent('local'), ['a-later', 'shared'], 'same session ID dismissal stays device-local');
  context.syncRunningRecentFinishedFor('B', [row('b-new', 'running')]);
  switchTo('B', [row('b-new', 'completed')]);
  context.clearRunningRecentFinished();
  assert.deepEqual(recent('B'), []);
  assert.deepEqual(recent('local'), ['a-later', 'shared']);
  assert.deepEqual(recent('C'), ['c-old']);
});

test('first peer frame compares known revision, token and connection before suppressing foreground refresh', async (t) => {
  for (const scenario of [
    {name: 'revision advances', state: 'connected', rev: 2, token: 'wm.1', initial: false},
    {name: 'event token advances', state: 'connected', rev: 1, token: 'wm.2', initial: false},
    {name: 'waiting becomes connected', state: 'waiting', rev: 1, token: 'wm.1', initial: false},
    {name: 'same-version initial snapshot', state: 'connected', rev: 1, token: 'wm.1', initial: true},
  ]) {
    await t.test(scenario.name, async () => {
      const timers = fakeTimers();
      const source = fakeSource();
      const manager = createLocalComputerManager({
        directFetch: async () => ({ok: true, json: async () => ({peers: [{
          id: 'workmac', state: scenario.state, mirrorRev: 1, eventToken: 'wm.1', mirrorLive: true,
        }]})}),
        net: {use() {}}, localTransport: {events: () => source},
        setIntervalFn: timers.setInterval, clearIntervalFn: timers.clearInterval,
      });
      try {
        manager.start();
        await manager.whenReady();
        await manager.switchTo('workmac');
        const context = vm.createContext({
          Tatai: {computers: manager, net: {events() { assert.fail('duplicate stream'); }}},
          document: {visibilityState: 'visible'}, eventSource: null, kickTimer: null, pollTimer: null,
          liveEvents: false, setTimeout: timers.setTimeout, clearTimeout: timers.clearTimeout,
        });
        vm.runInContext(frontend.legacy('live-updates.js'), context);
        let kicks = 0;
        context.kick = () => { kicks++; };
        context.schedulePoll = () => {};
        context.connectEvents();
        const events = [];
        manager.subscribeEvents(event => events.push(event));
        source.emit('peer', JSON.stringify({id: 'workmac', state: 'connected',
          mirrorRev: scenario.rev, eventToken: scenario.token, mirrorLive: true}));
        const event = events.find(event => event.source === 'peer-sse');
        assert.equal(event.initial, scenario.initial);
        assert.equal(kicks, scenario.initial ? 0 : 1, 'real first transition wakes the active view');
        source.emit('peer', JSON.stringify({id: 'workmac', state: 'connected',
          mirrorRev: scenario.rev, eventToken: scenario.token, mirrorLive: true}));
        assert.equal(kicks, scenario.initial ? 0 : 1, 'duplicate frame does not refresh');
      } finally { manager.dispose(); }
    });
  }
});

test('peer events drive foreground and background completed sections across three real manager switches', async () => {
  class Node {
    constructor(tag = 'div') {
      this.tagName = tag; this.children = []; this.dataset = {}; this.style = {};
      this.attrs = {}; this.text = ''; this.scrollTop = 0; this.value = '';
      this.className = ''; this.classList = {add() {}, remove() {}, toggle() {}, contains: () => false};
    }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    setAttribute(k, v) { this.attrs[k] = v; }
    addEventListener() {}
    querySelector() { return null; }
    querySelectorAll() { return []; }
    set textContent(v) { this.text = String(v); this.children = []; }
    get textContent() { return this.text + this.children.map(n => n.textContent || '').join(''); }
    get childElementCount() { return this.children.length; }
  }
  const timers = fakeTimers(), source = fakeSource(), requests = [];
  const row = (id, status = 'running') => ({session_id: id, title: id, status, provider: 'codex'});
  const data = new Map([
    ['local', []], ['workmac', [row('wm-1'), row('wm-2')]], ['devbox', [row('db-1')]],
  ]);
  const request = async (id, path) => {
    requests.push([id, path]);
    const sessionId = path.match(/^\/api\/sessions\/([^/]+)\/read$/)?.[1];
    if (sessionId) data.get(id).find(task => task.session_id === sessionId).unread = false;
    return {ok: true, status: 200, json: async () => path.startsWith('/api/sessions?')||path === '/api/sessions'
      ? {sessions: data.get(id).map(t => ({...t}))} : {messages: [], revision: 0}};
  };
  const manager = createLocalComputerManager({
    directFetch: async path => path !== '/api/peers' ? request(path.split('/')[3], '/' + path.split('/').slice(4).join('/')) : ({ok: true, json: async () => ({peers: ['workmac', 'devbox'].map(id => ({
      id, state: 'connected', mirrorLive: true, mirrorRev: 1, eventToken: id + '.1',
    }))})}),
    net: {use() {}}, localTransport: {events: () => source, request: path => request('local', path)},
    setIntervalFn: timers.setInterval, clearIntervalFn: timers.clearInterval,
  });
  const list = new Node('nav'), elements = new Map(['total', 'running'].map(id => [id, new Node()]));
  const context = vm.createContext({
    Tatai: {computers: manager, net: {request: path => request(manager.activeId(), path)}},
    document: {visibilityState: 'visible', addEventListener() {}, querySelectorAll: () => [],
      createElement: tag => new Node(tag), createTextNode: text => Object.assign(new Node('#text'), {textContent: text})},
    $: id => elements.get(id) || null, list, tasks: [], selected: null, draft: null,
    localStorage: {getItem: () => null, setItem() {}},
    setTimeout: timers.setTimeout, clearTimeout: timers.clearTimeout,
    initialTasksLoaded: true, tasksHydratedFromCache: false,
    refreshBusy: null, refreshAgain: false, syncFailed: false,
    kickTimer: null, pollTimer: null, eventSource: null, liveEvents: false,
    selectionGeneration: 0, messagesAbort: null, messagesBusy: null, messagesAgain: false,
    messageNodes: new Map(), confirmationBySession: new Map(), optimisticBySession: new Map(),
    promptDrafts: {save() {}}, modelCatalog: [], antigravityStatus: null,
    serverMessages: [], shownStamp: '', lastMessagesAt: 0, lastSelectedRunning: null,
    staleSince: 0, listSignature: '', restoringListScroll: false, savedListScrollTop: 0,
    listScrollFrame: 0, matchMedia: () => ({matches: false}),
    isTaskPending: () => false, promptTime: () => 0, activityTime: task => task.last_activity_at || 0, isListVisible: () => false,
    showTask() {}, showSync() {}, prefetchConversations() {},
    loadModels() {}, loadUsageLimits() {}, loadClaudeUsage() {}, loadAntigravityUsage() {},
    select(id) { context.selected = id; },
    fetchBoardJson: async path => (await request(manager.activeId(), path)).json(),
  });
  const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(setImmediate); };
  const flushEvents = async () => {
    for (let round = 0; round < 12; round++) {
      const jobs = [...timers.timeouts.entries()].filter(([, job]) => job.ms <= 350);
      for (const [id, job] of jobs) { timers.timeouts.delete(id); job.fn(); }
      await settle();
      if (!jobs.length) break;
    }
  };
  try {
    manager.start(); await manager.whenReady(); source.emit('open');
    vm.runInContext(frontend.legacy('message-cache.js', 'task-list.js', 'live-updates.js', 'refresh.js', 'computer-switch.js'), context);
    // Keep the real list renderer/section/filter logic; replace only individual row decoration.
    context.listRow = task => Object.assign(new Node('article'), {textContent: task.session_id});
    context.markRead = id => {
      context.tasks.find(task => task.session_id === id).unread = false;
      return request(manager.activeId(), '/api/sessions/' + id + '/read').then(response => response.ok);
    };
    context.redrawMarkedReads = () => context.renderList();
    context.syncContentSearch = () => {};
    context.connectEvents();
    await flushEvents();
    assert.ok(requests.some(([id, path]) => id === 'workmac' && path.startsWith('/api/sessions')));
    assert.ok(requests.some(([id, path]) => id === 'devbox' && path.startsWith('/api/sessions')));
    source.emit('peer', JSON.stringify({id: 'workmac', state: 'connected', mirrorLive: true, mirrorRev: 1, eventToken: 'workmac.1'}));
    source.emit('peer', JSON.stringify({id: 'devbox', state: 'connected', mirrorLive: true, mirrorRev: 1, eventToken: 'devbox.1'}));
    const recentIds = () => list.children.filter(n => n.className === 'recent-finished-group')
      .flatMap(n => n.children.slice(1).map(row => row.textContent));
    const emit = (id, rev, token) => source.emit('peer', JSON.stringify({id, state: 'connected',
      mirrorLive: true, mirrorRev: rev, eventToken: token}));
    await manager.switchTo('workmac'); await flushEvents();
    vm.runInContext("statusFilter='running';renderList()", context);
    Object.assign(data.get('workmac')[0],{status: 'completed', unread: true}); emit('workmac', 2, 'wm.2'); await flushEvents();
    assert.deepEqual(recentIds(), ['wm-1']);
    assert.ok(list.textContent.includes('wm-2'));
    await manager.switchTo('devbox'); await flushEvents();
    assert.equal(list.textContent.includes('wm-1'), false);
    vm.runInContext("statusFilter='running';renderList()", context);
    Object.assign(data.get('devbox')[0],{status: 'completed', unread: true}); emit('devbox', 2, 'db.2'); await flushEvents();
    assert.deepEqual(recentIds(), ['db-1']);
    await context.clearRunningRecentFinished();
    assert.deepEqual(recentIds(), []);
    assert.deepEqual(requests.filter(([, path]) => path.endsWith('/read')), [['devbox','/api/sessions/db-1/read']]);
    assert.equal(data.get('devbox')[0].unread, false);
    assert.equal(data.get('workmac')[0].unread, true);
    data.get('workmac')[1].status = 'completed'; emit('workmac', 3, 'wm.3'); await flushEvents();
    assert.equal(context.getRunningTracker('workmac').recent.size, 2);
    assert.equal(vm.runInContext("computerSnapshots.get('workmac').tasks.find(t=>t.session_id==='wm-2').status", context), 'completed');
    vm.runInContext("computerSnapshots.get('workmac').statusFilter='unread'", context);
    await manager.switchTo('workmac'); await flushEvents();
    assert.equal(vm.runInContext('statusFilter', context), 'running');
    assert.deepEqual(recentIds().sort(), ['wm-1', 'wm-2']);
    assert.equal(context.getRunningTracker('devbox').recent.size, 0);
  } finally {
    manager.dispose();
    vm.runInContext('for(const entry of bgSyncEntries.values())pauseBackgroundSync(entry)', context);
    timers.timeouts.clear(); timers.intervals.clear();
    assert.equal(source.readyState, 2);
  }
});


test('local viewer visibility, close and listener lifetime are explicit', async () => {
  const docListeners=new Map(),winListeners=new Map(),calls=[],sources=[];
  const doc={visibilityState:'visible',addEventListener:(type,fn)=>docListeners.set(type,fn),removeEventListener:type=>docListeners.delete(type)};
  const win={addEventListener:(type,fn)=>winListeners.set(type,fn),removeEventListener:type=>winListeners.delete(type)};
  const timers=fakeTimers();
  const manager=createLocalComputerManager({doc,win,net:{use(){}},
    directFetch:async(path,opts)=>{calls.push({path,opts});return {ok:true,json:async()=>({peers:[]})}},
    localTransport:{events:path=>{sources.push(path);return fakeSource()}},
    setIntervalFn:timers.setInterval,clearIntervalFn:timers.clearInterval});
  manager.start();await manager.whenReady();
  const vid=new URL('http://test'+sources[0]).searchParams.get('vid');
  assert.match(vid,/^[A-Za-z0-9_-]{8,64}$/);
  doc.visibilityState='hidden';docListeners.get('visibilitychange')();
  let report=calls.filter(c=>c.path.endsWith('/viewer')).at(-1);
  assert.deepEqual(JSON.parse(report.opts.body),{viewer_id:vid,visible:false});assert.equal(report.opts.keepalive,true);
  doc.visibilityState='visible';docListeners.get('visibilitychange')();await new Promise(setImmediate);
  report=calls.filter(c=>c.path.endsWith('/viewer')).at(-1);
  assert.equal(JSON.parse(report.opts.body).visible,true);
  winListeners.get('pagehide')({persisted:false});
  assert.equal(JSON.parse(calls.filter(c=>c.path.endsWith('/viewer')).at(-1).opts.body).closing,true);
  manager.dispose();assert.equal(docListeners.size,0);assert.equal(winListeners.size,0);
});

function backgroundHarness(request) {
  const timers=fakeTimers();let active='front';
  const transport={request};
  const context=vm.createContext({AbortController,
    document:{visibilityState:'visible',addEventListener(){}},
    setTimeout:timers.setTimeout.bind(timers),clearTimeout:timers.clearTimeout.bind(timers),
    Tatai:{computers:{mode:'local',activeId:()=>active,transportFor:()=>transport,isEventsLive:()=>true}},
    tasks:[],selected:null,serverMessages:[],conversationMessagesPath:(id,n=0,rev,stamp)=>'/api/sessions/'+id+'/messages?since='+n+'&rev='+rev+'&stamp='+stamp+'&pv=2',mergeMessages:(old,data)=>data.unchanged?old:[...old,...data.messages]});
  vm.runInContext(frontend.legacy('message-cache.js','refresh.js','computer-switch.js'),context);
  vm.runInContext("var messageCache=createMessageCache(null,120); bgSyncEntries.set('peer',{id:'peer',generation:0,busy:false,again:false,eventTimer:null,pollTimer:null,focus:null});",context);
  return {context,timers,setActive:id=>active=id};
}

test('background and foreground share active-list revisions; old peers and missing bases recover',async()=>{
  const requests=[];let n=0;
  const {context}=backgroundHarness(async(path)=>{
    requests.push(path);n++;
    const data=n===1?{sessions_rev:'r1',include_archived:false,sessions:[{session_id:'a',status:'completed',content_stamp:'c1'}]}
      :n===2?{delta:true,base_rev:'r1',sessions_rev:'r2',include_archived:false,upserted:[{session_id:'a',status:'completed',content_stamp:'c2'}]}
      :n===3?{delta:true,base_rev:'invalid',sessions_rev:'r3',upserted:[]}
      :{sessions_rev:'r3',include_archived:false,sessions:[{session_id:'a',status:'completed',content_stamp:'c3'}]};
    if(path.includes('/messages'))return {ok:true,json:async()=>({messages:[],revision:1,stamp:'c1'})};
    return {ok:true,json:async()=>data};
  });
  // Disable message work in this list-protocol test.
  vm.runInContext('messageCache=undefined',context);
  for(let i=0;i<3;i++)await context.syncBackgroundComputer('peer');
  assert.deepEqual(requests,['/api/sessions?include_archived=0','/api/sessions?include_archived=0&since_rev=r1',
    '/api/sessions?include_archived=0&since_rev=r2','/api/sessions?include_archived=0']);
  assert.equal(vm.runInContext("buildSessionsRequestPath(sessionsSyncState(computerCacheScope('peer')),{wantArchived:false})",context),'/api/sessions?include_archived=0&since_rev=r3');
  assert.equal(vm.runInContext("computerSnapshots.get('peer').tasks[0].content_stamp",context),'c3');
  const legacyRequests=[];
  const legacy=backgroundHarness(async path=>{legacyRequests.push(path);return path.includes('?')
    ?{ok:false,status:400}:{ok:true,json:async()=>({sessions:[]})}}).context;
  vm.runInContext('messageCache=undefined',legacy);
  await legacy.syncBackgroundComputer('peer');await legacy.syncBackgroundComputer('peer');
  assert.deepEqual(legacyRequests,['/api/sessions?include_archived=0','/api/sessions','/api/sessions']);
});

test('focus priorities are bounded and in-flight messages survive unrelated changes and switching',async()=>{
  const pending=deferred(),requests=[];
  const {context,setActive}=backgroundHarness(async(path,opts)=>{
    requests.push({path,opts});return pending.promise;
  });
  vm.runInContext(`computerSnapshots.set('peer',{selected:'primary',tasks:[
    {session_id:'primary',status:'completed',content_stamp:'p'},
    {session_id:'run',status:'running',content_stamp:'r'},
    {session_id:'unread',status:'completed',unread:true,content_stamp:'u'},
    {session_id:'needs',status:'completed',needs_input:true,content_stamp:'n'},
    ...Array.from({length:12},(_,i)=>({session_id:'cold'+i,status:'completed',content_stamp:'c',updated_at:i}))]});
    var entry=bgSyncEntries.get('peer');warmBackgroundFocus(entry,computerSnapshots.get('peer'));`,context);
  await new Promise(setImmediate);
  assert.match(requests[0].path,/primary\/messages/);
  const ranked=vm.runInContext("backgroundFocusTasks(computerSnapshots.get('peer')).map(t=>t.session_id)",context);
  assert.equal(ranked.length,10);assert.deepEqual(Array.from(ranked).slice(0,4),['primary','run','unread','needs']);
  // Unrelated row dirtiness must not discard this primary's response.
  vm.runInContext("computerSnapshots.get('peer').mirrorDirty=true;computerSnapshots.get('peer').tasks[1].content_stamp='r2';warmBackgroundFocus(entry,computerSnapshots.get('peer'));",context);
  assert.equal(requests[0].opts.signal.aborted,false);
  setActive('peer');vm.runInContext("var inflightPrefetches=new Map();function prefetchSessionKey(id){return computerCacheScope('peer')+id};tasksOwnerComputerId='peer';tasks=computerSnapshots.get('peer').tasks;stopBackgroundSync('peer',{preserveSessionId:'primary'});",context);
  assert.equal(requests[0].opts.signal.aborted,false);
  const adopted=vm.runInContext("inflightPrefetches.get(prefetchSessionKey('primary'))",context);
  assert.equal(adopted.stamp,'p');
  pending.resolve({ok:true,json:async()=>({messages:[{text:'ready'}],revision:1,stamp:'p'})});
  assert.equal((await adopted.promise).messages[0].text,'ready');
  await new Promise(setImmediate);
  assert.equal(vm.runInContext("messageCache.peekFor('peer','primary').messages[0].text",context),'ready');
  assert.equal(requests.length,1);
});


test('focus skips matching message stamps and fetches only changed rows incrementally',async()=>{
  const requests=[];
  const {context}=backgroundHarness(async path=>{requests.push(path);return {ok:true,json:async()=>({start:1,messages:[{text:'new'}],revision:2,stamp:'c2'})}});
  vm.runInContext(`computerSnapshots.set('peer',{selected:'same',tasks:[
    {session_id:'same',status:'completed',content_stamp:'c1'},
    {session_id:'changed',status:'running',content_stamp:'c2'}]});
    messageCache.saveFor('peer','same',[{text:'old'}],1,'c1');
    messageCache.saveFor('peer','changed',[{text:'old'}],1,'c1');
    warmBackgroundFocus(bgSyncEntries.get('peer'),computerSnapshots.get('peer'));`,context);
  await new Promise(setImmediate);
  assert.equal(requests.length,1);assert.match(requests[0],/changed\/messages\?since=1&rev=1&stamp=c1&pv=2/);
  assert.equal(vm.runInContext("messageCache.peekFor('peer','changed').messages.length",context),2);
});


test('own message stamp changes cancel obsolete focus and continue with the newest target',async()=>{
  const pending=deferred(),requests=[];
  const {context}=backgroundHarness(async(path,opts)=>{requests.push({path,opts});return requests.length===1?pending.promise:
    {ok:true,json:async()=>({messages:[{text:'latest'}],revision:2,stamp:'new'})}});
  vm.runInContext("computerSnapshots.set('peer',{tasks:[{session_id:'a',status:'running',content_stamp:'old'}]});warmBackgroundFocus(bgSyncEntries.get('peer'),computerSnapshots.get('peer'));",context);
  await new Promise(setImmediate);
  vm.runInContext("computerSnapshots.set('peer',{tasks:[{session_id:'a',status:'running',content_stamp:'new'}]});warmBackgroundFocus(bgSyncEntries.get('peer'),computerSnapshots.get('peer'));",context);
  assert.equal(requests[0].opts.signal.aborted,true);
  pending.resolve({ok:true,json:async()=>({messages:[{text:'obsolete'}],stamp:'old'})});
  await new Promise(setImmediate);
  assert.equal(requests.length,2);
  assert.equal(vm.runInContext("messageCache.peekFor('peer','a').stamp",context),'new');
});
