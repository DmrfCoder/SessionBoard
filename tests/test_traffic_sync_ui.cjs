'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const turn = () => new Promise(setImmediate);

function fixture({guest = false, computerList = [], transport, summaryStatus = 200, abortController = true} = {}) {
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
  const response = (path) => ({status: path === '/api/summary' ? summaryStatus : 200,
    ok: path !== '/api/summary' || summaryStatus === 200,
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

  return {scope, streams, requests, reports, badges, approvals, advance, visibility,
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
  assert.deepEqual(f.requests.slice(2), ['/api/sessions', '/messages', '/followup']);
  assert.equal(f.hasTimer(60000), true);
});

test('hidden share guests keep their event stream without requesting the private summary', async () => {
  const f = fixture({guest: true});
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
  assert.deepEqual(f.requests, ['/api/sessions']);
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
  assert.deepEqual(f.requests, []);

  stream.message('2');
  await f.advance(120);
  assert.deepEqual(f.requests, ['/api/sessions']);

  stream.onerror();
  await f.advance(4999);
  stream.onerror();
  await f.advance(1);
  assert.equal(f.scope.liveEvents, false);
  assert.equal(f.hasTimer(3000), true);
  await f.advance(3000);
  assert.deepEqual(f.requests, ['/api/sessions', '/api/sessions']);
});

test('idle sessions skip expired detail sync while questions, approvals and messages still react to changes', async () => {
  const f = fixture();
  await f.scope.refreshOnce();
  assert.deepEqual(f.requests, ['/api/sessions']);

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

test('background computers poll summaries every 60 seconds without opening event streams', async () => {
  const f = fixture({computerList: [{id: 'peer', state: 'connected'}], transport: true});
  f.scope.reconcileBackgroundSync();
  await turn();
  assert.deepEqual(f.requests, ['/api/summary']);
  assert.equal(f.streams.length, 0);
  assert.equal(f.hasTimer(60000), true);
  await f.advance(59999);
  assert.deepEqual(f.requests, ['/api/summary']);
  await f.advance(1);
  assert.deepEqual(f.requests, ['/api/summary', '/api/summary']);
  assert.deepEqual(f.reports.at(-1), ['peer', {total: 9, running: 2, unread: 1, pending: 2, attention: 2}]);

  f.visibility('hidden');
  assert.equal(f.hasTimer(60000), false);
  f.scope.reconcileBackgroundSync();
  await f.advance(60000);
  assert.equal(f.requests.length, 2);

  f.visibility('visible');
  await turn();
  assert.equal(f.streams.length, 0);
  assert.deepEqual(f.requests, ['/api/summary', '/api/summary', '/api/summary']);
});

test('background sync remains retryable without AbortController', async () => {
  const f = fixture({computerList: [{id: 'peer', state: 'connected'}], transport: true,
    abortController: false, summaryStatus: 502});
  f.scope.reconcileBackgroundSync();
  await turn();
  assert.deepEqual(f.requests, ['/api/summary']);
  await f.advance(60000);
  assert.deepEqual(f.requests, ['/api/summary', '/api/summary']);
});

test('background summary falls back to the list on 403 and 404 only, with no other requests', async () => {
  for (const summaryStatus of [403, 404, 502]) {
    const f = fixture({computerList: [{id: 'peer', state: 'connected'}], transport: true, summaryStatus});
    f.scope.reconcileBackgroundSync();
    await turn();
    assert.deepEqual(f.requests, summaryStatus === 502 ? ['/api/summary'] : ['/api/summary', '/api/sessions']);
    assert.equal(f.reports.length, summaryStatus === 502 ? 0 : 1);
  }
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
  assert.deepEqual(renderOrder, ['history', '/api/sessions']);
  assert.equal(f.scope.selected, 'history');
  assert.equal(dimmed.size, 0);
  await f.scope.refreshBusy;
  assert.equal(f.scope.tasks[0].content_stamp, 'current');
});
