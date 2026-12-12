'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const turn = () => new Promise(setImmediate);

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

function fixture({relay = false, remoteComputer = false, desktop = false, count = 40} = {}) {
  const tasks = Array.from({length: count}, (_, i) => ({
    session_id: 's' + i, status: 'completed', content_stamp: 'new', updated_at: count - i,
  }));
  const requests = [];
  const opened = new Set();
  const cached = new Map();
  const nodes = new Map();
  let epoch = 0;
  let active = 0;
  let peak = 0;
  const f = {
    requests, opened, cached,
    get peak() { return peak; },
    gate: async () => {},
    messageResponse: url => ({messages: [], revision: 2, stamp: 'new', ...(url.includes('?since=') && {start: 1})}),
    switchComputer() { epoch++; },
    warm(id, entry = {}) {
      opened.add(id);
      cached.set(id, {messages: [{role: 'user', text: 'prompt'}], revision: 1, stamp: 'old', ...entry});
    },
  };
  const scope = f.scope = vm.createContext({
    Tatai: {net: {isRelay: relay}, computers: {isActiveRemote: () => remoteComputer}},
    document: {visibilityState: 'visible'}, setTimeout, clearTimeout,
    selected: null, draft: null, tasks, prefetching: false, messagesBusy: null, messagesAgain: false,
    serverMessages: [], shownRevision: -1, shownStamp: 'old', syncFailed: false, lastMessagesAt: 0,
    messageNodes: new Map(), questionGroups: [], messages: {},
    $(id) {
      if (!nodes.has(id)) nodes.set(id, {});
      return nodes.get(id);
    },
    matchMedia: () => ({matches: desktop}), pathSelection: () => null,
    renderList() {}, showTask() {},
    currentComputerEpoch: () => epoch,
    isCurrentComputerEpoch: expected => expected === epoch,
    fetchBoardJson: async url => {
      if (url === '/api/sessions') return {sessions: tasks};
      requests.push(url);
      peak = Math.max(peak, ++active);
      try {
        await f.gate(url);
        return f.messageResponse(url);
      } finally { active--; }
    },
    messageCache: {
      peek: id => cached.get(id),
      openedAt: id => opened.has(id) ? 1 : 0,
      load: async id => cached.get(id),
      save: (id, messages, revision, stamp) => cached.set(id, {messages, revision, stamp}),
    },
  });
  vm.runInContext(legacy('message-cache.js', 'sync.js', 'refresh.js'), scope);
  return f;
}

test('remote list cold start makes zero background message requests', async () => {
  const f = fixture({relay: true});
  f.scope.tasks[0].status = 'running';
  f.scope.tasks[1].unread = true;
  await f.scope.prefetchConversations(['s1']);
  assert.deepEqual(f.requests, []);
});

test('a remote computer refreshes at most two opened stale caches, one at a time', async () => {
  const f = fixture({remoteComputer: true});
  for (let i = 0; i < 5; i++) f.warm('s' + i);
  f.warm('s5', {stamp: 'new'});
  f.warm('s6', {revision: -1});
  f.warm('s7', {messages: []});
  f.opened.add('s8');
  f.cached.set('s9', f.cached.get('s0'));
  for (const task of f.scope.tasks.slice(5, 10)) task.updated_at += 100;
  await f.scope.prefetchConversations();
  assert.deepEqual(f.requests, [
    '/api/sessions/s0/messages?since=1&rev=1&stamp=old',
    '/api/sessions/s1/messages?since=1&rev=1&stamp=old',
  ]);
  assert.equal(f.peak, 1);
  assert.equal(f.cached.get('s0').stamp, 'new');
});

test('remote row intent can fetch a cold conversation', async () => {
  const f = fixture({relay: true});
  await f.scope.prefetchSessionIntent('s12');
  assert.deepEqual(f.requests, ['/api/sessions/s12/messages']);
});

test('remote background prefix drift does not retry with full history', async () => {
  const f = fixture({relay: true});
  f.warm('s0');
  f.messageResponse = () => ({start: 1, prefix_sig: 'changed', messages: [], revision: 2, stamp: 'new'});
  await f.scope.prefetchConversations();
  assert.deepEqual(f.requests, ['/api/sessions/s0/messages?since=1&rev=1&stamp=old']);
  assert.equal(f.cached.get('s0').stamp, 'old');
});

test('background prefetch waits for the selected message request', async () => {
  const f = fixture({relay: true});
  f.scope.selected = 's0';
  f.warm('s1');
  const foreground = deferred();
  f.scope.messagesBusy = foreground.promise;
  const scheduled = f.scope.prefetchConversations();
  await turn();
  assert.deepEqual(f.requests, []);
  f.scope.messagesBusy = null;
  foreground.resolve();
  await scheduled;
  assert.deepEqual(f.requests, ['/api/sessions/s1/messages?since=1&rev=1&stamp=old']);
});

test('local direct still prefetches cold history with three workers', async () => {
  const f = fixture({count: 6});
  const gate = deferred();
  f.gate = () => gate.promise;
  const scheduled = f.scope.prefetchConversations();
  await turn();
  assert.equal(f.requests.length, 3);
  gate.resolve();
  await scheduled;
  assert.equal(f.requests.length, 6);
  assert.ok(f.requests.every(url => !url.includes('?')));
  assert.equal(f.peak, 3);
});

for (const [reason, interrupt] of [
  ['hiding the page', f => { f.scope.document.visibilityState = 'hidden'; }],
  ['switching computer epoch', f => f.switchComputer()],
  ['starting a foreground conversation request', f => {
    f.scope.selected = 's2';
    f.scope.messagesBusy = deferred().promise;
  }],
]) {
  test(reason + ' prevents the next background request', async () => {
    const f = fixture({relay: true});
    f.warm('s0');
    f.warm('s1');
    const gate = deferred();
    f.gate = () => gate.promise;
    const scheduled = f.scope.prefetchConversations();
    await turn();
    assert.equal(f.requests.length, 1);
    interrupt(f);
    gate.resolve();
    await scheduled;
    assert.equal(f.requests.length, 1);
  });
}

for (const autoSelect of [false, true]) {
  test((autoSelect ? 'desktop auto-selection' : 'selected session refresh') + ' synchronizes before background prefetch', async () => {
    const f = fixture({relay: true, desktop: autoSelect});
    f.warm('s1');
    const gate = deferred();
    f.gate = url => url.endsWith('/s0/messages') ? gate.promise : undefined;
    f.scope.loadMessages = () => f.scope.fetchBoardJson('/api/sessions/s0/messages');
    f.scope.refreshQuestions = () => {};
    f.scope.showSync = () => {};
    f.scope.select = id => {
      f.scope.selected = id;
      void f.scope.refreshMessages();
    };
    if (!autoSelect) f.scope.selected = 's0';

    const refreshed = f.scope.refreshOnce();
    await turn();
    assert.deepEqual(f.requests, ['/api/sessions/s0/messages']);
    gate.resolve();
    await refreshed;
    await turn();
    assert.deepEqual(f.requests, [
      '/api/sessions/s0/messages',
      '/api/sessions/s1/messages?since=1&rev=1&stamp=old',
    ]);
  });
}
