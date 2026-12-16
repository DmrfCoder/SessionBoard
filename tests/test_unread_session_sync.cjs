'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const turn = () => new Promise(setImmediate);
const old = [{role: 'assistant', reply_source: 'role_live', text: '编排过程'}];
const final = [{role: 'assistant', reply_source: 'role_reply', text: '最终回复', phase: 'final_answer'}];
const reply = (stamp = 'done') => ({messages: final, revision: 2, stamp});

function deferred() {
  let resolve, reject;
  const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
  return {promise, resolve, reject};
}

function fixture({relay = false} = {}) {
  const requests = [], rendered = [], read = [], timers = new Map();
  const classes = new Set();
  const pill = {hidden: true, textContent: '', style: {}, classList: {toggle() {}}};
  let pillOutsideComposer = false;
  const composer = {contains: el => el === pill && !pillOutsideComposer, before: () => { pillOutsideComposer = true; }};
  const elements = new Map([['composer-area', composer], ['sync-state', pill]]);
  let sequence = 0;
  const cache = new Map([['a', {messages: old, revision: 2, stamp: 'running'}]]);
  const scope = vm.createContext({
    AbortController, Tatai: {net: {isRelay: relay}}, document: {visibilityState: 'visible'},
    setTimeout(fn, delay) { timers.set(++sequence, {fn, delay}); return sequence; },
    clearTimeout(id) { timers.delete(id); },
    requestAnimationFrame() {}, cancelAnimationFrame() {},
    selected: null, draft: null, selectionGeneration: 0, tasks: ['a', 'b', 'c', 'd'].map(session_id => (
      {session_id, status: 'completed', unread: true, content_stamp: 'done'}
    )),
    messagesAbort: null, messagesBusy: null, messagesAgain: false, fullReload: false,
    shownRevision: -1, shownStamp: null, serverMessages: [], syncFailed: false, staleSince: 0,
    messagesLoading: false, sessionInitialSyncPending: false, listScrollFrame: 0, messageNodes: new Map(),
    messages: {classList: {toggle() {}}, replaceChildren() {}},
    $(id) {
      if (!elements.has(id)) elements.set(id, {
        setAttribute() {},
        classList: {
          contains: cls => classes.has(cls),
          toggle(cls, enabled) { if (enabled) classes.add(cls); else classes.delete(cls); },
        },
      });
      return elements.get(id);
    },
    conversationScroller: {reset() {}, keepBottomIfNear() {}},
    isMobileLayout: () => relay, isListVisible: () => false,
    location: {pathname: '/'}, history: {state: {}, replaceState() {}, pushState() {}}, boardPath: path => path,
    promptDrafts: {save() {}, load: () => ''},
    clearPendingPhotos() {}, schedulePromptResize() {}, renderQuestions() {}, renderList() {}, refreshFollowup() {},
    refreshConfirmation() {}, showTask() {}, optimisticItems: () => [], empty: () => '',
    messageCache: {
      peek: id => cache.get(id), openedAt: id => cache.has(id),
      load: async id => cache.get(id), save: (id, messages, revision, stamp) => cache.set(id, {messages, revision, stamp}),
    },
    showCachedConversation(id) {
      const entry = cache.get(id);
      if (!entry) return;
      scope.serverMessages = entry.messages;
      scope.shownRevision = entry.revision;
      scope.shownStamp = entry.stamp;
      scope.renderConversation();
    },
    renderConversation() { rendered.push(scope.serverMessages.at(-1)?.text); },
    markRead(id) {
      read.push(id);
      scope.tasks.find(task => task.session_id === id).unread = false;
    },
    fetchBoardJson(path, {signal, priority} = {}) {
      const response = deferred();
      requests.push({path, signal, priority, ...response});
      return response.promise;
    },
  });
  vm.runInContext(legacy('message-cache.js', 'navigation.js', 'sync.js'), scope);
  scope.refreshQuestions = () => {};
  return {
    scope, pill, requests, rendered, read, cache,
    get pillOutsideComposer() { return pillOutsideComposer; },
    expire(delay) {
      const timer = [...timers].find(([, item]) => item.delay === delay);
      assert.ok(timer, `expected a ${delay}ms grace period`);
      timers.delete(timer[0]);
      timer[1].fn();
    },
  };
}

for (const [relay, grace] of [[false, 1200], [true, 2500]]) {
  test(`unread click shows loading and replaces a stalled prefetch after ${grace}ms`, async () => {
    const f = fixture({relay});
    const prefetch = f.scope.prefetchSessionIntent('a');
    assert.ok(f.requests[0].signal instanceof AbortSignal);
    f.scope.select('a', true);
    assert.equal(f.scope.serverMessages, old);
    assert.equal(f.pill.textContent, '正在加载最新消息…');
    assert.equal(f.pillOutsideComposer, true, 'the loading pill is outside the collapsible composer');
    assert.equal(f.requests.length, 1);
    assert.deepEqual(f.read, []);
    f.expire(grace);
    await turn();
    assert.equal(f.requests[0].signal.aborted, true);
    assert.equal(await prefetch, null);
    assert.equal(f.requests[1].priority, 'high');
    f.requests[1].resolve(reply());
    await f.scope.messagesBusy;
    assert.equal(f.scope.serverMessages, final);
    assert.deepEqual(f.rendered, ['编排过程', '最终回复']);
    assert.deepEqual(f.read, ['a']);
    assert.equal(f.pill.hidden, true);
  });
}

for (const reason of ['null', 'abort']) {
  test(`a ${reason} prefetch falls back without waiting for the grace period`, async () => {
    const f = fixture();
    f.scope.prefetchSessionIntent('a');
    f.scope.select('a', true);
    if (reason === 'null') f.requests[0].resolve(null);
    else vm.runInContext("cancelMessagePrefetch(findInflightPrefetch('a','done'))", f.scope);
    await turn();
    assert.equal(f.requests[1].priority, 'high');
    assert.equal(f.pill.hidden, false);
    f.requests[1].resolve(reply());
    await f.scope.messagesBusy;
    assert.deepEqual(f.read, ['a']);
  });
}

test('a different read intent and a session switch cancel unused prefetches', async () => {
  const f = fixture();
  f.scope.prefetchSessionIntent('b');
  await turn();
  f.scope.prefetchSessionIntent('c');
  await turn();
  assert.equal(f.requests[0].signal.aborted, true);
  f.scope.prefetchSession(f.scope.tasks[3], {scheduled: true});
  await turn();
  f.scope.select('a', true);
  assert.equal(f.requests[1].signal.aborted, true);
  assert.equal(f.requests[2].signal.aborted, true);
  assert.equal(f.requests[3].priority, 'high');
  f.requests[3].resolve(reply());
  await f.scope.messagesBusy;
});

test('the foreground skips a background incremental-only read', async () => {
  const f = fixture({relay: true});
  f.scope.prefetchSession(f.scope.tasks[0], {scheduled: true, incrementalOnly: true});
  f.scope.select('a', true);
  assert.equal(f.requests[0].signal.aborted, true);
  assert.equal(f.requests[1].priority, 'high');
  f.requests[1].resolve(reply());
  await f.scope.messagesBusy;
});

test('a promoted prefetch retries a drifting prefix and applies its reply before the next list stamp', async () => {
  const f = fixture();
  f.scope.prefetchSession(f.scope.tasks[0], {scheduled: true, canRequest: () => !f.scope.messagesBusy});
  f.scope.select('a', true);
  f.scope.tasks[0].content_stamp = 'later';
  f.requests[0].resolve({start: 1, prefix_sig: 'drifted', messages: [], revision: 2, stamp: 'done'});
  await turn();
  assert.equal(f.requests[1].priority, 'high');
  assert.equal(f.requests[1].path, '/api/sessions/a/messages');
  f.requests[1].resolve(reply());
  await turn();
  assert.equal(f.scope.serverMessages, final);
  assert.equal(f.requests[2].priority, 'high');
  assert.deepEqual(f.read, []);
  f.requests[2].resolve({unchanged: true, start: 1, messages: [], revision: 2, stamp: 'later'});
  await f.scope.messagesBusy;
  assert.equal(f.scope.shownStamp, 'later');
  assert.deepEqual(f.read, ['a']);
});

test('a replacement at the same revision, stamp and length repaints the conversation', async () => {
  const f = fixture();
  f.cache.get('a').stamp = 'done';
  f.scope.tasks[0].team = {status: 'running'};
  f.scope.select('a', true);
  f.requests[0].resolve(reply());
  await f.scope.messagesBusy;
  assert.equal(f.scope.serverMessages, final);
  assert.deepEqual(f.rendered, ['编排过程', '最终回复']);
  assert.equal(f.cache.get('a').messages, final);
});

test('queued Relay message reads overtake normal reads and preserve FIFO within priority', async () => {
  const {relayFetch} = await import('../web/src/net/relay.js');
  const occupied = deferred(), order = [];
  const client = {
    async request({path}) {
      order.push(path);
      return {status: 200, headers: [], body: (async function* () {
        if (path === '/occupied') await occupied.promise;
        yield new Uint8Array();
      })()};
    },
  };
  const connection = {whenConnected: async () => client, status: {maxStreams: 1}};
  const first = relayFetch(connection, '/occupied');
  const normal = relayFetch(connection, '/normal-first');
  const aborted = new AbortController();
  const canceled = assert.rejects(
    relayFetch(connection, '/canceled', {priority: 'high', signal: aborted.signal}), {name: 'AbortError'},
  );
  const high1 = relayFetch(connection, '/foreground-first', {priority: 'high'});
  const high2 = relayFetch(connection, '/foreground-second', {priority: 'high'});
  const normal2 = relayFetch(connection, '/normal-second');
  await turn();
  assert.deepEqual(order, ['/occupied']);
  aborted.abort();
  await canceled;
  occupied.resolve();
  const replies = await Promise.all([first, normal, high1, high2, normal2]);
  await Promise.all(replies.map(response => response.text()));
  assert.deepEqual(order, ['/occupied', '/foreground-first', '/foreground-second', '/normal-first', '/normal-second']);
});
