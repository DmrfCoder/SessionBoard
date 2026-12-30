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
  const requestOptions = [];
  const opened = new Set();
  const cached = new Map();
  const disk = new Map();
  const nodes = new Map();
  let epoch = 0;
  let active = 0;
  let peak = 0;
  const f = {
    requests, requestOptions, opened, cached, disk,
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
    document: {visibilityState: 'visible'}, setTimeout, clearTimeout, AbortController,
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
    fetchBoardJson: async (url, options) => {
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) return {sessions: tasks};
      requests.push(url);
      requestOptions.push(options);
      peak = Math.max(peak, ++active);
      try {
        await f.gate(url);
        return f.messageResponse(url);
      } finally { active--; }
    },
    messageCache: {
      peek: id => cached.get(id),
      openedAt: id => opened.has(id) ? 1 : 0,
      load: async id => cached.get(id) || disk.get(id),
      save: (id, messages, revision, stamp) => cached.set(id, {messages, revision, stamp}),
    },
  });
  vm.runInContext(legacy('message-cache.js', 'sync.js', 'refresh.js'), scope);
  return f;
}

test('remote list cold start only fetches cold unread completions', async () => {
  const f = fixture({relay: true});
  f.scope.tasks[0].status = 'running';
  f.scope.tasks[1].unread = true;
  await f.scope.prefetchConversations(['s1', 's2']);
  assert.deepEqual(f.requests, ['/api/sessions/s1/messages?tail=40&pv=3','/api/sessions/s2/messages?tail=40&pv=3']);
});

test('a remote computer skips running and read opened caches', async () => {
  const f = fixture({remoteComputer: true});
  for (let i = 0; i < 5; i++) {f.warm('s' + i); f.scope.tasks[i].status='running';}
  f.warm('s5');
  await f.scope.prefetchConversations();
  assert.deepEqual(f.requests, []);
  f.scope.tasks[0].status='completed';
  f.scope.tasks[0].unread=true;
  await f.scope.prefetchConversations();
  assert.deepEqual(f.requests, ['/api/sessions/s0/messages?since=1&ws=0&max_delta=80&tail_fallback=40&rev=1&stamp=old&pv=3']);
  assert.equal(f.cached.get('s0').stamp, 'new');
  assert.equal(f.requestOptions[0].brokerWatch, false);
});

test('remote row intent can fetch a cold conversation', async () => {
  const f = fixture({relay: true});
  await f.scope.prefetchSessionIntent('s12');
  assert.deepEqual(f.requests, ['/api/sessions/s12/messages?tail=40&pv=3']);
});

test('remote running prefix drift causes no background request', async () => {
  const f = fixture({relay: true});
  f.warm('s0');
  f.scope.tasks[0].status='running';
  f.messageResponse = () => ({start: 1, prefix_sig: 'changed', messages: [], revision: 2, stamp: 'new'});
  await f.scope.prefetchConversations();
  assert.deepEqual(f.requests, []);
  assert.equal(f.cached.get('s0').stamp, 'old');
});

test('background prefetch waits for the selected message request', async () => {
  const f = fixture({relay: true});
  f.scope.selected = 's0';
  f.warm('s1');
  f.scope.tasks[1].unread=true;
  const foreground = deferred();
  f.scope.messagesBusy = foreground.promise;
  const scheduled = f.scope.prefetchConversations();
  await turn();
  assert.deepEqual(f.requests, []);
  f.scope.messagesBusy = null;
  foreground.resolve();
  await scheduled;
  assert.deepEqual(f.requests, ['/api/sessions/s1/messages?since=1&ws=0&max_delta=80&tail_fallback=40&rev=1&stamp=old&pv=3']);
});

for (const relay of [false, true]) {
  test(`${relay ? 'remote' : 'local'} prioritizes completed sessions over six active reads and retains interrupted candidates`, async () => {
    const f = fixture({relay, count: 10});
    for (const task of f.scope.tasks.slice(0, 6)) {
      Object.assign(task, {status: 'running', updated_at: Date.now() / 1000});
      f.warm(task.session_id);
    }
    const completed = ['s6', 's7', 's8', 's9'];
    for(const task of f.scope.tasks.slice(6))task.unread=true;
    for (const id of completed.slice(1)) {
      f.disk.set(id, {messages: [{role: 'user', text: id}], revision: 1, stamp: 'old'});
    }
    assert.equal(f.cached.has('s7'), false);
    const gate = deferred();
    f.gate = () => gate.promise;
    const prefetch = f.scope.prefetchConversations(completed);
    await turn();
    const ids = () => f.requests.map(url => url.split('/')[3]);
    assert.deepEqual(ids(), completed.slice(0, relay ? 2 : 3));
    const foreground = deferred();
    f.scope.messagesBusy = foreground.promise;
    gate.resolve();
    await prefetch;
    assert.deepEqual(ids(), completed.slice(0, relay ? 2 : 3));
    assert.equal(vm.runInContext('pendingCompletedPrefetches().has("s9")', f.scope), true);

    f.scope.messagesBusy = null;
    foreground.resolve();
    await f.scope.prefetchConversations();
    assert.deepEqual(ids().slice(0, 4), completed);
    assert.equal(f.requests[1], '/api/sessions/s7/messages?since=1&ws=0&max_delta=80'+'&tail_fallback=40'+'&rev=1&stamp=old&pv=3');
    assert.equal(vm.runInContext('pendingCompletedPrefetches().size', f.scope), 0);
    if (relay) assert.equal(f.peak, 2);
  });
}

test('remote completion requests have an eight-request budget and fresh entries consume none', async () => {
  const f = fixture({relay: true, count: 12});
  for (const task of f.scope.tasks) task.unread = true;
  f.warm('s0', {stamp: 'new'});
  await f.scope.prefetchConversations();
  assert.deepEqual(f.requests.map(url => url.split('/')[3]), ['s1', 's2', 's3', 's4', 's5', 's6', 's7', 's8']);
  assert.equal(f.peak, 2);
});

test('switching computers preserves the original completion queue without mixing session IDs', async () => {
  const f = fixture({relay: true, count: 2});
  let scope = 'pc:first:';
  f.scope.activeComputerScope = () => scope;
  f.scope.document.visibilityState = 'hidden';
  f.disk.set('s0', {messages: [{role: 'user', text: 'cached'}], revision: 1, stamp: 'old'});
  await f.scope.prefetchConversations(['s0']);
  scope = 'pc:second:';
  f.switchComputer();
  f.scope.document.visibilityState = 'visible';
  await f.scope.prefetchConversations();
  assert.deepEqual(f.requests, []);

  scope = 'pc:first:';
  f.switchComputer();
  f.scope.tasks[0].unread=true;
  await f.scope.prefetchConversations();
  assert.deepEqual(f.requests, ['/api/sessions/s0/messages?since=1&ws=0&max_delta=80&tail_fallback=40&rev=1&stamp=old&pv=3']);
});

test('local direct prefetches cold active conversations with three workers', async () => {
  const f = fixture({count: 6});
  for(const task of f.scope.tasks)task.status='running';
  const gate = deferred();
  f.gate = () => gate.promise;
  const scheduled = f.scope.prefetchConversations();
  await turn();
  assert.equal(f.requests.length, 3);
  gate.resolve();
  await scheduled;
  assert.equal(f.requests.length, 6);
  assert.ok(f.requests.every(url => url.endsWith('?tail=40&pv=3')),'cold history reads are bounded tails');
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
    f.warm('s2');
    f.warm('s3');
    for(const task of f.scope.tasks.slice(0,4))task.unread=true;
    const gate = deferred();
    f.gate = () => gate.promise;
    const scheduled = f.scope.prefetchConversations();
    await turn();
    assert.equal(f.requests.length, 2);
    interrupt(f);
    gate.resolve();
    await scheduled;
    assert.equal(f.requests.length, 2);
  });
}

for (const autoSelect of [false, true]) {
  test((autoSelect ? 'desktop auto-selection' : 'selected session refresh') + ' synchronizes before background prefetch', async () => {
    const f = fixture({relay: true, desktop: autoSelect});
    f.warm('s1');
    f.scope.tasks[1].needs_input=true;
    const gate = deferred();
    f.gate = url => url.split('?')[0].endsWith('/s0/messages') ? gate.promise : undefined;
    f.scope.loadMessages = () => f.scope.fetchBoardJson('/api/sessions/s0/messages?tail=40&pv=3');
    f.scope.refreshQuestions = () => {};
    f.scope.showSync = () => {};
    f.scope.select = id => {
      f.scope.selected = id;
      void f.scope.refreshMessages();
    };
    if (!autoSelect) f.scope.selected = 's0';

    const refreshed = f.scope.refreshOnce();
    await turn();
    assert.deepEqual(f.requests, ['/api/sessions/s0/messages?tail=40&pv=3']);
    gate.resolve();
    await refreshed;
    await turn();
    assert.deepEqual(f.requests, [
      '/api/sessions/s0/messages?tail=40&pv=3',
      '/api/sessions/s1/messages?since=1&ws=0&max_delta=80&tail_fallback=40&rev=1&stamp=old&pv=3',
    ]);
  });
}

for (const intent of [false, true]) {
  test(`${intent ? 'hover' : 'background'} prefetch explicitly disables broker watching`, async () => {
    const f = fixture({relay: true});
    if (intent) await f.scope.prefetchSessionIntent('s0');
    else { f.scope.tasks[0].unread = true; await f.scope.prefetchConversations(['s0']); }
    assert.equal(f.requestOptions.length, 1);
    const options = f.requestOptions[0];
    assert.equal(options.brokerWatch, false);
    assert.equal(options.background, !intent);
    assert.equal(options.priority, intent ? 'high' : 'low');
  });
}

test('running remote sessions are never prefetched, even unread or newly completed candidates', async () => {
  const f = fixture({relay: true});
  f.scope.tasks[0].status = 'running';
  f.scope.tasks[0].unread = true;
  f.warm('s0');
  await f.scope.prefetchConversations(['s0']);
  await f.scope.prefetchConversations();
  assert.deepEqual(f.requests, []);
  f.scope.tasks[0].status = 'completed';
  await f.scope.prefetchConversations();
  assert.equal(f.requests.length, 1);
  assert.equal(f.cached.get('s0').stamp, 'new');
});

test('canceling a hover prefetch aborts its read and prevents a late cache write', async () => {
  const f = fixture({relay: true});
  const gate = deferred();
  f.gate = () => gate.promise;
  const read = f.scope.prefetchSessionIntent('s0');
  await turn();
  assert.equal(f.requestOptions[0].signal.aborted, false);
  f.scope.cancelOtherMessagePrefetches('s1', {intentOnly: true});
  assert.equal(f.requestOptions[0].signal.aborted, true);
  await read;
  gate.resolve();
  await turn();
  assert.equal(f.cached.has('s0'), false);
});

test('sleeping read history is never actively prefetched, even if recently opened or just completed',async()=>{
  const f=fixture({count:6});
  f.warm('s0');f.scope.tasks[1].last_activity_at=Date.now()/1000;
  await f.scope.prefetchConversations(['s2']);
  assert.deepEqual(f.requests,[]);
  await f.scope.prefetchSessionIntent('s2');
  assert.equal(f.requests.length,1);
});

test('unread holds are bounded, preserve true snapshot unread and release together with fresh cache',async()=>{
  const f=fixture({count:10});
  for(const task of f.scope.tasks)task.unread=true;
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  assert.equal(f.scope.tasks.filter(task=>task._unreadPrefetchHeld).length,8);
  assert.equal(f.scope.tasks.filter(task=>task.unread).length,2);
  let snapshot;
  f.scope.boardSnapshotCache={save:(_,value)=>snapshot=value};
  f.scope.saveSessionListSnapshot();
  assert.equal(snapshot.tasks.every(task=>task.unread&&!('_unreadPrefetchHeld' in task)),true);
  const gate=deferred();f.gate=()=>gate.promise;
  try{
    f.scope.kickUnreadPrefetchHolds();await turn();
    assert.equal(f.requests.length,2);
    assert.equal(f.requestOptions.every(opts=>opts.priority==='normal'&&opts.brokerWatch===false&&opts.expectedStamp==='new'),true);
    assert.equal(f.scope.tasks[0].unread,false);
  }finally{gate.resolve()}
  for(let i=0;i<20&&f.scope.tasks.some(task=>task._unreadPrefetchHeld);i++)await turn();
  assert.equal(f.requests.length,8);
  assert.equal(f.requestOptions.every(opts=>opts.priority==='normal'&&opts.brokerWatch===false&&opts.expectedStamp==='new'),true);
  assert.equal(f.peak,2);
  assert.equal(f.scope.tasks.every(task=>task.unread&&!('_unreadPrefetchHeld' in task)),true);
  for(const task of f.scope.tasks.slice(0,8))assert.equal(f.cached.get(task.session_id)?.stamp,'new');
});

test('disk hit releases without network and failure releases once per stamp',async()=>{
  const f=fixture({count:2});
  for(const task of f.scope.tasks)task.unread=true;
  f.disk.set('s0',{messages:[],revision:2,stamp:'new'});
  f.messageResponse=()=>null;
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  f.scope.kickUnreadPrefetchHolds();await turn();await turn();
  assert.equal(f.requests.length,1);assert.equal(f.scope.tasks[0].unread,true);assert.equal(f.scope.tasks[1].unread,true);
  // Disk mocks deliberately don't promote into peek; failure must still fail open, not hide forever.
  const reapplied=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  assert.equal(reapplied[1].unread,true);assert.equal(reapplied[1]._unreadPrefetchHeld,undefined);
  reapplied[1].content_stamp='later';
  f.scope.tasks=f.scope.applyUnreadPrefetchHolds(reapplied,{authoritative:true});
  assert.equal(f.scope.tasks[1]._unreadPrefetchHeld,true);
  f.scope.releaseUnreadPrefetchHold('', 's1','later',{cached:false});
  f.scope.releaseUnreadPrefetchHold('', 's0','new',{cached:false});
});

test('unread holds exclude guests, selected, viewed, running and integrator sessions',()=>{
  const f=fixture({count:6});for(const task of f.scope.tasks)task.unread=true;
  f.scope.selected='s0';f.scope.tasks[1].unread_viewed=true;f.scope.tasks[2].status='running';
  f.scope.tasks[3].is_repo_integrator=true;f.scope.tasks[4].board_archived=true;
  const held=f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true});
  assert.equal(held.filter(task=>task._unreadPrefetchHeld).length,1);
  f.scope.releaseUnreadPrefetchHold('','s5','new',{cached:false});
  f.scope.isShareGuest=()=>true;
  assert.equal(f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true}),f.scope.tasks);
});

for (const remote of [{relay:true}, {remoteComputer:true}]) {
  test(`remote scheduled prefetch selects only settled unread and human-action replies (${JSON.stringify(remote)})`, async () => {
    const f=fixture({...remote,count:14});
    const states=[
      {status:'running',unread:true}, {status:'starting',unread:true}, {status:'launching',unread:true},
      {team:{enabled:true,status:'running'},unread:true},
      {unread:true}, {status:'running',needs_input:true}, {status:'running',needs_approval:true},
      {status:'running',pending_approvals:'2'}, {status:'running',awaiting:'question'},
      {team:{enabled:true,status:'paused_checkpoint'}},
      {team:{enabled:true,final_gate_state:{status:'fuse_warning'}}},
      {status:'completed'}, {status:'completed'}, {status:'completed',pinned:true},
    ];
    states.forEach((state,i)=>Object.assign(f.scope.tasks[i],state));
    f.opened.add('s13');
    await f.scope.prefetchConversations(['s11','s0']);
    assert.deepEqual(f.requests.map(url=>url.split('/')[3]),['s11','s4','s5','s6','s7','s8','s9','s10']);
    assert.ok(f.requestOptions.every(opts=>opts.brokerWatch===false&&opts.background===true&&opts.priority==='low'));
  });
}

test('running classifier respects enabled team state, human action and legacy hold override',()=>{
  const f=fixture({count:1});
  for(const status of ['running','starting','launching'])assert.equal(f.scope.isRemotePrefetchRunningTask({status}),true);
  for(const action of [{needs_input:true},{needs_approval:true},{pending_approvals:'1'},{awaiting:'question'}])
    assert.equal(f.scope.isRemotePrefetchRunningTask({status:'running',...action}),false);
  assert.equal(f.scope.isRemotePrefetchRunningTask({status:'completed',team:{enabled:true,status:'running'}}),true);
  assert.equal(f.scope.isRemotePrefetchRunningTask({status:'running',team:{enabled:true,status:'paused_checkpoint'}}),false);
  assert.equal(f.scope.isRemotePrefetchRunningTask({status:'completed',team:{status:'running'}}),false);
  f.scope.tasks[0].unread=true;
  f.scope.isRunning=()=>true;
  assert.equal(f.scope.applyUnreadPrefetchHolds(f.scope.tasks,{authoritative:true})[0]._unreadPrefetchHeld,undefined);
});
