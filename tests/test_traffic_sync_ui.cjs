'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const turn = () => new Promise(setImmediate);

function fixture({guest = false, computerList = [], transport, listStatus = 200, abortController = true, sharedEvents = false} = {}) {
  let now = 100000;
  const timers = new Set();
  const streams = [];
  const requests = [];
  const reports = [];
  const badges = [];
  const approvals = [];
  const nodes = new Map();
  const document = Object.assign(new EventTarget(), {visibilityState: 'visible'});
  const task = {session_id: 's1', status: 'completed', content_stamp: 'same'};
  let nextTask = task;
  const summary = {total_count: 9, active_running_count: 2, running_count: 3, unread_count: 1, pending_count: 2, attention_count: 2};
  const response = (path) => ({status: (path === '/api/sessions' || path.startsWith('/api/sessions?')) ? listStatus : 200,
    ok: !(path === '/api/sessions' || path.startsWith('/api/sessions?')) || listStatus === 200,
    json: async () => path === '/api/summary' ? summary : {sessions: [nextTask]}});
  const events = (path) => {
    assert.equal(path, '/api/events');
    const stream = {
      readyState: 1,
      message(data) { this.onmessage?.({data}); },
      close() { this.readyState = 2; },
    };
    streams.push(stream);
    return stream;
  };
  const eventListeners = new Set();
  const live = new Set();
  const computers = {
    activeId: () => 'active',
    list: () => computerList,
    transportFor: () => transport && {request: async (path) => {
      requests.push(path);
      return response(path);
    }, canStream: () => true, events},
    reportActiveMetrics(metrics) { reports.push(['active', {...metrics}]); },
    reportMetrics(id, metrics) { reports.push([id, {...metrics}]); },
  };
  if (sharedEvents) {
    computers.subscribeEvents = (fn) => { eventListeners.add(fn); return () => eventListeners.delete(fn); };
    computers.isEventsLive = (id) => live.has(id);
  }
  const emit = (id, fields) => {
    if (fields.source === 'status') fields.live ? live.add(id) : live.delete(id);
    for (const fn of eventListeners) fn({id, source: 'sse', connected: true, ...fields});
  };
  // The background reader checks that each response still belongs to its original transport.
  const peerTransport = computers.transportFor();
  computers.transportFor = () => peerTransport;
  const scope = vm.createContext({
    document, AbortController: abortController ? AbortController : undefined, Date: {now: () => now},
    Tatai: {net: {canStream: () => true, events}, computers,
      tabBadge: {setCount: (count) => badges.push(count)},
      approvals: {syncSession: (session) => approvals.push(session.session_id)}},
    setTimeout(fn, ms) { const handle = {fn, ms, due: now + ms}; timers.add(handle); return handle; },
    clearTimeout(handle) { timers.delete(handle); },
    fetchBoardJson: async (path) => {
      requests.push(path);
      if (path === '/api/share/session') return {session: nextTask};
      return response(path).json();
    },
    refreshMessages: () => requests.push('/messages'),
    refreshQuestions: () => requests.push('/questions'),
    refreshFollowup: () => requests.push('/followup'),
    tasks: [task], selected: 's1', draft: null, serverMessages: [], messageNodes: new Map(),
    shownStamp: 'same', syncFailed: false, lastMessagesAt: 0, followup: null, questionGroups: [],
    liveEvents: false, eventSource: null, pollTimer: null, kickTimer: null, refreshBusy: null, refreshAgain: false,
    isShareGuest: () => guest,
    taskNeedsLiveMessageSync: (current) => !!(current.awaiting || current.needs_approval),
    $: (id) => {
      if (!nodes.has(id)) nodes.set(id, {setAttribute() {}});
      return nodes.get(id);
    },
    prefetchConversations() {}, renderList() {}, showTask() {}, showSync() {},
  });
  vm.runInContext(legacy('computer-switch.js', 'live-updates.js', 'refresh.js'), scope);

  async function advance(ms) {
    const end = now + ms;
    for (;;) {
      const next = [...timers].sort((a, b) => a.due - b.due)[0];
      if (!next || next.due > end) break;
      now = next.due;
      timers.delete(next);
      next.fn();
      await turn();
    }
    now = end;
  }

  function visibility(state) {
    document.visibilityState = state;
    document.dispatchEvent(new Event('visibilitychange'));
  }

  return {scope, streams, requests, reports, badges, approvals, advance, visibility, emit, peerTransport,
    hasTimer: (ms) => [...timers].some((handle) => handle.ms === ms),
    setTask: (fields) => { nextTask = {...task, ...fields}; }};
}

test('hidden tab clears pending full refresh and only revalidates the badge after real SSE changes', async () => {
  const f = fixture();
  f.scope.connectEvents();
  const [stream] = f.streams;
  stream.message('1');
  stream.message('2');
  assert.equal(f.hasTimer(120), true);
  assert.equal(f.hasTimer(60000), true);
  f.visibility('hidden');
  assert.equal(f.hasTimer(120), false);
  assert.equal(f.hasTimer(60000), false);
  f.scope.schedulePoll();
  await f.advance(120);
  stream.message('2');
  await turn();
  assert.deepEqual(f.requests, []);

  stream.message('3');
  await turn();
  stream.message('4');
  await f.advance(4999);
  assert.deepEqual(f.requests, ['/api/summary']);
  await f.advance(1);
  assert.deepEqual(f.requests, ['/api/summary', '/api/summary']);
  assert.deepEqual(f.reports.at(-1), ['active', {total: 9, running: 2, unread: 1, pending: 2, attention: 2}]);
  assert.deepEqual(f.badges, [2, 2]);

  f.visibility('visible');
  await f.scope.resume();
  await turn();
  assert.deepEqual(f.requests.slice(2), ['/api/sessions?include_archived=0', '/messages', '/followup']);
  assert.equal(f.hasTimer(60000), true);
});

test('hidden share guests keep their event stream without requesting the private summary', async () => {
  const f = fixture({guest: true, sharedEvents: true});
  f.scope.connectEvents();
  const [stream] = f.streams;
  stream.message('1');
  f.visibility('hidden');
  stream.message('2');
  assert.equal(stream.readyState, 1);
  await f.advance(10000);
  assert.deepEqual(f.requests, []);
});

test('a list response received after hiding cannot start follow-on detail requests', async () => {
  const f = fixture();
  let resolveList;
  f.scope.fetchBoardJson = (path) => {
    f.requests.push(path);
    return new Promise((resolve) => { resolveList = resolve; });
  };
  const refresh = f.scope.refresh();
  f.visibility('hidden');
  resolveList({sessions: [{session_id: 's1', status: 'running', content_stamp: 'new'}]});
  await refresh;
  assert.deepEqual(f.requests, ['/api/sessions?include_archived=0']);
});

test('same-sequence SSE recovery inside the grace window never starts fallback polling', async () => {
  const f = fixture();
  f.scope.connectEvents();
  const [stream] = f.streams;
  stream.message('1');
  stream.onerror();
  assert.equal(f.hasTimer(5000), true);
  assert.equal(f.hasTimer(3000), false);
  await f.advance(3000);
  stream.onopen();
  stream.message('1');
  await f.advance(2500);
  assert.equal(f.scope.liveEvents, true);
  assert.equal(f.hasTimer(5000), false);
  assert.equal(f.hasTimer(60000), true);
  assert.deepEqual(f.requests, ['/api/sessions?include_archived=0']);

  stream.message('2');
  await f.advance(120);
  assert.deepEqual(f.requests, ['/api/sessions?include_archived=0', '/api/sessions']);

  stream.onerror();
  await f.advance(4999);
  stream.onerror();
  await f.advance(1);
  assert.equal(f.scope.liveEvents, false);
  assert.equal(f.hasTimer(3000), true);
  await f.advance(3000);
  assert.deepEqual(f.requests, ['/api/sessions?include_archived=0', '/api/sessions', '/api/sessions']);
});

test('idle sessions skip expired detail sync while questions, approvals and messages still react to changes', async () => {
  const f = fixture();
  await f.scope.refreshOnce();
  assert.deepEqual(f.requests, ['/api/sessions?include_archived=0']);

  f.setTask({status: 'running', awaiting: 'question'});
  await f.scope.refreshOnce();
  assert.deepEqual(f.requests.slice(1), ['/api/sessions', '/questions', '/messages']);
  assert.deepEqual(f.approvals, ['s1', 's1']);

  f.scope.lastMessagesAt = 100000;
  await f.scope.refreshOnce();
  assert.deepEqual(f.requests.slice(4), ['/api/sessions', '/questions', '/followup']);

  f.setTask({status: 'running', content_stamp: 'new'});
  await f.scope.refreshOnce();
  assert.deepEqual(f.requests.slice(7), ['/api/sessions', '/questions', '/messages']);
});

test('active updates use the manager stream, ignore the initial token, and recover after a disconnect', async () => {
  const f = fixture({sharedEvents: true});
  f.scope.connectEvents();
  f.scope.connectEvents();
  assert.equal(f.streams.length, 0);
  assert.equal(f.hasTimer(3000), true);
  f.emit('active', {source: 'status', live: true});
  f.emit('active', {token: 'boot.1', initial: true});
  f.emit('other', {token: 'boot.5', initial: false});
  assert.equal(f.hasTimer(60000), true);
  assert.equal(f.hasTimer(120), false);
  f.emit('active', {token: 'boot.2', initial: false});
  await f.advance(120);
  assert.equal(f.requests.filter(path => (path === '/api/sessions' || path.startsWith('/api/sessions?'))).length, 1);
  f.visibility('hidden');
  f.emit('active', {token: 'boot.3', initial: false});
  await turn();
  assert.equal(f.requests.at(-1), '/api/summary');
  f.visibility('visible');
  f.emit('active', {source: 'status', live: false});
  assert.equal(f.hasTimer(3000), true);
  assert.equal(f.hasTimer(60000), false);
  f.emit('active', {source: 'resume'});
  await f.advance(120);
  assert.equal(f.requests.filter(path => (path === '/api/sessions' || path.startsWith('/api/sessions?'))).length, 2);
});

test('background mirrors use a 60s list fallback, pause when hidden, and catch up on visibility', async () => {
  const f = fixture({computerList: [{id: 'peer', state: 'connected'}], transport: true, sharedEvents: true});
  f.scope.reconcileBackgroundSync();
  await turn();
  assert.deepEqual(f.requests, ['/api/sessions']);
  assert.equal(f.streams.length, 0);
  assert.equal(f.hasTimer(60000), true);
  await f.advance(59999);
  assert.equal(f.requests.length, 1);
  await f.advance(1);
  assert.deepEqual(f.requests, ['/api/sessions', '/api/sessions']);
  assert.deepEqual(f.reports.at(-1), ['peer', {total: 1, running: 0, unread: 0, pending: 0, attention: 0}]);

  f.emit('peer', {source: 'status', live: true});
  f.visibility('hidden');
  f.setTask({unread: true, content_stamp: 'hidden-change'});
  f.emit('peer', {token: 'boot.2', initial: false});
  await f.advance(60000);
  assert.equal(f.requests.length, 2);

  f.visibility('visible');
  await turn();
  assert.equal(f.streams.length, 0);
  assert.deepEqual(f.requests, Array(3).fill('/api/sessions'));
  assert.equal(f.reports.at(-1)[1].unread, 1);
  assert.equal(f.hasTimer(60000), false);
});

test('background mirrors retry failed reads without AbortController', async () => {
  const f = fixture({computerList: [{id: 'peer', state: 'connected'}], transport: true,
    abortController: false, listStatus: 502});
  f.scope.reconcileBackgroundSync();
  await turn();
  assert.deepEqual(f.requests, ['/api/sessions']);
  await f.advance(60000);
  assert.deepEqual(f.requests, ['/api/sessions', '/api/sessions']);
  assert.equal(f.reports.length, 0);
});

test('a new event during a background list fetch schedules one follow-up, even across a hide', async () => {
  const f = fixture({computerList: [{id: 'peer', state: 'connected'}], transport: true,
    sharedEvents: true, abortController: false});
  const replies = [];
  f.peerTransport.request = (path) => {
    assert.match(path, /^\/api\/sessions(?:\?|$)/);
    return new Promise(resolve => replies.push(resolve));
  };
  f.emit('peer', {source: 'status', live: true});
  f.scope.reconcileBackgroundSync();
  f.emit('peer', {token: 'boot.2'});
  f.emit('peer', {token: 'boot.3'});
  await f.advance(350);
  assert.equal(replies.length, 1);
  f.visibility('hidden');
  f.emit('peer', {token: 'boot.4'});
  f.visibility('visible');
  replies[0]({ok: true, json: async () => ({sessions: [{session_id: 'old'}]})});
  await turn();
  assert.equal(f.reports.length, 0);
  await f.advance(350);
  assert.equal(replies.length, 2);
  replies[1]({ok: true, json: async () => ({sessions: [{session_id: 'latest', unread: true}]})});
  await turn();
  assert.equal(f.reports.at(-1)[1].unread, 1);
  assert.equal(vm.runInContext("computerSnapshots.get('peer').mirrorToken", f.scope), 'boot.4');
  assert.equal(f.hasTimer(60000), false);
});

test('list refresh and active computer metrics agree on background execution', async () => {
  const f = fixture();
  const renderList = f.scope.renderList;
  vm.runInContext(legacy('task-list.js'), f.scope);
  f.scope.renderList = renderList;
  f.scope.taskRowError = (task) => task.last_error;
  const watch = {status: 'completed', async_watches: [{status: 'active'}]};
  for (const [fields, running] of [
    [watch, 1],
    [{...watch, needs_approval: true}, 0],
    [{...watch, board_archived: true}, 0],
    [{status: 'completed', worktree_conflict_running: true}, 1],
  ]) {
    f.setTask(fields);
    await f.scope.refreshOnce();
    assert.equal(f.scope.$('running').textContent, running);
    assert.equal(f.reports.at(-1)[1].running, running);
  }
});

test('computer switch renders the historical list before immediately requesting the current list', async () => {
  const f = fixture();
  const renderOrder = [];
  const dimmed = new Set();
  const getNode = f.scope.$;
  Object.assign(f.scope, {
    $: (id) => id === 'shell' ? {classList: {add: (name) => dimmed.add(name), remove: (name) => dimmed.delete(name)}} : getNode(id),
    normalizeStatusFilter: vm.runInNewContext(legacy('task-list.js') + '\nnormalizeStatusFilter'),
    boardSnapshotCache: {load: () => ({tasks: [{session_id: 'history'}], selected: 'history'})},
    computerCacheScope: (id) => 'pc:' + id + ':',
    selectionGeneration: 0, messagesAbort: null, messagesBusy: null,
    messagesAgain: false, staleSince: 0, lastSelectedRunning: null,
    confirmationBySession: new Map(), optimisticBySession: new Map(),
    list: {scrollTop: 0},
    matchMedia: () => ({matches: true}),
    select: (id) => { f.scope.selected = id; },
    renderList: () => renderOrder.push(f.scope.tasks[0].session_id),
    fetchBoardJson: (path) => {
      renderOrder.push(path);
      return Promise.resolve({sessions: [{session_id: 'history', content_stamp: 'current'}]});
    },
    loadModels() {}, loadUsageLimits() {}, loadClaudeUsage() {}, loadAntigravityUsage() {},
  });
  f.scope.handleComputerSwitched({id: 'active'});
  assert.deepEqual(renderOrder, ['history', '/api/sessions?include_archived=0']);
  assert.equal(f.scope.selected, 'history');
  assert.equal(dimmed.size, 0);
  await f.scope.refreshBusy;
  assert.equal(f.scope.tasks[0].content_stamp, 'current');
});

test('a silent active computer stream is force-rebuilt and its stale link is probed on a short wake', async () => {
  const f = fixture({sharedEvents: true});
  const computers = f.scope.Tatai.computers;
  const reconnects = [];
  const probes = [];
  let stale = false;
  computers.activeEventsStale = () => stale;
  computers.ensureActiveEvents = (options) => reconnects.push(options?.reconnect === true);
  f.scope.Tatai.relay = {connection: {status: {state: 'connected'}}, resume: async (options) => {
    probes.push({...options});
    return true;
  }};
  f.scope.connectEvents();
  f.emit('active', {source: 'status', live: true});
  f.emit('active', {token: 'boot.1', initial: true});
  stale = true;
  await f.scope.resume({hiddenMs: 1000});
  assert.equal(probes[0].staleLink, true);
  assert.deepEqual(reconnects, [false, true]);
  assert.ok(f.requests.includes('/messages'));
});

test('an event arriving while wake recovery is queued schedules another refresh after convergence', async () => {
  const f = fixture({sharedEvents: true});
  let finish;
  f.scope.Tatai.relay = {connection: {}, resume: () => new Promise(resolve => { finish = resolve; })};
  f.scope.connectEvents();
  const wake = f.scope.resume({hiddenMs: 5000});
  await turn();
  f.scope.kick();
  assert.equal(f.hasTimer(120), false);
  finish(true);
  await wake;
  await turn();
  assert.equal(f.hasTimer(120), true);
  const before = f.requests.filter(path => path.startsWith('/api/sessions')).length;
  await f.advance(120);
  assert.equal(f.requests.filter(path => path.startsWith('/api/sessions')).length, before + 1);
});

test('a bounded wake timeout still refreshes an established non-recovering relay', async () => {
  const f = fixture({sharedEvents: true});
  f.scope.Tatai.relay = {
    connection: {status: {state: 'connected', recovering: false}},
    resume: () => new Promise(() => {}),
  };
  const wake = f.scope.resume({hiddenMs: 5000});
  await turn();
  await f.advance(3500);
  await wake;
  assert.ok(f.requests.includes('/messages'));
  assert.ok(f.requests.some(path => path.startsWith('/api/sessions')));
});
