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
  const requests = [], rendered = [], read = [], timers = new Map(), auxiliary = [], approvalSelections = [];
  const classes = new Set();
  const pill = {hidden: true, textContent: '', style: {}, classList: {toggle() {}}};
  let pillOutsideComposer = false;
  const composer = {contains: el => el === pill && !pillOutsideComposer, before: () => { pillOutsideComposer = true; }};
  const elements = new Map([['composer-area', composer], ['sync-state', pill]]);
  let sequence = 0, now = 0;
  const cache = new Map([['a', {messages: old, revision: 2, stamp: 'running'}]]);
  const scope = vm.createContext({
    AbortController, TextEncoder, Tatai: {net: {isRelay: relay},
      approvals: {selectSession(id) {
        approvalSelections.push(id);
        if (id) auxiliary.push(['approvals', id]);
      }}}, document: {visibilityState: 'visible'},
    setTimeout(fn, delay) { timers.set(++sequence, {fn, delay, due: now + delay}); return sequence; },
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
    clearPendingPhotos() {}, schedulePromptResize() {}, renderQuestions() {}, renderList() {},
    refreshFollowup() { auxiliary.push(['followup', scope.selected]); },
    refreshConfirmation() { auxiliary.push(['confirmation', scope.selected]); },
    refreshArchiveBinding() { auxiliary.push(['archive', scope.selected]); },
    refreshSessionTeamDetail(id) { auxiliary.push(['team', id]); },
    showTask() {}, selectedProvider: () => null, optimisticItems: () => [], empty: () => '',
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
    fetchBoardJson(path, {signal, priority,expectedStamp,brokerWatch} = {}) {
      const response = deferred();
      requests.push({path, signal, priority,expectedStamp,brokerWatch, ...response});
      return response.promise;
    },
  });
  vm.runInContext(legacy('message-cache.js', 'navigation.js', 'sync.js', 'refresh.js'), scope);
  scope.refreshQuestions = () => auxiliary.push(['questions', scope.selected]);
  return {
    scope, pill, requests, rendered, read, cache, auxiliary, approvalSelections,
    get pillOutsideComposer() { return pillOutsideComposer; },
    hasTimer: delay => [...timers.values()].some(item => item.delay === delay),
    async advance(ms) {
      const end = now + ms;
      for (;;) {
        const next = [...timers].sort(([, a], [, b]) => a.due - b.due)[0];
        if (!next || next[1].due > end) break;
        now = next[1].due;
        timers.delete(next[0]);
        next[1].fn();
        await turn();
      }
      now = end;
    },
  };
}

for (const [relay, grace] of [[false, 1200], [true, 2500]]) {
  test(`unread click shows loading and keeps using the intent prefetch past ${grace}ms`, async () => {
    const f = fixture({relay});
    const prefetch = f.scope.prefetchSessionIntent('a');
    assert.ok(f.requests[0].signal instanceof AbortSignal);
    assert.equal(f.requests[0].priority, 'high');
    f.scope.select('a', true);
    assert.equal(f.scope.serverMessages, old);
    assert.equal(f.pill.textContent, '正在加载最新消息…');
    assert.equal(f.pillOutsideComposer, true, 'the loading pill is outside the collapsible composer');
    assert.equal(f.requests.length, 1);
    assert.deepEqual(f.read, []);
    await f.advance(grace + 1);
    assert.equal(f.requests.length, 1);
    assert.equal(f.requests[0].signal.aborted, false);
    f.requests[0].resolve(reply());
    assert.equal((await prefetch).stamp, 'done');
    await f.scope.messagesBusy;
    assert.equal(f.scope.serverMessages, final);
    assert.deepEqual(f.rendered, ['编排过程', '最终回复']);
    assert.deepEqual(f.read, []);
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
    assert.deepEqual(f.read, []);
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

test('the foreground adopts an already running remote incremental-only read', async () => {
  const f = fixture({relay: true});
  f.scope.prefetchSession(f.scope.tasks[0], {scheduled: true, incrementalOnly: true});
  f.scope.select('a', true);
  await f.advance(2501);
  assert.equal(f.requests[0].signal.aborted, false);
  assert.equal(f.requests.length, 1);
  assert.match(f.requests[0].path, /pv=3$/);
  f.requests[0].resolve(reply());
  await f.scope.messagesBusy;
  assert.equal(f.scope.serverMessages, final);
});

test('a same-session intent with an obsolete stamp is canceled at selection', async () => {
  const f = fixture();
  const prefetch = f.scope.prefetchSessionIntent('a');
  f.scope.tasks[0].content_stamp = 'later';
  f.scope.select('a');
  assert.equal(f.requests[0].signal.aborted, true);
  assert.equal(await prefetch, null);
  assert.equal(f.requests[1].priority, 'high');
  f.requests[1].resolve(reply('later'));
  await f.scope.messagesBusy;
  assert.equal(f.scope.shownStamp, 'later');
});

test('foreground v2 prefix drift drops the stale history and retries once with a full read', async () => {
  const f = fixture();
  f.scope.select('a');
  const edited = [{...old[0], text: '此前内容'}];
  f.requests[0].resolve({start: 1, messages: final, revision: 3, stamp: 'done',
    prefix_sig: f.scope.prefixSig(old), prefix_sig_v2: f.scope.prefixSigV2(edited)});
  await turn();
  assert.deepEqual(f.requests.map(r => r.path), [
    '/api/sessions/a/messages?since=1&ws=0&max_delta=80&tail_fallback=40&rev=2&stamp=running&pv=3', '/api/sessions/a/messages?tail=40&pv=3',
  ]);
  f.requests[1].resolve({messages: [...edited, ...final], revision: 3, stamp: 'done'});
  await f.scope.messagesBusy;
  assert.deepEqual(f.scope.serverMessages, [...edited, ...final]);
});

test('a cold completed detail lets messages go first and skips the redundant follow-up call', async () => {
  const f = fixture();
  f.scope.tasks[1].team = {enabled: true, slim: false};
  f.scope.select('b');
  assert.deepEqual(f.requests.map(r => r.path), ['/api/sessions/b/messages?tail=40&pv=3']);
  assert.deepEqual(f.auxiliary, []);
  assert.equal(f.hasTimer(400), true);
  f.requests[0].resolve(reply());
  await f.scope.messagesBusy;
  await turn();
  assert.deepEqual(f.auxiliary, [['team', 'b'], ['questions', 'b'], ['archive', 'b'], ['confirmation', 'b'], ['approvals', 'b']]);
  assert.equal(f.hasTimer(400), false);
});

test('questions, approvals and slim team details start immediately while archive binding waits', async () => {
  const f = fixture();
  Object.assign(f.scope.tasks[1], {team: {enabled: true, slim: true}, pending_questions: [{}],
    pending_approvals: 1, awaiting: true});
  f.scope.select('b');
  assert.deepEqual(f.requests.map(r => r.path), ['/api/sessions/b/messages?tail=40&pv=3']);
  assert.deepEqual(f.auxiliary, [['team', 'b'], ['questions', 'b'], ['followup', 'b'], ['confirmation', 'b'], ['approvals', 'b']]);
  await f.advance(399);
  assert.equal(f.auxiliary.some(([panel]) => panel === 'archive'), false);
  await f.advance(1);
  assert.deepEqual(f.auxiliary.at(-1), ['archive', 'b']);
  f.requests[0].resolve(reply());
  await f.scope.messagesBusy;
});

test('a superseded selection cannot start its deferred panels or leave its approval stream selected', async () => {
  const f = fixture();
  f.scope.select('b');
  f.scope.select('c');
  assert.deepEqual(f.approvalSelections, [null]);
  await f.advance(400);
  assert.deepEqual(f.auxiliary, [['questions', 'c'], ['archive', 'c'], ['confirmation', 'c'], ['approvals', 'c']]);
  assert.equal(f.requests[0].signal.aborted, true);
  f.requests[0].resolve(reply());
  await turn();
  f.requests[1].resolve(reply());
  await f.scope.messagesBusy;
});

test('an unrelated list event does not requeue an in-flight detail, but a newer selected stamp does', async () => {
  const f = fixture();
  f.scope.prefetchConversations = () => {};
  f.scope.kickUnreadPrefetchHolds = () => {};
  const fetch = f.scope.fetchBoardJson;
  let list;
  f.scope.fetchBoardJson = (path, opts) => (path === '/api/sessions' || path.startsWith('/api/sessions?')) ? Promise.resolve({sessions: list}) : fetch(path, opts);
  f.scope.select('a');
  // An unrelated event carries the displayed stamp; the detail read is already current.
  f.scope.shownStamp = 'done';
  list = f.scope.tasks.map(task => task.session_id === 'b' ? {...task, status: 'running', content_stamp: 'background'} : task);
  await f.scope.refreshOnce();
  assert.equal(f.scope.messagesAgain, false);
  assert.equal(f.requests.length, 1);

  list = list.map(task => task.session_id === 'a' ? {...task, content_stamp: 'later'} : task);
  const refresh = f.scope.refreshOnce();
  await turn();
  assert.equal(f.scope.messagesAgain, true);
  assert.equal(f.requests.length, 1);
  f.requests[0].resolve(reply());
  await turn();
  assert.equal(f.requests.length, 2);
  f.requests[1].resolve(reply('later'));
  await refresh;
  assert.equal(f.scope.shownStamp, 'later');
});

test('a promoted prefetch retries a drifting prefix and applies its reply before the next list stamp', async () => {
  const f = fixture();
  f.scope.prefetchSession(f.scope.tasks[0], {intent: true, scheduled: true, canRequest: () => !f.scope.messagesBusy});
  f.scope.select('a', true);
  f.scope.tasks[0].content_stamp = 'later';
  f.requests[0].resolve({start: 1, prefix_sig: 'drifted', messages: [], revision: 2, stamp: 'done'});
  await turn();
  assert.equal(f.requests[1].priority, 'high');
  assert.equal(f.requests[1].path, '/api/sessions/a/messages?tail=40&pv=3');
  f.requests[1].resolve(reply());
  await turn();
  assert.equal(f.scope.serverMessages, final);
  assert.equal(f.requests.length,2);
  assert.equal(f.hasTimer(500),true);
  await f.advance(500);
  assert.equal(f.requests[2].priority, 'high');
  assert.deepEqual(f.read, []);
  f.requests[2].resolve({unchanged: true, start: 1, messages: [], revision: 2, stamp: 'later'});
  await f.scope.messagesBusy;
  assert.equal(f.scope.shownStamp, 'later');
  assert.deepEqual(f.read, []);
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

test('old stamp is never recorded as a successful read and catches up at most twice at 500ms',async()=>{
  const f=fixture({relay:true});
  f.scope.select('a',true);
  assert.equal(f.requests[0].expectedStamp,'done');
  f.requests[0].resolve(reply('running'));await f.scope.messagesBusy;
  assert.equal(vm.runInContext('recentRemoteMessageRead',f.scope),null);
  assert.equal(f.hasTimer(500),true);
  for(let i=0;i<2;i++){
    await f.advance(500);assert.equal(f.requests.length,i+2);
    assert.equal(f.requests[i+1].expectedStamp,'done');
    f.requests[i+1].resolve(reply('running'));await f.scope.messagesBusy;
  }
  await f.advance(1000);assert.equal(f.requests.length,3);
  assert.equal(f.hasTimer(500),false);
  const read=f.scope.refreshMessages();f.requests[3].resolve(reply());await read;
  assert.equal(vm.runInContext('recentRemoteMessageRead.stamp',f.scope),'done');
});

test('unread hold timeout fails open without holding the same version again',async()=>{
  const f=fixture();
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  assert.equal(f.scope.tasks[0]._unreadPrefetchHeld,true);
  await f.advance(3499);assert.equal(f.scope.tasks[0].unread,false);
  await f.advance(1);assert.equal(f.scope.tasks[0].unread,true);
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  assert.equal(f.scope.tasks[0]._unreadPrefetchHeld,undefined);
});

test('clicking a held unread releases the badge and reuses its in-flight read',async()=>{
  const f=fixture();
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  f.scope.kickUnreadPrefetchHolds();await turn();
  const original=f.requests.find(request=>request.path.includes('/a/messages'));
  assert.equal(original.expectedStamp,'done');assert.equal(original.brokerWatch,false);
  f.scope.select('a',true);assert.equal(f.scope.tasks[0].unread,true);
  assert.equal(f.requests.filter(request=>request.path.includes('/a/messages')).length,1);
  original.resolve(reply());await f.scope.messagesBusy;
  assert.equal(f.scope.shownStamp,'done');assert.equal(f.scope.serverMessages,final);
});

test('switching computer epoch drops holds and stale completion cannot mutate new tasks',async()=>{
  const f=fixture();let epoch=1;f.scope.currentComputerEpoch=()=>epoch;
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  f.scope.kickUnreadPrefetchHolds();await turn();
  epoch=2;f.scope.tasks=[{session_id:'a',status:'completed',content_stamp:'different',unread:true}];
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  f.requests[0].resolve(reply());await turn();
  assert.equal(f.scope.tasks[0].content_stamp,'different');assert.equal(f.scope.tasks[0]._unreadPrefetchHeld,true);
  await f.advance(3500);assert.equal(f.scope.tasks[0].unread,true);
});


test('未读预拉最多两个 worker，重复启动不扩容且前台意图独享 high',async()=>{
  const f=fixture();
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  f.scope.kickUnreadPrefetchHolds();f.scope.kickUnreadPrefetchHolds();await turn();
  assert.equal(f.requests.length,2);
  await f.scope.prefetchConversations();
  assert.equal(f.requests.length,2,'ordinary background prefetch cannot bypass the hold pool');
  assert.ok(f.requests.every(request=>request.priority==='normal'));
  f.scope.tasks.push({session_id:'front',status:'completed',content_stamp:'done'});
  const foreground=f.scope.prefetchSessionIntent('front');await turn();
  assert.equal(f.requests[2].priority,'high');
  f.requests[2].resolve(reply());await foreground;
  f.requests[0].resolve(reply());await turn();
  assert.equal(f.requests.length,4);assert.equal(f.requests[3].priority,'normal');
  f.requests[1].resolve(reply());await turn();assert.equal(f.requests.length,5);
  f.requests[3].resolve(reply());f.requests[4].resolve(reply());await turn();
  assert.ok(f.scope.tasks.slice(0,4).every(task=>task.unread&&!task._unreadPrefetchHeld));
});

test('旧版本未读预拉等 400ms 重试命中新版本后才亮未读',async()=>{
  const f=fixture();f.scope.tasks=f.scope.tasks.slice(0,1);
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  f.scope.kickUnreadPrefetchHolds();await turn();
  f.requests[0].resolve(reply('running'));await turn();
  assert.equal(f.scope.tasks[0].unread,false);assert.equal(f.hasTimer(400),true);
  await f.advance(399);assert.equal(f.requests.length,1);
  await f.advance(1);assert.equal(f.requests.length,2);
  assert.equal(f.scope.tasks[0].unread,false);
  f.requests[1].resolve(reply());await turn();
  assert.equal(f.cache.get('a').stamp,'done');assert.equal(f.scope.tasks[0].unread,true);
  assert.equal(f.scope.tasks[0]._unreadPrefetchHeld,undefined);
});

for(const outcome of ['old','error','timeout']){
  test(`未读预拉 ${outcome} 有界兜底放行`,async()=>{
    const f=fixture();f.scope.tasks=f.scope.tasks.slice(0,1);
    f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
    f.scope.kickUnreadPrefetchHolds();await turn();
    if(outcome==='error')f.requests[0].reject(Error('offline'));
    else{
      f.requests[0].resolve(reply('running'));await turn();await f.advance(400);
      assert.equal(f.scope.tasks[0].unread,false);
      if(outcome==='old')f.requests[1].resolve(reply('running'));
      else await f.advance(3100);
    }
    await turn();assert.equal(f.scope.tasks[0].unread,true);
    f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
    assert.equal(f.scope.tasks[0]._unreadPrefetchHeld,undefined);
    if(outcome==='timeout'){f.requests[1].resolve(reply('running'));await turn();}
  });
}

test('远程运行中未读不预拉，完成后预拉最终回复并在点击时立即显示',async()=>{
  const f=fixture({relay:true});
  f.scope.tasks=f.scope.tasks.slice(0,1);
  Object.assign(f.scope.tasks[0],{status:'running',content_stamp:'live'});
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  f.scope.kickUnreadPrefetchHolds();
  await f.scope.prefetchConversations();
  assert.equal(f.requests.length,0);
  assert.equal(f.scope.tasks[0]._unreadPrefetchHeld,undefined);
  Object.assign(f.scope.tasks[0],{status:'completed',content_stamp:'done'});
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  f.scope.kickUnreadPrefetchHolds();await turn();
  assert.equal(f.requests.length,1);
  assert.equal(f.requests[0].brokerWatch,false);
  f.requests[0].resolve(reply());await turn();
  assert.equal(f.scope.tasks[0].unread,true);
  assert.equal(f.scope.tasks[0]._unreadPrefetchHeld,undefined);
  assert.equal(f.cache.get('a').messages.at(-1).text,'最终回复');
  f.scope.select('a',true);
  assert.equal(f.rendered.at(-1),'最终回复');
  // Foreground freshness confirmation, if issued, is independent of the cached first paint.
  for(const request of f.requests.slice(1))request.resolve(reply());
  if(f.scope.messagesBusy)await f.scope.messagesBusy;
});
