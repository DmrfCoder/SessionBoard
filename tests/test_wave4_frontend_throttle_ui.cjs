'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const turn = () => new Promise(setImmediate);

function fixture() {
  let now = 100000;
  const timers = new Set();
  const listeners = new Map();
  const calls = [];
  const stream = {readyState: 1, close() {}, addEventListener: (type, fn) => listeners.set(type, fn)};
  const nodes = new Map();
  const running = {session_id: 's1', status: 'running', content_stamp: 'same'};
  let row = running;
  let listGate = null;
  let bus;
  let approvalCount = 0;
  let approvalDirty = false;
  const document = Object.assign(new EventTarget(), {visibilityState: 'visible'});
  const computers = {activeId: () => 'pc'};
  const scope = vm.createContext({
    Date: {now: () => now}, document, AbortController,
    Tatai: {net: {canStream: () => true, isRelay: true, events: () => stream}, computers,
      approvals: {
        markEventDirty() { approvalDirty = true; },
        syncSession(task, {hadEvent} = {}) {
          const next = Number(task.pending_approvals || 0);
          if (approvalDirty || hadEvent || next || next !== approvalCount) calls.push('approval');
          approvalCount = next;
          approvalDirty = false;
        },
      }},
    setTimeout(fn, delay) { const timer = {fn, at: now + delay}; timers.add(timer); return timer; },
    clearTimeout(timer) { timers.delete(timer); },
    tasks: [running], selected: 's1', draft: null, serverMessages: [], messageNodes: new Map(),
    shownStamp: 'same', syncFailed: false, lastMessagesAt: now, followup: null, questionGroups: [],
    liveEvents: false, eventSource: null, pollTimer: null, kickTimer: null, refreshBusy: null, refreshAgain: false,
    async fetchBoardJson(path) {
      assert.match(path, /^\/api\/sessions(?:\?|$)/);
      calls.push('list');
      if (listGate) await listGate;
      return {sessions: [row]};
    },
    refreshMessages() { calls.push('messages'); scope.shownStamp = row.content_stamp; scope.lastMessagesAt = now; },
    refreshQuestions() { calls.push('questions'); },
    refreshFollowup() { calls.push('followup'); },
    $(id) { if (!nodes.has(id)) nodes.set(id, {}); return nodes.get(id); },
    prefetchConversations() {}, renderList() {}, showTask() {}, showSync() {},
  });
  vm.runInContext(legacy('live-updates.js', 'refresh.js'), scope);
  async function advance(ms) {
    const end = now + ms;
    while (true) {
      const next = [...timers].sort((a, b) => a.at - b.at)[0];
      if (!next || next.at > end) break;
      now = next.at;
      timers.delete(next);
      next.fn();
      await turn();
    }
    now = end;
  }
  return {scope, calls, advance, stream,
    setRow: (fields) => { row = {...row, ...fields}; },
    gateList: (promise) => { listGate = promise; },
    connectShared() {
      computers.subscribeEvents = fn => { bus = fn; return () => {}; };
      computers.isEventsLive = () => true;
      scope.connectEvents();
      bus({id: 'pc', source: 'sse', token: '123.456.1', initial: true});
    },
    shared: (seq, changedSids, source = 'sse') => bus({id: 'pc', source, token: '123.456.' + seq, changedSids}),
    direct(seq, hint) {
      if (hint !== undefined) listeners.get('delta')({data: JSON.stringify(hint)});
      stream.onmessage({data: '123.456.' + seq});
    },
  };
}

test('other-session events coalesce without empty selected detail reads, and real list changes still fetch', async () => {
  const f = fixture();
  f.connectShared();
  await f.scope.refresh();
  f.calls.length = 0;
  f.shared(2, ['s2']);
  await f.advance(100);
  f.shared(3, ['s3']);
  await f.advance(1099);
  assert.deepEqual(f.calls, []);
  await f.advance(1);
  assert.deepEqual(f.calls, ['list']);
  f.calls.length = 0;
  f.setRow({pending_approvals: 1, pending_questions: [{id: 'q'}], content_stamp: 'changed'});
  f.shared(4, ['s3']);
  await f.advance(1200);
  assert.deepEqual(f.calls, ['list', 'questions', 'messages', 'approval']);
});

test('direct events use the final token component and promote matching, absent, stale and reconnect hints', async () => {
  const f = fixture();
  f.scope.connectEvents();
  f.direct(1);
  await f.scope.refresh();
  f.calls.length = 0;
  f.direct(2, {seq: 2, sids: ['other']});
  await f.advance(100);
  f.direct(3, {seq: 3, sids: ['s1']});
  f.direct(4, {seq: 4, sids: ['other']});
  await f.advance(349);
  assert.deepEqual(f.calls, []);
  await f.advance(1);
  assert.deepEqual(f.calls, ['list', 'questions', 'followup', 'approval']);
  for (const [seq, hint] of [[5, undefined], [6, {seq: 5, sids: ['other']}]]) {
    f.calls.length = 0;
    f.direct(seq, hint);
    await f.advance(350);
    assert.deepEqual(f.calls, ['list', 'questions', 'followup', 'approval']);
  }
  f.calls.length = 0;
  f.stream.onerror();
  f.direct(6);
  await f.advance(350);
  assert.deepEqual(f.calls, ['list', 'questions', 'followup', 'approval']);
});

test('a background request arriving during a list read cannot create an immediate second pass', async () => {
  const f = fixture();
  let release;
  f.gateList(new Promise(resolve => { release = resolve; }));
  const first = f.scope.refresh();
  f.scope.refresh({backgroundOnly: true});
  f.gateList(null);
  release();
  await first;
  assert.equal(f.calls.filter(call => call === 'list').length, 1);
  await f.advance(1199);
  assert.equal(f.calls.filter(call => call === 'list').length, 1);
  await f.advance(1);
  assert.equal(f.calls.filter(call => call === 'list').length, 2);
});

test('remote running prefetch cools down by session and scope, with immediate completion and unread priority', async () => {
  const cache = new Map();
  const requests = [];
  let now = 100000, computer = 'pc:a:';
  const task = {session_id: 's2', status: 'running', content_stamp: 'v1'};
  const scope = vm.createContext({
    Date: {now: () => now}, document: {visibilityState: 'visible'}, AbortController, setTimeout, clearTimeout,
    Tatai: {net: {isRelay: true}}, selected: 's1', tasks: [task], prefetching: false,
    activeComputerScope: () => computer, currentComputerEpoch: () => computer,
    messageCache: {
      peek: id => cache.get(id), openedAt: () => 1,
      save: (id, messages, revision, stamp) => cache.set(id, {messages, revision, stamp}),
    },
    fetchBoardJson: async path => {
      requests.push(path);
      return {messages: [], start: 1, revision: 2, stamp: task.content_stamp};
    },
  });
  vm.runInContext(legacy('message-cache.js', 'sync.js'), scope);
  cache.set('s2', {messages: [{role: 'user', text: 'prompt'}], revision: 1, stamp: 'old'});
  await scope.prefetchConversations();
  for (let i = 1; i <= 30; i++) {
    now += 1000;
    task.content_stamp = 'running-' + i;
    await scope.prefetchConversations();
  }
  assert.equal(requests.length, 4);
  task.status = 'completed';
  task.content_stamp = 'completed';
  await scope.prefetchConversations(['s2']);
  assert.equal(requests.length, 4, 'read completion does not trigger background prefetch');
  task.unread = true;
  await scope.prefetchConversations();
  assert.equal(requests.length, 5, 'unread completion immediately bypasses running cooldown');
  task.status = 'running';
  task.unread = true;
  task.content_stamp = 'unread';
  await scope.prefetchConversations();
  assert.equal(requests.length, 6);
  task.unread = false;
  task.content_stamp = 'different-device';
  computer = 'pc:b:';
  await scope.prefetchConversations();
  assert.equal(requests.length, 7);
});

test('archive binding refresh uses 30s and 60s windows and keeps force and selection immediate', async () => {
  let now = 100000, bound = false, fetches = 0;
  const first = '11111111-2222-4333-8444-555555555555';
  const next = '11111111-2222-4333-8444-555555555556';
  const scope = vm.createContext({
    Date: {now: () => now}, AbortController, URL, selected: first,
    tasks: [{session_id: first}, {session_id: next}],
    $: () => null, showTask() {},
    fetchBoardJson: async () => {
      fetches++;
      return {ok: true, bound, binding: {title: 'Archive', url: 'https://example.org/'}};
    },
  });
  vm.runInContext(legacy('task-view.js'), scope);
  scope.showTask = () => {};
  await scope.refreshArchiveBinding();
  now += 29999;
  await scope.refreshArchiveBinding();
  assert.equal(fetches, 1);
  now++;
  bound = true;
  await scope.refreshArchiveBinding();
  now += 59999;
  await scope.refreshArchiveBinding();
  assert.equal(fetches, 2);
  await scope.refreshArchiveBinding({force: true});
  scope.selected = next;
  await scope.refreshArchiveBinding();
  assert.equal(fetches, 4);
});

test('computer pool forwards only the matching next delta and drops hints across reconnect', async (t) => {
  const {createComputerPool} = await import('../web/src/remote/computer-pool.js');
  const listeners = new Map();
  const source = {readyState: 1, close() {}, addEventListener: (type, fn) => listeners.set(type, fn)};
  const pool = createComputerPool({
    doc: {visibilityState: 'visible'}, win: {setInterval: () => 1, clearInterval() {}},
    endpoint: 'wss://test.invalid/v1/client', net: {use() {}},
    primaryConnection: {status: {state: 'connected'}, start() {}, stop() {}, subscribe() {}},
    primaryTransport: {events: () => source, dispose() {}},
  });
  t.after(() => pool.dispose());
  const record = {agentId: 'pc', slug: 'pc'};
  const events = [];
  pool.subscribeEvents(evt => { if (evt.source === 'sse' || evt.source === 'resume') events.push(evt); });
  pool.init(record, [record]);
  await pool.switchTo('pc');
  const delta = (seq, sids) => listeners.get('delta')({data: JSON.stringify({seq, sids})});
  const message = seq => source.onmessage({data: '123.456.' + seq});
  message(1);
  delta(2, ['s2']);
  message(2);
  delta(2, ['s2']);
  message(3);
  delta(4, ['s2']);
  source.onerror();
  message(4);
  message(5);
  assert.deepEqual(events.map(event => event.changedSids), [null, ['s2'], null, null, null]);
});

test('slow list refresh retains the 10s followup and 15s question safety checks', async () => {
  const f = fixture();
  f.connectShared();
  await f.scope.refresh();
  f.calls.length = 0;
  await f.advance(10000);
  // Keep the transcript fresh so these assertions exercise the dedicated endpoints.
  f.scope.lastMessagesAt = 110000;
  f.shared(2, ['s2']);
  await f.advance(350);
  assert.deepEqual(f.calls, ['list', 'followup']);
  await f.advance(4650);
  f.shared(3, ['s2']);
  await f.advance(350);
  assert.deepEqual(f.calls, ['list', 'followup', 'list', 'questions']);
});
